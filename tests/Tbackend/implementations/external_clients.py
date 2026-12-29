# -*- coding: utf-8 -*-

import unittest
from base64 import b64decode
from json import dumps, loads
from os import makedirs
from os.path import dirname, join
from typing import Any, Dict, List
from unittest.mock import patch

from backend.base.custom_exceptions import (ClientNotWorking,
                                            CredentialInvalid)
from backend.base.definitions import DownloadState, DownloadType
from backend.implementations.external_client_manager import (
    BaseTorrentClient, ExternalClients, join_client_path)
from backend.implementations.seeding import get_protected_files
from backend.implementations.torrent_file import parse_torrent
from backend.internals.db import commit, get_db
from tests.Tbackend.app_case import AppTestCase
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


class client_secrets(AppTestCase):
    "They're never sent to the browser, which sends the mask back"

    def setUp(self) -> None:
        super().setUp()
        ExternalClients.trigger_client_registration()
        ExternalClients.instances.clear()
        self.addCleanup(ExternalClients.instances.clear)
        self.logins: List[bytes] = []

        def respond(_: str, __: str, body: bytes) -> Reply:
            self.logins.append(body)
            return 200, {'Set-Cookie': 'SID=x'}, b'Ok.'

        self.server = FakeServer(respond)
        self.addCleanup(self.server.close)
        self.api_key = self.setup_auth()
        self.data = {
            'download_type': 2, 'client_type': 'qBittorrent',
            'title': 'Client', 'enabled': True, 'base_url': self.server.url,
            'username': 'user', 'password': 'topsecret', 'api_token': None,
            'category': 'x'
        }
        response = self.call(
            'POST', '/externalclients', self.api_key, json=self.data
        )
        self.assertEqual(response.status_code, 201)
        self.assertNotIn(b'topsecret', response.data)
        self.client_id = response.json['result']['id']
        return

    def get_password(self) -> str:
        with self.app.app_context():
            return get_db().execute(
                "SELECT password FROM external_download_clients;"
            ).fetchone()[0]

    def test_not_in_responses(self):
        for endpoint in ('/externalclients', f'/externalclients/{self.client_id}'):
            response = self.call('GET', endpoint, self.api_key)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(b'topsecret', response.data)
            self.assertIn(b'********', response.data)

    def test_saving(self):
        endpoint = f'/externalclients/{self.client_id}'
        client = self.call('GET', endpoint, self.api_key).json['result']
        response = self.call(
            'PUT', endpoint, self.api_key, json={**client, 'title': 'New'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['result']['title'], 'New')
        self.assertNotIn(b'topsecret', response.data)
        self.assertEqual(self.get_password(), 'topsecret')
        self.assertIn(b'password=topsecret', self.logins[-1])

        self.call(
            'PUT', endpoint, self.api_key, json={**client, 'password': 'other'}
        )
        self.assertEqual(self.get_password(), 'other')

    def test_testing(self):
        for data, password in (
            ({'id': self.client_id, 'password': '********'}, b'topsecret'),
            ({'id': self.client_id, 'password': 'other'}, b'other'),
            ({'password': 'new'}, b'new')
        ):
            response = self.call(
                'POST', '/externalclients/test', self.api_key,
                json={**self.data, **data}
            )
            self.assertTrue(response.json['result']['success'])
            self.assertIn(b'password=' + password, self.logins[-1])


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
            (self.infohash, False)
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
            (self.infohash, True)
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
        self.assertEqual(self.get_status(), {})
        with patch.object(BaseTorrentClient, 'MISSING_TIMEOUT', 0.0):
            self.assertIsNone(self.get_status())

    def test_renamed_files(self):
        """The name of the torrent stays the same, so the files have to be
        asked. Only for the ones that are in one of our folders."""
        self.put()
        paths = []
        for name in ('Renamed/001.cbz', 'loose.cbz', 'other.cbz'):
            paths.append(join(self.volume_folder, name))
            makedirs(dirname(paths[-1]), exist_ok=True)
            with open(paths[-1], 'wb'):
                pass
        self.torrents['b' * 40] = dict(
            self.torrents[self.infohash], download_location='/data/movies'
        )
        self.torrents[self.infohash].update({
            'download_location': self.volume_folder,
            'files': [{'path': 'Renamed/001.cbz'}, {'path': 'loose.cbz'}]
        })
        self.assertEqual(set(get_protected_files(paths)), set(paths[:2]))
        self.assertEqual(self.get_calls('core.get_torrents_status')[-1], [
            {'id': [self.infohash]}, ['files']
        ])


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
                (self.infohash, key == 'torrent_duplicate')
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

    def test_files(self):
        self.torrents[self.infohash] = {
            'hash_string': self.infohash,
            'files': [{'name': 'Example Pack/001.cbz'}]
        }
        self.torrents['b' * 40] = {'hash_string': 'b' * 40}
        self.assertEqual(
            dict(self.client.list_files([self.infohash])), # type: ignore
            {self.infohash: ['Example Pack/001.cbz'], 'b' * 40: None}
        )
        self.assertEqual(
            self.get_calls('torrent_get')[-1]['ids'], [self.infohash]
        )

    def test_shutdown_leaves_client_running(self):
        self.get_status()
        self.client.on_shutdown()
        self.assertEqual(self.get_calls('session_close'), [])


if __name__ == '__main__':
    unittest.main()
