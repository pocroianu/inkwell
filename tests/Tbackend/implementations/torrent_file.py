# -*- coding: utf-8 -*-

import unittest
from hashlib import sha1
from typing import List, Tuple
from unittest.mock import patch

from backend.base.definitions import EnqueuingDownloadFailureReason as EDFR
from backend.base.helpers import redact_url
from backend.implementations.torrent_file import (InvalidTorrent,
                                                  TorrentFetchFailure,
                                                  TorrentFile, fetch_torrent,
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


class fetching_torrents(unittest.TestCase):
    def serve(self, *replies: Reply) -> FakeServer:
        remaining: List[Reply] = list(replies)
        server = FakeServer(lambda *_: (
            remaining.pop(0) if len(remaining) > 1 else remaining[0]
        ))
        self.addCleanup(server.close)
        return server

    def assert_fails(self, server: FakeServer, reason: EDFR):
        with self.assertRaises(TorrentFetchFailure) as cm:
            fetch_torrent(server.url + '/dl?apikey=example')
        self.assertEqual(cm.exception.reason, reason)
        return cm.exception

    def test_torrent_body(self):
        content = build_torrent()
        result = fetch_torrent(self.serve((200, {}, content)).url)
        assert isinstance(result, TorrentFile)
        self.assertEqual(result.content, content)

    def test_redirects(self):
        magnet = 'magnet:?xt=urn:btih:' + 'a' * 40
        server = self.serve(
            (302, {'Location': '/other'}, b''),
            (301, {'Location': magnet}, b'')
        )
        self.assertEqual(fetch_torrent(server.url), magnet)
        self.assertEqual(server.requests[1][1], '/other')

    def test_redirect_loop_and_protocol(self):
        server = self.serve((302, {'Location': '/loop'}, b''))
        self.assert_fails(server, EDFR.LINK_BROKEN)
        self.assertLessEqual(len(server.requests), 6)

        self.assert_fails(
            self.serve((302, {'Location': 'file:///etc/passwd'}, b'')),
            EDFR.LINK_BROKEN
        )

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
                server.url + '/dl?apikey=abcsecret&link=defsecret'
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
