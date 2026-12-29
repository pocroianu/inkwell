# -*- coding: utf-8 -*-

"""
Against an actual qBittorrent instance, which is only available in the CI:

- INKWELL_TEST_QBITTORRENT: Base URL, with user 'admin' and password 'inkwell'.
- INKWELL_TEST_QBITTORRENT_FOLDER: Local folder that is '/downloads' in it.
"""

import unittest
from hashlib import sha1
from os import environ, listdir, makedirs, stat
from os.path import exists, join
from time import monotonic, sleep
from unittest.mock import patch

from bencoding import bencode

from backend.base.custom_exceptions import CredentialInvalid
from backend.features.download_queue import DownloadHandler
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.external_clients.torrent.qBittorrent import \
    qBittorrent
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.torrent_file import parse_torrent
from backend.internals.db import commit, get_db
from tests.Tbackend.environment import EnvironmentTestCase, FakeServer
from tests.Tbackend.library_env import comic

URL = environ.get('INKWELL_TEST_QBITTORRENT', '')
FOLDER = environ.get('INKWELL_TEST_QBITTORRENT_FOLDER', '')
PIECE_LENGTH = 16384


def build_seedable_torrent(name: str, file: str, content: bytes) -> bytes:
    return bencode({
        b'announce': b'http://tracker.invalid/announce',
        b'info': {
            b'files': [{b'length': len(content), b'path': [file.encode()]}],
            b'name': name.encode(),
            b'piece length': PIECE_LENGTH,
            b'pieces': b''.join(
                sha1(content[i:i + PIECE_LENGTH]).digest()
                for i in range(0, len(content), PIECE_LENGTH)
            ),
            b'private': 1
        }
    })


@unittest.skipUnless(URL and FOLDER, 'No qBittorrent instance')
class real_qbittorrent(EnvironmentTestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch(
            'backend.base.definitions.Constants'
            '.EXTERNAL_CLIENT_UPDATE_INTERVAL',
            0.2
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # Different for each test, so that they are different torrents
        self.name = f'Example Pack {self._testMethodName}'
        self.file = 'Example Comics 001 (1939).cbz'
        self.content = comic(10, self.name * 500)
        self.torrent = build_seedable_torrent(
            self.name, self.file, self.content
        )
        self.infohash = parse_torrent(self.torrent).infohash

        self.local = join(FOLDER, 'inkwell')
        makedirs(self.local, exist_ok=True)
        self.storage = join(self.local, self.name)
        self.settings.update({'download_folder': self.local})
        get_db().execute("""
            INSERT INTO external_download_clients(
                id, enabled, download_type, client_type, title, base_url,
                username, password, category
            ) VALUES (
                1, 1, 2, 'qBittorrent', 'Client', ?,
                'admin', 'inkwell', 'inkwell'
            );
            """,
            (URL,)
        )
        commit()
        RemoteMappings.add(1, '/downloads', FOLDER)
        commit()

        indexer = FakeServer(lambda *_: (200, {}, self.torrent))
        self.addCleanup(indexer.close)
        self.add_indexer(indexer.url)
        self.indexer_url = indexer.url

        self.client = ExternalClients.get_all_torrent_clients()[0]
        self.addCleanup(self.client.delete_download, self.infohash, True)
        self.handler = DownloadHandler()
        self.handler.queue.clear()
        self.addCleanup(self.handler.queue.clear)
        self.addCleanup(self.handler.stop_handle)

    def place_files(self) -> None:
        "Let the client find the complete files, as it can't download them"
        makedirs(self.storage)
        with open(join(self.storage, self.file), 'wb') as f:
            f.write(self.content)

    def grab(self) -> None:
        self.handler.add(
            self.indexer_url + '/dl', 10, 'Example Comics #1 (1939)', 1, None,
            'http://indexer.example/t/1', False
        )

    def wait_for(self, condition) -> None:
        deadline = monotonic() + 30
        while not condition():
            self.assertLess(
                monotonic(), deadline,
                f'Timed out: {self.client.get_all_torrents()}'
            )
            sleep(0.1)

    def assert_seeding(self) -> None:
        self.assertIn(self.infohash, self.client.get_all_torrents())
        self.assertEqual(listdir(self.storage), [self.file])
        with open(join(self.storage, self.file), 'rb') as f:
            self.assertEqual(f.read(), self.content)

    def test_credentials(self) -> None:
        qBittorrent.test(URL, 'admin', 'inkwell')
        with self.assertRaises(CredentialInvalid):
            qBittorrent.test(URL, 'admin', 'wrong')

    def test_import_keeps_seeding(self) -> None:
        self.place_files()
        self.grab()
        self.wait_for(lambda: not self.handler.queue)

        imported = join(self.volume_folder, self.file)
        with open(imported, 'rb') as f:
            self.assertEqual(f.read(), self.content)
        self.assertNotEqual(
            stat(imported).st_ino, stat(join(self.storage, self.file)).st_ino
        )
        self.assert_seeding()
        self.assertEqual(
            dict(self.client.list_files([self.infohash])),
            {self.infohash: [f'{self.name}/{self.file}']}
        )

    def test_already_in_client(self) -> None:
        self.place_files()
        for expected in (False, True):
            self.assertEqual(
                self.client.add_download(
                    '', '/downloads/inkwell', None, self.torrent
                ),
                (self.infohash, expected)
            )
            self.wait_for(
                lambda: self.infohash in self.client.get_all_torrents()
            )
        self.grab()
        self.wait_for(lambda: not self.handler.queue)
        self.assertTrue(exists(join(self.volume_folder, self.file)))
        self.assert_seeding()

    def test_cancel_while_downloading(self) -> None:
        self.grab()
        self.wait_for(
            lambda: self.infohash in self.client.get_all_torrents()
        )
        download = self.handler.queue[0]
        thread = download.download_thread
        assert thread is not None
        self.handler.remove(download.id)
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertFalse(exists(join(self.volume_folder, self.file)))
        self.assertIn(self.infohash, self.client.get_all_torrents())


if __name__ == '__main__':
    unittest.main()
