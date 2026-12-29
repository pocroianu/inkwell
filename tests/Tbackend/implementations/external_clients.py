# -*- coding: utf-8 -*-

import unittest
from base64 import b64decode
from json import dumps, loads
from typing import Any, Dict, List

from backend.base.custom_exceptions import (ClientNotWorking,
                                            CredentialInvalid)
from backend.base.definitions import DownloadState, DownloadType
from backend.implementations.external_client_manager import (ExternalClients,
                                                             join_client_path)
from backend.implementations.torrent_file import parse_torrent
from backend.internals.db import commit, get_db
from tests.Tbackend.environment import (EnvironmentTestCase, FakeServer, Reply,
                                        build_torrent)

DS = DownloadState


class ClientTestCase(EnvironmentTestCase):
    client_type = ''

    def setUp(self) -> None:
        super().setUp()
        self.torrent = build_torrent('Example Pack', ['Example 001.cbz'])
        self.infohash = parse_torrent(self.torrent).infohash
        self.torrents: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        self.add_result: Any = None

        self.server = FakeServer(self.respond)
        self.addCleanup(self.server.close)
        get_db().execute("""
            INSERT INTO external_download_clients(
                id, enabled, download_type, client_type, title, base_url
            ) VALUES (2, 1, 2, ?, 'Client', ?);
            """,
            (self.client_type, self.server.url)
        )
        commit()
        self.client = ExternalClients.get_client(2)
        return

    def respond(self, method: str, path: str, body: bytes) -> Reply:
        call = loads(body)
        self.calls.append(call)
        return 200, {}, dumps({
            'id': call['id'], 'result': self.get_result(call)
        }).encode()

    def get_result(self, call: Dict[str, Any]) -> Any:
        raise NotImplementedError

    def get_calls(self, method: str) -> List[Any]:
        return [c['params'] for c in self.calls if c['method'] == method]

    def get_status(self) -> Any:
        self.client.last_update = 0.0 # type: ignore
        return self.client.get_download(self.infohash)

    def assert_state(self, expected: DownloadState, /, **torrent: Any) -> None:
        self.torrents[self.infohash].update(torrent)
        status = self.get_status()
        self.assertEqual(status['state'], expected, torrent)
        return


class joining_paths(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(join_client_path('/a/b/', 'c'), '/a/b/c')
        self.assertEqual(join_client_path('/a/b', 'c'), '/a/b/c')
        self.assertEqual(join_client_path('C:\\a', 'c'), 'C:\\a\\c')


class qbittorrent_states(EnvironmentTestCase):
    def test_states(self):
        server = self.add_qbittorrent()
        client = ExternalClients.get_client(1)
        for client_state, state in (
            ('downloading', DS.DOWNLOADING_STATE),
            ('stalledUP', DS.SEEDING_STATE),
            ('queuedUP', DS.SEEDING_STATE),
            ('forcedUP', DS.SEEDING_STATE),
            ('pausedUP', DS.IMPORTING_STATE),
            ('stoppedUP', DS.IMPORTING_STATE),
            ('stoppedDL', DS.PAUSED_STATE),
            ('checkingUP', DS.DOWNLOADING_STATE),
            ('moving', DS.DOWNLOADING_STATE),
            ('error', DS.FAILED_STATE),
            ('missingFiles', DS.FAILED_STATE),
            ('unknown', DS.DOWNLOADING_STATE),
            ('someNewState', DS.DOWNLOADING_STATE)
        ):
            with self.subTest(state=client_state):
                server.put('a' * 40, client_state, '/downloads/Example')
                client.last_update = 0.0 # type: ignore
                status = client.get_download('a' * 40)
                assert status
                self.assertEqual(status['state'], state)
                self.assertEqual(status['storage'], '/downloads/Example')


class qbittorrent_login(EnvironmentTestCase):
    def test_wrong_credentials(self):
        for reply in ((200, {}, b'Fails.'), (401, {}, b'')):
            server = FakeServer(lambda *_: reply)
            self.addCleanup(server.close)
            with self.subTest(code=reply[0]), \
                    self.assertRaises(CredentialInvalid):
                ExternalClients.clients[DownloadType.TORRENT][
                    'qBittorrent'
                ].test(server.url, 'user', 'wrong') # type: ignore


class deluge(ClientTestCase):
    client_type = 'Deluge'

    def get_result(self, call: Dict[str, Any]) -> Any:
        if call['method'] == 'auth.login':
            return True
        if call['method'] == 'core.get_torrents_status':
            return self.torrents
        if call['method'].startswith('core.add_torrent'):
            return self.add_result
        return None

    def put(self) -> None:
        self.torrents[self.infohash] = {
            'name': 'Example Pack', 'total_size': 10, 'progress': 100.0,
            'download_payload_rate': 5, 'state': 'Seeding',
            'download_location': '/downloads', 'is_finished': True
        }
        return

    def test_upload(self):
        self.add_result = self.infohash
        self.assertEqual(
            self.client.add_download('', '/downloads', None, self.torrent),
            self.infohash
        )
        call = self.get_calls('core.add_torrent_file')[0]
        self.assertEqual(b64decode(call[1]), self.torrent)
        self.assertEqual(call[2]['download_location'], '/downloads')

    def test_refused(self):
        self.assertRaises(
            ClientNotWorking,
            self.client.add_download, '', '/downloads', None, self.torrent
        )
        # Already present
        self.put()
        self.assertEqual(
            self.client.add_download('', '/downloads', None, self.torrent),
            self.infohash
        )

    def test_states(self):
        self.put()
        # Not the folder with all downloads
        self.assertEqual(self.get_status()['storage'],
                         '/downloads/Example Pack')
        self.assert_state(DS.SEEDING_STATE)
        self.assert_state(DS.SEEDING_STATE, state='Paused')
        self.assert_state(DS.PAUSED_STATE, state='Paused', is_finished=False)
        self.assert_state(DS.DOWNLOADING_STATE, state='Moving')
        self.assert_state(DS.DOWNLOADING_STATE, state='New State')
        self.assert_state(DS.FAILED_STATE, state='Error')
        self.torrents.clear()
        self.assertIsNone(self.get_status())


class transmission(ClientTestCase):
    client_type = 'Transmission'

    def get_result(self, call: Dict[str, Any]) -> Any:
        if call['method'] == 'session_get':
            return {'rpc_version_semver': '6.0.0'}
        if call['method'] == 'torrent_get':
            return {'torrents': list(self.torrents.values())}
        if call['method'] == 'torrent_add':
            return self.add_result
        return {}

    def test_upload(self):
        for key in ('torrent_added', 'torrent_duplicate'):
            self.add_result = {key: {'hash_string': self.infohash}}
            self.assertEqual(
                self.client.add_download('', '/downloads', None, self.torrent),
                self.infohash
            )
        call = self.get_calls('torrent_add')[0]
        self.assertEqual(b64decode(call['metainfo']), self.torrent)
        self.assertNotIn('filename', call)

    def test_refused(self):
        self.add_result = {}
        self.assertRaises(
            ClientNotWorking,
            self.client.add_download, '', '/downloads', None, self.torrent
        )

    def test_states(self):
        self.torrents[self.infohash] = {
            'hash_string': self.infohash, 'name': 'Example Pack',
            'total_size': 10, 'percent_done': 1.0, 'rate_download': 5,
            'status': 6, 'error': 0, 'download_dir': '/downloads'
        }
        self.assertEqual(self.get_status()['storage'],
                         '/downloads/Example Pack')
        self.assert_state(DS.SEEDING_STATE)
        # Problem with the tracker
        self.assert_state(DS.SEEDING_STATE, error=2)
        self.assert_state(DS.FAILED_STATE, error=3)
        self.assert_state(DS.SEEDING_STATE, error=0, status=0)
        self.assert_state(DS.PAUSED_STATE, percent_done=0.5)
        self.assert_state(DS.DOWNLOADING_STATE, status=42)

    def test_shutdown_leaves_client_running(self):
        self.get_status()
        self.client.on_shutdown()
        self.assertEqual(self.get_calls('session_close'), [])


if __name__ == '__main__':
    unittest.main()
