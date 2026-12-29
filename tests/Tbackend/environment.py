# -*- coding: utf-8 -*-

"""
Things that multiple tests need: a real database in a temporary folder, a fake
torrent client and indexer (only on the loopback interface) and torrent files.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from json import dumps
from os import makedirs
from os.path import join
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Any, Callable, Dict, List, Tuple, Union
from unittest import TestCase
from unittest.mock import patch

from bencoding import bencode

from backend.implementations.indexer_throttle import indexer_throttle
from backend.implementations.torrent_file import (fetch_cooldowns,
                                                  parse_torrent, public_links)

Reply = Tuple[int, Dict[str, str], bytes]


def build_torrent(
    name: str = 'Example Pack',
    files: Union[List[str], None] = None,
    private: bool = True
) -> bytes:
    "Build a torrent file. No files means a single file torrent."
    info: Dict[bytes, Any] = {}
    if files is None:
        info[b'length'] = 10
    else:
        info[b'files'] = [
            {
                b'length': 10,
                b'path': [part.encode() for part in file.split('/')]
            }
            for file in files
        ]
    info[b'name'] = name.encode()
    info[b'piece length'] = 16384
    info[b'pieces'] = b'\x01' * 20
    if private:
        info[b'private'] = 1

    return bencode({
        b'announce': b'http://tracker.example/announce',
        b'info': info
    })


class FakeServer:
    "HTTP server on the loopback interface that remembers its requests"

    def __init__(
        self,
        responder: Callable[[str, str, bytes], Reply]
    ) -> None:
        self.requests: List[Tuple[str, str, bytes]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self) -> None:
                body = self.rfile.read(
                    int(self.headers.get('Content-Length', 0))
                )
                outer.requests.append((self.command, self.path, body))
                status, headers, content = responder(
                    self.command, self.path, body
                )
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                try:
                    self.wfile.write(content)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = handle_any
            do_POST = handle_any

            def log_message(self, *args) -> None:
                return

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True
        ).start()
        return

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        return


class FakeQBittorrent(FakeServer):
    "The parts of the qBittorrent API that are used"

    def __init__(self) -> None:
        self.torrents: Dict[str, Dict[str, Any]] = {}
        self.files: Dict[str, List[str]] = {}
        self.deleted: List[bytes] = []
        self.add_response: Reply = (200, {}, b'Ok.')
        self.state_when_added = 'downloading'
        self.path_when_added = '/nonexistent'
        super().__init__(lambda *args: self.respond(*args))
        return

    def put(self, infohash: str, state: str, content_path: str) -> None:
        self.torrents[infohash] = {
            'hash': infohash, 'state': state, 'content_path': content_path,
            'save_path': '/', 'total_size': 10, 'progress': 1.0, 'dlspeed': 0
        }
        return

    def put_folderless(
        self,
        infohash: str,
        save_path: str,
        files: Union[List[str], None]
    ) -> None:
        """Multiple files directly in a folder that other torrents use too. For
        no files, the client gives an error."""
        self.put(infohash, 'stalledUP', save_path)
        self.torrents[infohash]['save_path'] = save_path
        self.files.pop(infohash, None)
        if files is not None:
            self.files[infohash] = files
        return

    @property
    def files_requests(self) -> List[str]:
        "The torrents of which the files were asked"
        return [
            r[1].split('hash=')[1]
            for r in self.requests if '/torrents/files' in r[1]
        ]

    @property
    def add_requests(self) -> List[bytes]:
        return [r[2] for r in self.requests if r[1].endswith('torrents/add')]

    def respond(self, method: str, path: str, body: bytes) -> Reply:
        endpoint = path.split('?')[0].removeprefix('/api/v2/')
        if endpoint == 'app/version':
            return 200, {}, b'v5.0.4'
        if endpoint == 'app/preferences':
            return 200, {}, b'{"web_ui_session_timeout": 3600}'
        if endpoint == 'torrents/info':
            return 200, {'Content-Type': 'application/json'}, dumps([
                t for h, t in self.torrents.items()
                if 'hashes=' not in path or h in path
            ]).encode()
        if endpoint == 'torrents/files':
            infohash = path.split('hash=')[1]
            if infohash not in self.torrents:
                return 404, {}, b''
            if infohash not in self.files:
                return 500, {}, b''
            return 200, {'Content-Type': 'application/json'}, dumps([
                {'index': i, 'name': name, 'size': 10, 'priority': 1}
                for i, name in enumerate(self.files[infohash])
            ]).encode()
        if endpoint == 'torrents/add':
            if self.add_response[2] == b'Ok.':
                start = body.index(b'd8:announce')
                end = body.index(b'\r\n--', start)
                self.put(
                    parse_torrent(body[start:end]).infohash,
                    self.state_when_added, self.path_when_added
                )
            return self.add_response
        if endpoint == 'torrents/delete':
            self.deleted.append(body)
            return 200, {}, b''
        return 404, {}, b''


class EnvironmentTestCase(TestCase):
    "Has a real database with one volume with issues 1 to 5"

    @classmethod
    def setUpClass(cls) -> None:
        from backend.implementations.download_client_manager import \
            DownloadClients
        from backend.implementations.download_prepper_manager import \
            DownloadPreppers
        from backend.implementations.external_client_manager import \
            ExternalClients
        from backend.implementations.indexer_client_manager import \
            IndexerClients
        from backend.implementations.query_builder_manager import QueryBuilders

        ExternalClients.trigger_client_registration()
        DownloadPreppers.trigger_prepper_registration()
        DownloadClients.trigger_client_registration()
        IndexerClients.trigger_client_registration()
        QueryBuilders.trigger_builder_registration()
        return

    def setUp(self) -> None:
        from backend.implementations.external_client_manager import \
            ExternalClients
        from backend.implementations.root_folders import RootFolders
        from backend.internals.db import (DBConnection, DBConnectionManager,
                                          set_db_location, setup_db)
        from backend.internals.server import Server
        from backend.internals.settings import Settings

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = temp.name
        self.download_folder = join(self.folder, 'downloads')
        self.volume_folder = join(self.folder, 'library', 'Example Comics')
        makedirs(self.download_folder)
        makedirs(self.volume_folder)

        patcher = patch('backend.internals.server.WebSocket.emit')
        patcher.start()
        self.addCleanup(patcher.stop)

        # Don't wait between retries of requests to the client
        patcher = patch(
            'backend.base.definitions.Constants.BACKOFF_FACTOR_RETRIES', 0
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        old_file = DBConnection.default_file
        self.addCleanup(setattr, DBConnection, 'default_file', old_file)
        DBConnectionManager.close_connection_of_thread()
        set_db_location(join(self.folder, 'db'))

        self.app = Server().app
        context = self.app.app_context()
        context.push()

        def clear_root_folders() -> None:
            RootFolders._RootFolders__get_folder_mapping.cache_clear()
            return

        def close() -> None:
            DBConnectionManager.close_connection_of_thread()
            context.pop()
            Settings.get_settings.cache_clear()
            clear_root_folders()
            ExternalClients.instances.clear()
            indexer_throttle.reset()
            fetch_cooldowns.clear()
            public_links.clear()

        self.addCleanup(close)
        ExternalClients.instances.clear()
        indexer_throttle.reset()
        fetch_cooldowns.clear()
        public_links.clear()

        Settings.get_settings.cache_clear()
        clear_root_folders()
        with patch.object(Settings, '__init__', return_value=None):
            # Might not be made yet, but the tables aren't there either
            self.settings = Settings()
        setup_db()
        self.settings._insert_missing_settings()
        self.settings.clear_cache()
        self.settings.update({
            'download_folder': self.download_folder,
            'rename_downloaded_files': False
        })
        self.add_volume()
        clear_root_folders()
        return

    def add_volume(self) -> None:
        from backend.internals.db import commit, get_db

        cursor = get_db()
        cursor.execute(
            "INSERT INTO root_folders(id, folder) VALUES (1, ?);",
            (join(self.folder, 'library') + '/',)
        )
        cursor.execute("""
            INSERT INTO volumes(
                id, comicvine_id, title, year, publisher, volume_number,
                description, monitored, root_folder, folder, special_version
            ) VALUES (
                1, 1, 'Example Comics', 1939, 'Example Publishing', 1,
                '', 1, 1, ?, NULL
            );
            """,
            (self.volume_folder,)
        )
        cursor.executemany("""
            INSERT INTO issues(
                id, volume_id, comicvine_id, issue_number,
                calculated_issue_number, date, description, monitored
            ) VALUES (?, 1, ?, ?, ?, '1939-10-01', '', 1);
            """,
            ((i, i, str(i), float(i)) for i in range(1, 6))
        )
        commit()
        return

    def add_qbittorrent(self) -> FakeQBittorrent:
        from backend.internals.db import commit, get_db

        client = FakeQBittorrent()
        self.addCleanup(client.close)
        get_db().execute("""
            INSERT INTO external_download_clients(
                id, enabled, download_type, client_type, title, base_url
            ) VALUES (1, 1, 2, 'qBittorrent', 'Client', ?);
            """,
            (client.url,)
        )
        commit()
        return client

    def add_indexer(
        self,
        url: str,
        skip_vip: bool = False,
        interval: int = 0
    ) -> None:
        from backend.internals.db import commit, get_db

        get_db().execute("""
            INSERT INTO indexer_clients(
                id, enabled, download_type, client_type, title, url,
                api_path, api_key, categories, skip_vip, min_search_interval
            ) VALUES (
                10, 1, 2, 'Torznab', 'Indexer', ?,
                '/api', 'example', '7030', ?, ?
            );
            """,
            (url, skip_vip, interval)
        )
        commit()
        return
