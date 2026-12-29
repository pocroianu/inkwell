# -*- coding: utf-8 -*-

import tracemalloc
import unittest
from hashlib import sha1
from typing import List, Tuple
from unittest.mock import patch

from requests import ConnectionError
from requests.adapters import HTTPAdapter
from urllib3.util.connection import create_connection

from backend.base.definitions import EnqueuingDownloadFailureReason as EDFR
from backend.base.helpers import get_link_identity, redact_url
from backend.implementations.torrent_file import (InvalidTorrent,
                                                  TorrentFetchFailure,
                                                  TorrentFile,
                                                  _is_public_address,
                                                  fetch_torrent,
                                                  get_magnet_infohash,
                                                  parse_retry_after,
                                                  parse_torrent)
from tests.Tbackend.environment import FakeServer, Reply, build_torrent


class parsing_torrents(unittest.TestCase):
    def test_multiple_files(self):
        result = parse_torrent(build_torrent('Pack', ['a/1.cbz', '2.cbz']))
        self.assertEqual(result.name, 'Pack')
        self.assertEqual(result.files, ['Pack/a/1.cbz', 'Pack/2.cbz'])
        self.assertEqual(result.size, 20)
        self.assertTrue(result.private)

    def test_single_file(self):
        result = parse_torrent(build_torrent('One.cbz', private=False))
        self.assertEqual(result.files, ['One.cbz'])
        self.assertFalse(result.private)

    def test_infohash_of_exact_bytes(self):
        """Keys not being sorted and unusual integers have to be preserved."""
        info = (
            b'd6:pieces20:' + b'x' * 20
            + b'4:name1:a12:piece lengthi016384e6:lengthi1ee'
        )
        result = parse_torrent(b'd4:info' + info + b'e')
        self.assertEqual(result.infohash, sha1(info).hexdigest())

    def test_nested_info_is_not_used(self):
        info = b'd6:lengthi1e4:name1:a6:pieces20:' + b'x' * 20 + b'e'
        result = parse_torrent(
            b'd1:ad4:infod1:b1:cee4:info' + info + b'e'
        )
        self.assertEqual(result.infohash, sha1(info).hexdigest())

    def test_malformed(self):
        valid = build_torrent()
        for data in (
            b'', b'd', b'de', b'<html></html>', b'i1e', b'4:spam',
            valid[:-1], valid[:50], valid + b'x', b'l' * 100_000,
            b'd4:info99999999999:ae', b'd4:info-1:ae', b'd4:infoi1ee',
            b'd4:infodee', b'di1e1:ae', b'i' + b'9' * 100_000 + b'e',
            b'd4:infod6:lengthi-5e4:name1:a6:pieces1:xee',
            b'd4:infod5:filesli1ee4:name1:a6:pieces1:xee',
            b'd4:infod5:filesi1e4:name1:a6:pieces1:xee',
            b'd4:infod6:lengthi1e4:namei1e6:pieces1:xee',
            b'd4:infod6:lengthi1e4:name1:a6:pieces1:xe4:infodee'
        ):
            with self.subTest(data=data[:60]):
                self.assertRaises(InvalidTorrent, parse_torrent, data)

    def test_path_traversal(self):
        for name in ('..', '../../etc', '/etc/passwd', '..\\..\\x', '.', ''):
            with self.subTest(name=name):
                content = build_torrent(name, ['../../../a.cbz', '/b.cbz'])
                # Slash in path component itself
                content = content.replace(b'5:a.cbz', b'5:/.cbz')
                result = parse_torrent(content)
                self.assertTrue(result.name)
                for path in (result.name, *result.files):
                    parts = path.split('/')
                    self.assertNotIn('..', parts)
                    self.assertNotIn('', parts)
                self.assertNotIn('/', result.name)
                self.assertNotIn('\\', result.name)


    def test_too_many_values(self):
        """Small values take a lot more memory than they do in the file."""
        for value in (b'le', b'de', b'i1e', b'0:'):
            data = b'd1:al' + value * 1_000_000 + b'ee'
            with self.subTest(value=value):
                tracemalloc.start()
                try:
                    with self.assertRaisesRegex(InvalidTorrent, 'Too many'):
                        parse_torrent(data)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 40 * 1024 * 1024)

    def test_large_pack(self):
        files = [f'Folder/{n}.cbz' for n in range(20_000)]
        self.assertEqual(
            len(parse_torrent(build_torrent('Pack', files)).files), 20_000
        )


class fetching_torrents(unittest.TestCase):
    def serve(self, *replies: Reply) -> FakeServer:
        remaining: List[Reply] = list(replies)
        server = FakeServer(lambda *_: (
            remaining.pop(0) if len(remaining) > 1 else remaining[0]
        ))
        self.replies = replies
        self.addCleanup(server.close)
        return server

    def assert_fails(self, server: FakeServer, reason: EDFR):
        with self.assertRaises(TorrentFetchFailure) as cm:
            fetch_torrent(server.url + '/dl?apikey=example', server.url)
        self.assertEqual(cm.exception.reason, reason)
        return cm.exception

    def test_torrent_body(self):
        content = build_torrent()
        url = self.serve((200, {}, content)).url
        result = fetch_torrent(url, url)
        assert isinstance(result, TorrentFile)
        self.assertEqual(result.content, content)

    def test_redirects(self):
        magnet = 'magnet:?xt=urn:btih:' + 'a' * 40
        server = self.serve(
            (302, {'Location': '/other'}, b''),
            (301, {'Location': magnet}, b'')
        )
        self.assertEqual(fetch_torrent(server.url, server.url), magnet)
        self.assertEqual(server.requests[1][1], '/other')

    def test_redirect_loop_and_protocol(self):
        server = self.serve((302, {'Location': '/loop'}, b''))
        self.assert_fails(server, EDFR.LINK_BROKEN)
        self.assertLessEqual(len(server.requests), 6)

        self.assert_fails(
            self.serve((302, {'Location': 'file:///etc/passwd'}, b'')),
            EDFR.LINK_BROKEN
        )

    def test_redirect_to_internal_host(self):
        real_send = HTTPAdapter.send
        inner = self.serve((200, {}, build_torrent()))
        port = inner.server.server_port
        for location in (
            f'http://localhost:{port}/', f'http://127.0.0.1:{port}/',
            f'http://127.0.0.2:{port}/',
            f'http://2130706433:{port}/', f'http://[::1]:{port}/',
            f'http://[::ffff:127.0.0.1]:{port}/', f'http://0.0.0.0:{port}/',
            f'http://user@localhost:{port}/',
            'http://192.168.1.1/', 'http://169.254.169.254/', 'http://[fe80::1]/'
        ):
            with self.subTest(location=location):
                server = self.serve((302, {'Location': location}, b''))
                urls: List[str] = []

                def send(adapter, request, **kwargs):
                    urls.append(request.url)
                    if len(urls) > 1:
                        raise ConnectionError
                    return real_send(adapter, request, **kwargs)

                with patch.object(HTTPAdapter, 'send', send):
                    self.assert_fails(server, EDFR.LINK_BROKEN)
                self.assertEqual(len(urls), 1, urls)
        self.assertEqual(inner.requests, [])

    def test_redirect_to_indexer(self):
        """The link can be for another name of the indexer."""
        content = build_torrent()
        for link_host, redirect_host, indexer_host in (
            ('127.0.0.1', '127.0.0.1', 'LOCALHOST'),
            ('127.0.0.1', 'localhost', '127.0.0.1'),
            ('localhost', '127.0.0.1', 'localhost'),
            ('LocalHost', 'localhost', 'user:pass@127.0.0.1')
        ):
            with self.subTest(link=link_host, indexer=indexer_host):
                server = self.serve((302, {}, b''), (200, {}, content))
                port = server.server.server_port
                self.replies[0][1]['Location'] = (
                    f'http://{redirect_host}:{port}/a'
                )
                result = fetch_torrent(
                    f'http://{link_host}:{port}/1/download',
                    f'http://{indexer_host}:{port}/1/api'
                )
                assert isinstance(result, TorrentFile)
                self.assertEqual(result.content, content)

    def test_link_to_internal_host(self):
        """Link itself is as untrusted as a redirect."""
        inner = self.serve((200, {}, build_torrent()))
        url = f'{inner.url}/1/download?apikey=abcsecret&link=defsecret'
        port = inner.server.server_port
        for indexer_url in (
            None, 'http://127.0.0.1:9/', 'http://127.0.0.1/',
            f'http://127.0.0.2:{port}/', 'https://indexer.example/api'
        ):
            with self.subTest(indexer=indexer_url), patch.object(
                HTTPAdapter, 'send', side_effect=ConnectionError
            ) as send, self.assertLogs('Inkwell', 'ERROR') as logs:
                with self.assertRaises(TorrentFetchFailure) as cm:
                    fetch_torrent(url, indexer_url)
                self.assertEqual(
                    cm.exception.reason, EDFR.LINK_NOT_ON_INDEXER
                )
                send.assert_not_called()
                self.assertIn(inner.url, logs.output[0])
                self.assertNotIn('secret', logs.output[0])
                if indexer_url:
                    self.assertIn(indexer_url.split('/')[2], logs.output[0])
                    self.assertIn('Change the URL', logs.output[0])

    def test_link_with_unknown_name(self):
        """Name of a container that we can't find."""
        with patch(
            'backend.implementations.torrent_file.getaddrinfo',
            side_effect=OSError
        ), self.assertLogs('Inkwell', 'WARNING'):
            for url, reason in (
                ('http://prowlarr:9696/1/download', EDFR.LINK_NOT_ON_INDEXER),
                ('http://jackett:9117/dl/a/', EDFR.LINK_NOT_ON_INDEXER),
                ('http://gone.example/a.torrent', EDFR.LINK_BROKEN)
            ):
                with self.assertRaises(TorrentFetchFailure) as cm:
                    fetch_torrent(url, 'http://192.0.2.1/')
                self.assertEqual(cm.exception.reason, reason)

    def test_redirect_to_public_host(self):
        """Host is resolved once, and that is where we connect to."""
        content = build_torrent()
        public = self.serve((200, {}, content))
        port = public.server.server_port
        server = self.serve((302, {
            'Location': f'http://files.example:{port}/a?b=c'
        }, b''))
        real_connect = create_connection
        connected: List[str] = []

        def connect(address, *args, **kwargs):
            connected.append(address[0])
            return real_connect(('127.0.0.1', address[1]), *args, **kwargs)

        with patch(
            'backend.implementations.torrent_file.getaddrinfo',
            side_effect=[[(0, 0, 0, '', ('8.8.8.8', port))]]
        ) as resolve, patch(
            'urllib3.util.connection.create_connection', connect
        ):
            result = fetch_torrent(server.url, server.url)
        assert isinstance(result, TorrentFile)
        self.assertEqual(result.content, content)
        self.assertEqual(connected, ['127.0.0.1', '8.8.8.8'])
        resolve.assert_called_once()
        self.assertEqual(public.requests[0][1], '/a?b=c')

    def test_certificate_of_public_host(self):
        """It's checked for the name, not for the address."""
        server = self.serve((302, {
            'Location': 'https://files.example/a'
        }, b''))
        options: List[dict] = []

        def connect(connection) -> None:
            options.append({
                'host': connection.host,
                'server_hostname': connection.server_hostname,
                'assert_hostname': connection.assert_hostname,
                'cert_reqs': connection.cert_reqs
            })
            raise OSError

        with patch(
            'backend.implementations.torrent_file.getaddrinfo',
            return_value=[(0, 0, 0, '', ('8.8.8.8', 443))]
        ), patch('urllib3.connection.HTTPSConnection.connect', connect):
            self.assert_fails(server, EDFR.LINK_BROKEN)
        self.assertEqual(options, [{
            'host': '8.8.8.8', 'server_hostname': 'files.example',
            'assert_hostname': 'files.example', 'cert_reqs': 'CERT_REQUIRED'
        }])

    def test_host_with_some_internal_addresses(self):
        server = self.serve((302, {'Location': 'http://files.example/'}, b''))
        for address in (
            '10.0.0.1', '::1', 'fd00::1', 'fe80::1%eth0', '::ffff:10.0.0.1',
            '64:ff9b::7f00:1', '2002:7f00:1::', '100.64.0.1', '224.0.0.1'
        ):
            with self.subTest(address=address), patch(
                'backend.implementations.torrent_file.getaddrinfo',
                return_value=[
                    (0, 0, 0, '', ('8.8.8.8', 80)), (0, 0, 0, '', (address, 80))
                ]
            ):
                self.assert_fails(server, EDFR.LINK_BROKEN)
        for address in ('8.8.8.8', '2606:4700::1111', '64:ff9b::808:808'):
            self.assertTrue(_is_public_address(address))

    def test_not_a_torrent(self):
        self.assert_fails(
            self.serve((200, {}, b'<html>Log in</html>')), EDFR.LINK_BROKEN
        )

    def test_too_large(self):
        server = self.serve((200, {}, build_torrent()))
        with patch(
            'backend.implementations.torrent_file.MAX_TORRENT_SIZE', 20
        ):
            self.assert_fails(server, EDFR.LINK_BROKEN)

    def test_errors_are_never_retried(self):
        for status, reason in (
            (401, EDFR.LINK_ACCESS_DENIED), (403, EDFR.LINK_ACCESS_DENIED),
            (406, EDFR.LINK_ACCESS_DENIED), (429, EDFR.LINK_RATE_LIMITED),
            (404, EDFR.LINK_BROKEN), (500, EDFR.LINK_BROKEN),
            (503, EDFR.LINK_BROKEN)
        ):
            with self.subTest(status=status):
                server = self.serve((status, {'Retry-After': '77'}, b'no'))
                e = self.assert_fails(server, reason)
                self.assertEqual(len(server.requests), 1)
                if status == 429:
                    self.assertEqual(e.retry_after, 77.0)

    def test_secrets_not_logged(self):
        server = self.serve((406, {}, b''))
        with self.assertLogs('Inkwell', 'DEBUG') as logs:
            self.assertRaises(
                TorrentFetchFailure, fetch_torrent,
                server.url + '/dl?apikey=abcsecret&link=defsecret', server.url
            )
        self.assertNotIn('secret', '\n'.join(logs.output))


class small_helpers(unittest.TestCase):
    def test_retry_after(self):
        self.assertEqual(parse_retry_after('30'), 30.0)
        self.assertEqual(parse_retry_after(None), 300.0)
        self.assertEqual(parse_retry_after('nonsense'), 300.0)
        self.assertEqual(parse_retry_after('9' * 50), 86400.0)
        self.assertEqual(
            parse_retry_after('Wed, 21 Oct 2015 07:28:00 GMT'), 1.0
        )

    def test_magnet_infohash(self):
        cases: Tuple[Tuple[str, object], ...] = (
            ('magnet:?xt=urn:btih:' + 'AB' * 20, 'ab' * 20),
            ('magnet:?dn=x&xt=urn%3Abtih%3A' + 'ab' * 20, 'ab' * 20),
            ('magnet:?xt=urn:btih:' + 'A' * 32, '00' * 20),
            ('magnet:?xt=urn:btih:xyz', None),
            ('magnet:?dn=x', None)
        )
        for link, result in cases:
            self.assertEqual(get_magnet_infohash(link), result)

    def test_link_identity(self):
        link = 'http://example.com/dl?apikey=secret&link=1'
        identity = get_link_identity(link)
        self.assertNotIn('secret', identity)
        self.assertEqual(get_link_identity(identity), identity)
        self.assertNotEqual(get_link_identity(link + '2'), identity)

    def test_redact_url(self):
        for url in (
            'http://user:secret@example.com/dl?apikey=secret&link=secret',
            'http://example.com/dl/secret0123456789secret/file.torrent',
            'magnet:?xt=urn:btih:abc&tr=http://example.com/secret',
            'http://example.com/dl#secret'
        ):
            result = redact_url(url)
            self.assertNotIn('secret', result)
        self.assertEqual(redact_url(None), '')


if __name__ == '__main__':
    unittest.main()
