# -*- coding: utf-8 -*-

import unittest
from os import listdir, makedirs, stat, symlink
from os.path import dirname, exists, join
from sqlite3 import OperationalError
from tempfile import mkdtemp
from threading import Event, current_thread
from typing import Any, Dict, List, Union
from unittest.mock import patch

from requests import ConnectionError as RequestsConnectionError

from backend.base.custom_exceptions import (ClientNotWorking,
                                            EnqueuingDownloadFailure)
from backend.base.definitions import (BrokenClientReason, Constants,
                                      DownloadService, DownloadState,
                                      EnqueuingDownloadFailureReason as EDFR)
from backend.features.download_queue import DownloadHandler
from backend.implementations.blocklist import (blocklist_contains,
                                              get_blocklist)
from backend.implementations.download_clients.base import BaseDirectDownload
from backend.implementations.download_clients.DDL import DDLDownload
from backend.implementations.download_clients.Torrent import TorrentDownload
from backend.implementations.external_client_manager import (
    BaseTorrentClient, ExternalClients)
from backend.implementations.indexer_clients.torrent.Torznab import \
    TorznabIndexer
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.torrent_file import parse_torrent, public_links
from backend.internals.db import commit, get_db
from backend.internals.server import AddedToQueueEvent
from tests.Tbackend.environment import (EnvironmentTestCase, FakeServer, Reply,
                                        build_torrent)
from tests.Tbackend.library_env import comic

ISSUE_FILE = 'Example Comics 001 (1939).cbz'


class QueueTestCase(EnvironmentTestCase):
    def setUp(self) -> None:
        super().setUp()
        for target, value in (
            (
                'backend.base.definitions.Constants'
                '.EXTERNAL_CLIENT_UPDATE_INTERVAL',
                0.02
            ),
            # Any attempt to use this means info is leaked
            (
                'backend.implementations.download_clients.Torrent'
                '.Magnet2Torrent',
                None
            )
        ):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.client = self.add_qbittorrent()
        self.torrent = build_torrent('Example Pack', [ISSUE_FILE])
        self.infohash = parse_torrent(self.torrent).infohash
        self.torrent_reply: Reply = (200, {}, self.torrent)
        self.indexer = FakeServer(lambda *_: self.torrent_reply)
        self.addCleanup(self.indexer.close)
        self.add_indexer(self.indexer.url)

        # The torrent on disk
        self.storage = join(self.download_folder, 'Example Pack')
        makedirs(self.storage)
        with open(join(self.storage, ISSUE_FILE), 'wb') as f:
            f.write(b'0123456789')
        self.client.path_when_added = self.storage

        self.handler = DownloadHandler()
        self.handler.queue.clear()

        self.addCleanup(self.stop_queue)
        return

    def stop_queue(self) -> None:
        self.handler.stop_handle()
        self.handler.queue.clear()
        return

    def grab(
        self,
        title: str = 'Example Comics #1 (1939)',
        issue_id: Union[int, None] = None,
        force: bool = False
    ) -> List[Dict[str, Any]]:
        return self.handler.add(
            self.indexer.url + '/dl?apikey=example', 10, title, 1, issue_id,
            'http://indexer.example/t/1', force
        )

    def wait_until_done(self) -> None:
        for download in list(self.handler.queue):
            assert download.download_thread is not None
            download.download_thread.join(10)
            self.assertFalse(download.download_thread.is_alive())
        return

    def wait_for(self, condition) -> None:
        from time import monotonic, sleep
        deadline = monotonic() + 10
        while not condition():
            self.assertLess(monotonic(), deadline, 'Timed out')
            sleep(0.01)
        return

    def rows(self) -> List[Dict[str, Any]]:
        commit()
        return get_db().execute(
            "SELECT * FROM download_queue;"
        ).fetchalldict()

    def history(self) -> List[bool]:
        commit()
        return [bool(row[0]) for row in get_db().execute(
            "SELECT success FROM download_history;"
        ).fetchall()]

    def wait_for_listings(self, count: int = 3) -> None:
        before = len(self.client.requests)
        self.wait_for(lambda: len(self.client.requests) > before + count)
        return

    def check_missing_torrent(self) -> None:
        "Gone for too long, so it's a failure but the files are kept"
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.client.torrents.clear()
        with patch.object(BaseTorrentClient, 'MISSING_TIMEOUT', 0.1):
            self.wait_until_done()
        self.assert_done()
        self.assert_imported(False)
        self.assertEqual(self.history(), [False])
        self.assertEqual(self.client.deleted, [])
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])
        self.assertIsNone(
            get_db().execute("SELECT 1 FROM blocklist;").fetchone()
        )
        return

    def check_temporarily_missing(self) -> None:
        "E.g. the client restarts and doesn't have its torrents loaded yet"
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        torrents = dict(self.client.torrents)
        self.client.torrents.clear()
        self.wait_for_listings()
        self.assertEqual(len(self.handler.queue), 1)
        self.assertEqual(len(self.rows()), 1)
        self.client.torrents.update(torrents)
        self.assert_torrent_untouched()

        self.client.torrents[self.infohash]['state'] = 'uploading'
        self.wait_for(lambda: exists(join(self.volume_folder, ISSUE_FILE)))
        self.wait_for(lambda: self.history() == [True])
        return

    def assert_torrent_untouched(self) -> None:
        self.assertEqual(self.client.deleted, [])
        self.assertIn(self.infohash, self.client.torrents)
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])
        with open(join(self.storage, ISSUE_FILE), 'rb') as f:
            self.assertEqual(f.read(), b'0123456789')
        return

    def assert_imported(self, imported: bool = True) -> None:
        self.assertEqual(
            exists(join(self.volume_folder, ISSUE_FILE)), imported
        )
        return

    def assert_done(self) -> None:
        self.assertEqual(self.handler.queue, [])
        self.assertEqual(self.rows(), [])
        return


class keeping_torrents_seeding(QueueTestCase):
    def test_default_is_on(self):
        self.assertIs(self.settings.sv.keep_torrents_seeding, True)

    def test_success(self):
        self.client.state_when_added = 'stalledUP'
        self.grab()
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()
        # Uploaded the exact file, instead of a link
        self.assertEqual(len(self.client.add_requests), 1)
        self.assertIn(self.torrent, self.client.add_requests[0])
        self.assertNotIn(b'name="urls"', self.client.add_requests[0])

    def test_folder_with_one_file(self):
        """The client then gives the path to the file. It should still be
        treated as a folder, so the file is checked and keeps its name."""
        self.client.put(
            self.infohash, 'stalledUP', join(self.storage, ISSUE_FILE)
        )
        torrent = self.client.torrents[self.infohash]
        torrent['save_path'] = self.download_folder
        client = ExternalClients.get_all_torrent_clients()[0]
        for name, storage in (
            # Folder could be of others too, so only the file is certain
            ('Other', join(self.storage, ISSUE_FILE)),
            ('Example', join(self.storage, ISSUE_FILE)),
            ('Example Pack', self.storage)
        ):
            torrent['name'] = name
            self.assertEqual(
                client.get_all_torrents()[self.infohash]['storage'], storage
            )

        self.grab()
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()

    def test_api_key_not_shown(self):
        download, = self.grab()
        self.assertNotIn('apikey', str(download))
        self.assertNotIn('apikey', str(self.handler.get_all()))
        self.assertNotIn(
            'apikey', str(AddedToQueueEvent(self.handler.queue[0]).get_body())
        )
        self.assertNotIn('apikey', str(self.rows()))

        self.handler.remove(download['id'], blocklist=True)
        commit()
        self.wait_until_done()
        entry, = get_blocklist()
        self.assertNotIn('apikey', str(entry))
        self.assertNotIn('apikey', str(get_db().execute(
            "SELECT * FROM blocklist;"
        ).fetchalldict()))
        self.assertTrue(blocklist_contains(
            self.indexer.url + '/dl?apikey=example'
        ))

    def test_downloading_first(self):
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.assert_imported(False)
        self.client.torrents[self.infohash]['state'] = 'uploading'
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()

    def test_every_seeding_handling_only_copies(self):
        for handling in ('complete', 'copy'):
            for state in ('uploading', 'stoppedUP', 'pausedUP', 'queuedUP'):
                with self.subTest(handling=handling, state=state):
                    self.settings.update({'seeding_handling': handling})
                    self.client.torrents.clear()
                    self.client.state_when_added = state
                    self.grab()
                    self.wait_until_done()
                    self.assert_done()
                    self.assert_imported()
                    self.assert_torrent_untouched()

    def test_cancel(self):
        download_id = self.grab()[0]['id']
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        thread = self.handler.queue[0].download_thread
        self.handler.remove(download_id)
        thread.join(10)
        self.assert_done()
        self.assert_imported(False)
        self.assert_torrent_untouched()

    def test_clearing_queue(self):
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        thread = self.handler.queue[0].download_thread
        self.handler.remove_all()
        thread.join(10)
        self.assert_done()
        self.assert_torrent_untouched()

    def test_failure(self):
        for state in ('error', 'missingFiles'):
            with self.subTest(state=state):
                self.client.torrents.clear()
                self.client.state_when_added = state
                self.grab()
                self.wait_until_done()
                self.assert_done()
                self.assert_imported(False)
                self.assert_torrent_untouched()

    def test_stalled_timeout(self):
        self.client.state_when_added = 'stalledDL'
        with patch(
            'backend.implementations.external_client_manager.time',
            side_effect=iter(range(0, 1_000_000, 100)).__next__
        ):
            self.settings.update({'failing_download_timeout': 60})
            self.grab()
            self.wait_until_done()
        self.assert_done()
        self.assert_imported(False)
        self.assert_torrent_untouched()

    def test_shutdown_keeps_everything(self):
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.handler.stop_handle()
        self.assertEqual(len(self.rows()), 1)
        self.assert_torrent_untouched()

    def test_volume_deletion(self):
        from backend.base.custom_exceptions import VolumeDownloadedFor
        from backend.implementations.volumes import Volume

        self.grab()
        self.assertRaises(
            VolumeDownloadedFor, Volume(1).delete, delete_folder=True
        )
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.client.torrents[self.infohash]['state'] = 'uploading'
        self.wait_until_done()
        self.assert_imported()
        Volume(1).delete(delete_folder=True)
        self.assert_imported(False)
        self.assert_torrent_untouched()

    def test_unknown_state_waits(self):
        self.client.state_when_added = 'someNewState'
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        for state in ('moving', 'unknown', 'checkingUP', 'checkingResumeData'):
            self.client.torrents[self.infohash]['state'] = state
            count = len(self.client.requests)
            self.wait_for(lambda: len(self.client.requests) > count + 2)
            self.assertEqual(
                self.handler.queue[0].state, DownloadState.DOWNLOADING_STATE
            )
        self.assert_imported(False)
        self.assert_torrent_untouched()

    def test_removed_from_client_by_user(self):
        self.check_missing_torrent()

    def test_temporarily_missing(self):
        self.check_temporarily_missing()

    def test_missing_mapping_waits(self):
        self.client.path_when_added = '/remote/Example Pack'
        self.client.state_when_added = 'uploading'
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.assertEqual(len(self.rows()), 1)
        self.client.torrents[self.infohash]['content_path'] = self.storage
        self.wait_until_done()
        self.assert_imported()

    def test_save_folder_is_never_imported(self):
        """Torrent without own folder is reported as the complete save path."""
        self.client.put(self.infohash, 'uploading', self.storage)
        self.client.torrents[self.infohash].update({
            'content_path': '/remote', 'save_path': '/remote/'
        })
        client = ExternalClients.get_all_torrent_clients()[0]
        for key in ('save_path', 'download_path'):
            self.client.torrents[self.infohash].update({
                'save_path': '/elsewhere', key: '/remote/'
            })
            torrent = client.get_all_torrents()[self.infohash]
            self.assertIsNone(torrent['storage'])
            self.assertEqual(torrent['folder'], '/remote/')

    def test_torrent_inside_volume_folder(self):
        """Importing would first delete the 'old' file: the torrent itself."""
        path = join(self.volume_folder, 'Example Pack')
        makedirs(path)
        with open(join(path, ISSUE_FILE), 'wb') as f:
            f.write(b'0123456789')
        self.client.path_when_added = path
        self.client.state_when_added = 'uploading'
        self.grab()
        self.wait_until_done()
        self.assert_done()
        self.assertEqual(listdir(path), [ISSUE_FILE])
        self.assertEqual(self.client.deleted, [])

    def test_failing_import(self):
        self.client.state_when_added = 'uploading'
        with patch(
            'backend.features.download_queue.PostProcessorExternalCopySeeding'
            '.seeding',
            side_effect=OSError('Disk full')
        ):
            self.grab()
            self.wait_until_done()
        self.assert_done()
        self.assert_torrent_untouched()
        history = get_db().execute(
            "SELECT success FROM download_history;"
        ).fetchall()
        self.assertEqual([bool(h[0]) for h in history], [False])

    def test_destructive_post_processing_is_never_used(self):
        from backend.features import post_processing as pp
        names = ('success', 'canceled', 'failed', 'perm_failed', 'shutdown')
        classes = (
            pp.PostProcessor, pp.PostProcessorExternalComplete,
            pp.PostProcessorExternalCopySeeding
        )
        with patch.object(
            pp.PostProcessingContext, 'delete_file',
            side_effect=AssertionError
        ) as delete_file:
            for cls in classes:
                for name in names:
                    if name not in cls.__dict__:
                        continue
                    patcher = patch.object(
                        cls, name, side_effect=AssertionError
                    )
                    patcher.start()
                    self.addCleanup(patcher.stop)

            for state in ('uploading', 'stoppedUP', 'error'):
                self.client.torrents.clear()
                self.client.state_when_added = state
                self.grab()
                self.wait_until_done()
                self.assert_done()
        delete_file.assert_not_called()
        self.assert_torrent_untouched()


class torrents_already_in_client(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.client.put(self.infohash, 'stalledUP', self.storage)
        return

    def test_imported_without_adding(self):
        self.grab()
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()
        self.assertEqual(self.client.add_requests, [])

    def test_never_deleted_whatever_the_settings(self):
        for handling in ('complete', 'copy'):
            for state in ('uploading', 'stoppedUP', 'error'):
                with self.subTest(handling=handling, state=state):
                    self.settings.update({
                        'keep_torrents_seeding': False,
                        'seeding_handling': handling
                    })
                    self.client.torrents[self.infohash]['state'] = state
                    self.grab()
                    self.wait_until_done()
                    self.assert_done()
                    self.assert_torrent_untouched()

    def test_never_deleted_when_canceled(self):
        self.settings.update({'keep_torrents_seeding': False})
        self.client.torrents[self.infohash]['state'] = 'downloading'
        download_id = self.grab()[0]['id']
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.assertTrue(self.rows()[0]['was_in_client'])
        thread = self.handler.queue[0].download_thread
        self.handler.remove(download_id)
        thread.join(10)
        self.assert_torrent_untouched()

    def test_canceled_while_client_is_down(self):
        """Not known whether the torrent was in the client already."""
        self.settings.update({'keep_torrents_seeding': False})
        with patch.object(
            ExternalClients.get_client(1), 'find_torrent',
            side_effect=ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)
        ):
            download_id = self.grab()[0]['id']
            thread = self.handler.queue[0].download_thread
            self.assertTrue(thread.is_alive())
            self.handler.remove(download_id)
            thread.join(10)
        self.assert_done()
        self.assert_torrent_untouched()


    def test_added_by_user_right_after_check(self):
        """Not there when we look for it, but there when we add it."""
        self.settings.update({'keep_torrents_seeding': False})
        torrents = dict(self.client.torrents)
        torrents[self.infohash]['state'] = 'stoppedUP'
        self.client.torrents.clear()
        self.client.add_response = (200, {}, b'Fails.')
        original = self.client.respond

        def respond(method, path, body):
            if path.endswith('torrents/add'):
                self.client.torrents.update(torrents)
            return original(method, path, body)

        with patch.object(self.client, 'respond', respond):
            self.grab()
            self.wait_until_done()
        self.assertEqual(len(self.client.add_requests), 1)
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()


class not_keeping_torrents_seeding(QueueTestCase):
    "Behaviour when the user turns off the setting"

    def setUp(self) -> None:
        super().setUp()
        self.settings.update({'keep_torrents_seeding': False})
        return

    def test_copy_then_delete(self):
        self.client.state_when_added = 'uploading'
        self.grab()
        self.wait_for(lambda: self.rows()[0]['files_copied'])
        self.assert_imported()
        self.assert_torrent_untouched()
        self.client.torrents[self.infohash]['state'] = 'stoppedUP'
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assertEqual(len(self.client.deleted), 1)
        self.assertFalse(exists(self.storage))

    def test_finished_before_noticed(self):
        """Files have to be imported before they're deleted."""
        self.client.state_when_added = 'stoppedUP'
        self.grab()
        self.wait_until_done()
        self.assert_imported()

    def test_unknown_state_waits(self):
        self.client.state_when_added = 'someNewState'
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.assert_torrent_untouched()

    def test_missing(self):
        self.check_missing_torrent()

    def test_temporarily_missing(self):
        self.check_temporarily_missing()

    def test_missing_after_import(self):
        """User removed it before the seeding was done, which is no failure."""
        self.client.state_when_added = 'uploading'
        self.grab()
        self.wait_for(lambda: self.rows()[0]['files_copied'])
        self.client.torrents.clear()
        with patch.object(BaseTorrentClient, 'MISSING_TIMEOUT', 0.1):
            self.wait_until_done()
        self.assert_done()
        self.assertEqual(self.history(), [True])
        self.assertEqual(self.client.deleted, [])
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])

    def test_canceled_before_location_is_known(self):
        """Something else in the download folder can have the same name."""
        self.client.path_when_added = ''
        download_id = self.grab()[0]['id']
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        thread = self.handler.queue[0].download_thread
        self.handler.remove(download_id)
        thread.join(10)
        self.assert_done()
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])

    def test_client_down_while_downloading(self):
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        with patch.object(
            self.client, 'respond', return_value=(500, {}, b'')
        ):
            count = len(self.client.requests)
            self.wait_for(lambda: len(self.client.requests) > count + 2)
        self.assertEqual(len(self.handler.queue), 1)
        self.assert_torrent_untouched()


class restarting(QueueTestCase):
    def restart(self) -> None:
        self.handler.stop_handle()
        self.handler.queue.clear()
        ExternalClients.instances.clear()
        self.indexer.requests.clear()
        self.client.requests.clear()
        self.handler.load_downloads().join(10)
        return

    def test_continue_without_indexer(self):
        self.grab(issue_id=1)
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        row = self.rows()[0]
        self.assertEqual(row['external_id'], self.infohash)
        self.assertEqual(row['torrent_file'], self.torrent)
        self.assertEqual(row['torrent_name'], 'Example Pack')
        self.assertEqual(row['issue_id'], 1)
        self.assertFalse(row['was_in_client'])

        self.restart()
        self.assertEqual(self.indexer.requests, [])
        download = self.handler.queue[0]
        assert isinstance(download, TorrentDownload)
        self.assertEqual(download.external_id, self.infohash)
        self.assertEqual(download.issue_id, 1)

        self.client.torrents[self.infohash]['state'] = 'uploading'
        self.wait_until_done()
        self.assertEqual(self.client.add_requests, [])
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()

    def test_not_added_yet(self):
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.handler.stop_handle()
        get_db().execute("UPDATE download_queue SET external_id = NULL;")
        commit()
        self.client.torrents.clear()
        self.restart()
        self.wait_for(lambda: self.infohash in self.client.torrents)
        self.assertEqual(self.indexer.requests, [])

    def test_removed_while_not_running(self):
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.handler.stop_handle()
        self.client.torrents.clear()
        with patch.object(BaseTorrentClient, 'MISSING_TIMEOUT', 0.1):
            self.restart()
            self.wait_until_done()
        self.assert_done()
        self.assertEqual(self.client.add_requests, [])

    def test_old_row(self):
        """Rows from before the new columns only have the magnet link."""
        get_db().execute("""
            INSERT INTO download_queue(
                volume_id, client_type, external_client_id, download_link,
                covered_issues, force_original_name, source_type, source_name
            ) VALUES (
                1, 'torrent', 1, ?, '1.0', 0, 'Torrent', 'Indexer'
            );
            """,
            (f'magnet:?xt=urn:btih:{self.infohash}&dn=Example&tr=x',)
        )
        commit()
        self.client.put(self.infohash, 'uploading', self.storage)
        self.restart()
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()

    def test_old_row_not_in_client(self):
        """Not known whether the torrent is private."""
        get_db().execute("""
            INSERT INTO download_queue(
                volume_id, client_type, external_client_id, download_link,
                covered_issues, force_original_name, source_type, source_name
            ) VALUES (
                1, 'torrent', 1, ?, '1.0', 0, 'Torrent', 'Indexer'
            );
            """,
            (f'magnet:?xt=urn:btih:{self.infohash}&dn=Example&tr=x',)
        )
        commit()
        self.restart()
        self.wait_until_done()
        self.assert_done()
        self.assertEqual(self.client.add_requests, [])
        self.assertEqual(self.history(), [False])


class adding_to_client(QueueTestCase):
    def test_refused(self):
        for reply in (
            (200, {}, b'Fails.'), (415, {}, b''), (409, {}, b''),
            (
                200, {},
                b'{"success_count": 0, "failure_count": 1, "pending_count": 0}'
            )
        ):
            with self.subTest(reply=reply):
                self.client.add_response = reply
                self.grab()
                self.wait_until_done()
                self.assert_done()
                self.assertEqual(listdir(self.storage), [ISSUE_FILE])
        # Not the fault of the release
        self.assertIsNone(
            get_db().execute("SELECT 1 FROM blocklist;").fetchone()
        )

    def test_refused_because_already_added(self):
        """Added by something else right after we checked."""
        client = ExternalClients.get_client(1)
        self.client.add_response = (200, {}, b'Fails.')
        self.client.put(self.infohash, 'uploading', self.storage)
        self.assertEqual(
            client.add_download('', '/', None, self.torrent),
            (self.infohash, True)
        )

    def test_new_response_format(self):
        self.client.add_response = (
            200, {},
            b'{"success_count": 1, "failure_count": 0, "pending_count": 0}'
        )
        self.assertEqual(
            ExternalClients.get_client(1).add_download(
                '', '/', None, self.torrent
            ),
            (self.infohash, False)
        )

    def test_not_listed_immediately(self):
        client = ExternalClients.get_client(1)
        self.client.add_response = (200, {}, b'')
        client.add_download('', '/', None, self.torrent)
        self.assertIsNotNone(client.get_download(self.infohash))

    def test_missing_time(self):
        client = ExternalClients.get_client(1)
        now = 1000.0

        def is_missing(seconds: float) -> bool:
            nonlocal now
            now += seconds
            client.last_update = 0.0
            try:
                return client.get_download(self.infohash) is None
            except ClientNotWorking:
                return False

        with patch(
            'backend.implementations.external_client_manager.time',
            lambda: now
        ):
            for _ in range(20):
                self.assertFalse(is_missing(30.0))
            # Time that the client isn't working doesn't count
            with patch.object(
                self.client, 'respond', return_value=(500, {}, b'')
            ):
                self.assertFalse(is_missing(5000.0))
            self.assertFalse(is_missing(5000.0))
            self.assertTrue(is_missing(30.0))

            # Starts again after it was seen
            self.client.put(self.infohash, 'downloading', self.storage)
            self.assertFalse(is_missing(30.0))
            self.client.torrents.clear()
            self.assertFalse(is_missing(30.0))
            self.assertFalse(is_missing(30.0))

    def test_database_locked(self):
        """The thread should survive it."""
        import backend.features.download_queue as dq
        real_get_db = dq.get_db
        failures: List[int] = []

        def get_db_or_fail(*args, **kwargs):
            if (
                current_thread().name.startswith('ExternalDownload')
                and len(failures) < 4
            ):
                failures.append(1)
                raise OperationalError('database is locked')
            return real_get_db(*args, **kwargs)

        self.client.state_when_added = 'uploading'
        with patch.object(dq, 'get_db', get_db_or_fail):
            self.grab()
            self.wait_until_done()
        self.assertEqual(len(failures), 4)
        self.assert_done()
        self.assert_imported()
        self.assertEqual(self.history(), [True])
        self.assertEqual(len(self.client.add_requests), 1)
        self.assert_torrent_untouched()

    def test_mapped_download_folder(self):
        """Also when the folder is stored without a slash at the end, like the
        default value was."""
        RemoteMappings.add(1, '/data/torrents', self.download_folder)
        for folder in (self.download_folder, self.download_folder + '/'):
            with self.subTest(folder=folder):
                self.settings._Settings__store({'download_folder': folder})
                self.client.torrents.clear()
                self.grab()
                self.wait_for(lambda: self.client.add_requests)
                self.assertIn(
                    b'name="savepath"\r\n\r\n/data/torrents/\r\n',
                    self.client.add_requests[-1]
                )
                self.stop_queue()
                self.client.requests.clear()

    def test_same_release_twice(self):
        self.assertEqual(len(self.grab()), 1)
        self.assertEqual(self.grab(), [])


class emptying_download_folder(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        with open(join(self.download_folder, 'other.cbz'), 'wb'):
            pass
        self.ghost = '.inkwell-download-' + 'a' * 32
        makedirs(join(self.download_folder, self.ghost))
        with open(join(self.download_folder, self.ghost, 'x.cbz'), 'wb'):
            pass
        return

    def assert_only_ghost_deleted(self) -> None:
        self.assertEqual(
            sorted(self.handler.empty_download_folder()),
            ['Example Pack', 'other.cbz']
        )
        self.assertEqual(
            sorted(listdir(self.download_folder)), ['Example Pack', 'other.cbz']
        )
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])
        self.assertEqual(self.client.deleted, [])
        return

    def test_torrents_are_kept(self):
        self.client.put(self.infohash, 'uploading', '/remote/Example Pack')
        self.assert_only_ghost_deleted()

    def test_torrent_of_unknown_client(self):
        self.assert_only_ghost_deleted()

    def test_no_client(self):
        """The client could be deleted from Inkwell, but still be seeding."""
        ExternalClients.delete_client(1)
        commit()
        self.assert_only_ghost_deleted()

    def test_links_are_kept(self):
        name = '.inkwell-download-' + 'b' * 32
        symlink(self.storage, join(self.download_folder, name))
        self.assertIn(name, self.handler.empty_download_folder())
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])

    def test_running_import(self):
        from backend.features.post_processing import running_imports

        folder = mkdtemp(prefix='.inkwell-', dir=self.download_folder)
        with running_imports:
            self.handler.empty_download_folder()
            self.assertTrue(exists(folder))
        self.handler.empty_download_folder()
        self.assertFalse(exists(folder))

    def test_nothing_deleted_when_uncertain(self):
        with patch.object(
            self.client, 'respond', return_value=(500, {}, b'')
        ):
            self.assertRaises(
                ClientNotWorking, self.handler.empty_download_folder
            )
        self.assertEqual(len(listdir(self.download_folder)), 3)


class direct_downloads(QueueTestCase):
    "They're in the same folder as the torrents and can have the same names"

    def setUp(self) -> None:
        super().setUp()
        self.release = Event()
        self.started = Event()
        self.content = b'direct'
        self.web = FakeServer(self.serve)
        self.addCleanup(self.web.close)
        self.addCleanup(self.release.set)
        self.is_blocking = False
        # The file of a torrent
        self.torrent_file = join(self.download_folder, ISSUE_FILE)
        return

    def serve(self, *_) -> Reply:
        if self.is_blocking:
            self.started.set()
            self.release.wait(10)
        return 200, {
            'Content-Disposition': f'attachment; filename="{ISSUE_FILE}"'
        }, self.content

    def make_download(self) -> BaseDirectDownload:
        download = DDLDownload(
            self.web.url + '/file', 1, 1.0, DownloadService.GETCOMICS,
            'GetComics', None, None, None
        )
        # After the name was chosen, the torrent client makes its file
        with open(self.torrent_file, 'wb') as f:
            f.write(b'0123456789')
        self.inode = stat(self.torrent_file).st_ino
        return download

    def queue(self, download: BaseDirectDownload) -> None:
        self.handler._DownloadHandler__prepare_downloads_for_queue( # type: ignore
            [download], False
        )
        return

    def assert_torrent_file_untouched(self) -> None:
        with open(self.torrent_file, 'rb') as f:
            self.assertEqual(f.read(), b'0123456789')
        self.assertEqual(stat(self.torrent_file).st_ino, self.inode)
        # Nothing of us is left behind
        self.assertEqual(
            sorted(listdir(self.download_folder)), [ISSUE_FILE, 'Example Pack']
        )
        return

    def test_import(self):
        self.content = comic(30)
        self.queue(self.make_download())
        self.handler._process_queue()
        self.wait_until_done()
        self.assert_done()
        self.assertEqual(self.history(), [True])
        with open(join(self.volume_folder, ISSUE_FILE), 'rb') as f:
            self.assertEqual(f.read(), self.content)
        self.assert_torrent_file_untouched()

    def test_failed(self):
        download = self.make_download()
        self.queue(download)
        download._size = 1000
        self.handler._process_queue()
        self.wait_until_done()
        self.assert_done()
        self.assertEqual(self.history(), [False])
        self.assert_torrent_file_untouched()

    def test_canceled_while_queued(self):
        download = self.make_download()
        self.queue(download)
        self.handler.remove(download.id)
        self.assert_done()
        self.assert_torrent_file_untouched()

    def test_canceled_while_downloading(self):
        download = self.make_download()
        self.is_blocking = True
        self.queue(download)
        self.handler._process_queue()
        self.assertTrue(self.started.wait(10))
        # Not seen as a ghost file while it's downloading
        self.handler.empty_download_folder()
        self.assertTrue(exists(dirname(download.files[0])))

        download.state = DownloadState.CANCELED_STATE
        self.release.set()
        self.wait_until_done()
        self.assert_done()
        self.assert_torrent_file_untouched()

    def test_restart(self):
        download = self.make_download()
        self.is_blocking = True
        self.queue(download)
        self.handler._process_queue()
        self.assertTrue(self.started.wait(10))
        download.state = DownloadState.SHUTDOWN_STATE
        self.release.set()
        download.download_thread.join(10)
        self.assertEqual(len(self.rows()), 1)
        self.assert_torrent_file_untouched()

        self.is_blocking = False
        self.content = comic(30)
        self.handler.queue.clear()
        self.handler.load_downloads().join(10)
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_file_untouched()


    def run_two(self) -> None:
        "The first one is expected to fail, the second one to be imported"
        self.assertEqual(
            self.settings.sv.concurrent_direct_downloads, 1
        )
        first, second = self.make_download(), self.make_download()
        self.queue(first)
        self.queue(second)
        self.fail_for(first)
        self.handler._process_queue()
        self.wait_for(lambda: not self.handler.queue)
        return

    def fail_for(self, download: BaseDirectDownload) -> None:
        self.failing_thread = f'DownloadThread-{download.id}'
        return

    def should_fail(self) -> bool:
        return current_thread().name == self.failing_thread

    def test_unreachable_host(self):
        """It should not stay in the queue, blocking the next one."""
        self.content = comic(30)
        real_fetch = DDLDownload._fetch_pure_link

        def fetch(download, *args, **kwargs):
            if self.should_fail():
                raise RequestsConnectionError
            return real_fetch(download, *args, **kwargs)

        self.failing_thread = ''
        with patch.object(DDLDownload, '_fetch_pure_link', fetch):
            self.run_two()
        self.assert_done()
        self.assertEqual(self.history(), [False, True])
        self.assert_imported()
        self.assert_torrent_file_untouched()

    def test_database_locked(self):
        import backend.features.download_queue as dq
        import backend.features.post_processing as pp
        self.content = comic(30)
        real_get_db = pp.get_db

        # Sometimes and permanently
        for max_failures, rows, history in (
            (2, 0, [False, True]), (1000, 1, [True])
        ):
            with self.subTest(max_failures=max_failures):
                failures: List[int] = []

                def get_db_or_fail(*args, **kwargs):
                    if self.should_fail() and len(failures) < max_failures:
                        failures.append(1)
                        raise OperationalError('database is locked')
                    return real_get_db(*args, **kwargs)

                self.failing_thread = ''
                with patch.object(pp, 'get_db', get_db_or_fail), \
                        patch.object(dq, 'get_db', get_db_or_fail), \
                        patch.object(Constants, 'DB_FAILURE_DELAY', 0.01):
                    self.run_two()
                # Tried again after a restart
                self.assertEqual(len(self.rows()), rows)
                self.assertEqual(self.history(), history)
                self.assert_torrent_file_untouched()
                get_db().execute("DELETE FROM download_history;")

    def test_removing_when_thread_is_dead(self):
        for state in (
            DownloadState.DOWNLOADING_STATE, DownloadState.IMPORTING_STATE,
            DownloadState.FAILED_STATE
        ):
            with self.subTest(state=state):
                download = self.make_download()
                self.queue(download)
                download.state = state
                self.handler.remove(download.id)
                self.assert_done()

    def test_leftovers_of_crash(self):
        leftover = join(
            self.download_folder, '.inkwell-download-' + 'a' * 32
        )
        others = [
            join(self.download_folder, name)
            for name in ('.inkwell-download-other', 'Example', '.hidden')
        ]
        for folder in (leftover, *others):
            makedirs(folder)
        linked = join(self.download_folder, '.inkwell-download-' + 'b' * 32)
        symlink(others[1], linked)

        self.content = comic(30)
        self.queue(self.make_download())
        self.handler.queue.clear()
        self.handler.load_downloads().join(10)
        self.wait_until_done()
        self.assert_imported()
        self.assertFalse(exists(leftover))
        for path in (*others, linked, self.torrent_file):
            self.assertTrue(exists(path), path)


class magnet_links(QueueTestCase):
    "Any use of `Magnet2Torrent` fails these tests, except when it's patched"

    def setUp(self) -> None:
        super().setUp()
        self.magnet = f'magnet:?tr=http://t.example/a&xt=urn:btih:{"a" * 40}'
        return

    def grab_link(self, link: str) -> List[Dict[str, Any]]:
        return self.handler.add(
            link, 10, 'Example Comics #1 (1939)', 1, None, None
        )

    def assert_refused(self, link: str) -> None:
        for _ in range(2):
            with self.assertRaises(EnqueuingDownloadFailure) as cm:
                self.grab_link(link)
            self.assertEqual(cm.exception.reason, EDFR.MAGNET_NOT_PUBLIC)
        self.assertEqual(self.handler.queue, [])
        self.assertEqual(self.client.requests, [])
        return

    def test_privacy_not_known(self):
        self.assert_refused(self.magnet)
        self.assert_refused('magnet:?xt=urn:btih:' + 'a' * 40)

    def test_link_not_on_indexer(self):
        """Can be tried again directly after changing the URL"""
        link = self.indexer.url + '/1/download?apikey=example'
        with patch.object(TorznabIndexer, 'get_indexer_data') as data:
            data.return_value = {'url': 'http://127.0.0.1:9'}
            with self.assertRaises(EnqueuingDownloadFailure) as cm:
                self.grab_link(link)
            self.assertEqual(cm.exception.reason, EDFR.LINK_NOT_ON_INDEXER)
            self.assertEqual(self.indexer.requests, [])

            self.torrent_reply = (302, {'Location': self.magnet}, b'')
            data.return_value = {'url': self.indexer.url}
            with self.assertRaises(EnqueuingDownloadFailure) as cm:
                self.grab_link(link)
            self.assertEqual(cm.exception.reason, EDFR.MAGNET_NOT_PUBLIC)

    def test_redirect_to_magnet(self):
        self.torrent_reply = (302, {'Location': self.magnet}, b'')
        link = self.indexer.url + '/dl?apikey=example'
        with self.assertLogs('Inkwell', 'WARNING') as logs:
            self.assert_refused(link)
        # Say what the indexer has to report
        self.assertIn('type="public"', '\n'.join(logs.output))
        self.assertEqual(len(self.indexer.requests), 1)

        # Known after searching (again)
        public_links.add(10, link)
        with patch.object(
            DownloadHandler, '_DownloadHandler__run_external_download'
        ), patch.object(
            TorrentDownload, '_fetch_torrent_name', new=self.get_name
        ):
            self.assertEqual(len(self.grab_link(link)), 1)

    @staticmethod
    async def get_name(_) -> str:
        return 'Example Pack'

    def test_public_only_uses_own_trackers(self):
        used: List[Dict[str, Any]] = []
        private = 0

        class FakeMagnet2Torrent:
            def __init__(self, link: str, **kwargs) -> None:
                used.append({'link': link, **kwargs})

            async def retrieve_torrent(self) -> tuple:
                return '', build_torrent('Example Pack', None, bool(private))

        public_links.add(10, self.magnet)
        with patch(
            'backend.implementations.download_clients.Torrent.Magnet2Torrent',
            FakeMagnet2Torrent
        ), patch.object(
            DownloadHandler, '_DownloadHandler__run_external_download'
        ):
            private = 1
            with self.assertRaises(EnqueuingDownloadFailure):
                self.grab_link(self.magnet)
            private = 0
            self.assertEqual(len(self.grab_link(self.magnet)), 1)

        self.assertEqual(used, [{
            'link': self.magnet, 'use_additional_trackers': False
        }] * 2)

    def test_no_trackers(self):
        magnet = f'magnet:?xt=urn:btih:{"a" * 40}&dn=Some+Name'
        public_links.add(10, magnet)
        with patch.object(
            DownloadHandler, '_DownloadHandler__run_external_download'
        ):
            self.grab_link(magnet)
        download = self.handler.queue[0]
        assert isinstance(download, TorrentDownload)
        self.assertEqual(download.torrent_name, 'Some Name')

    def test_getcomics(self):
        def make(service: DownloadService) -> TorrentDownload:
            download = TorrentDownload(
                f'magnet:?xt=urn:btih:{"a" * 40}', 1, 1.0, service,
                'Source', None, None, None
            )
            return download

        with patch.object(
            ExternalClients.get_client(1), 'add_download',
            return_value=('a' * 40, False)
        ) as add_download:
            self.assertRaises(
                ClientNotWorking, make(DownloadService.TORRENT).run
            )
            add_download.assert_not_called()
            make(DownloadService.GETCOMICS_TORRENT).run()
            add_download.assert_called_once()


class grabbing(QueueTestCase):
    def assert_refused(self, reason: EDFR, **kwargs) -> None:
        with self.assertRaises(EnqueuingDownloadFailure) as cm:
            self.grab(**kwargs)
        self.assertEqual(cm.exception.reason, reason)
        self.assertEqual(self.client.add_requests, [])
        self.assertEqual(self.handler.queue, [])
        return

    def test_publisher_pack(self):
        self.client.state_when_added = 'uploading'
        with patch.object(
            self.handler, '_DownloadHandler__run_external_download'
        ):
            self.grab('Complete Example Chronology 1939 [VIP]', issue_id=2,
                      force=True)
        download = self.handler.queue[0]
        self.assertIsNone(download.covered_issues)
        self.assertEqual(download.issue_id, 2)
        self.assertEqual(download.title, 'Example Pack')

    def test_publisher_pack_imports_and_names(self):
        self.settings.update({'rename_downloaded_files': True})
        self.client.state_when_added = 'uploading'
        self.grab('Complete Example Chronology 1939', issue_id=1)
        self.wait_until_done()
        self.assert_done()
        files = listdir(self.volume_folder)
        self.assertEqual(len(files), 1)
        self.assertNotEqual(files, [ISSUE_FILE])
        self.assert_torrent_untouched()
        history = dict(get_db().execute(
            "SELECT * FROM download_history;"
        ).fetchone())
        self.assertTrue(history['success'])
        self.assertEqual(history['issue_id'], 1)
        self.assertEqual(history['file_title'], 'Example Pack')
        self.assertNotIn('apikey', str(history))

    def test_pack_without_wanted_issue(self):
        for title in (
            'Example Chronology 1939', 'Example Comics 1-5 (1939)',
            'Example Comics (1939-1940) complete'
        ):
            self.assert_refused(
                EDFR.PACK_NO_MATCHING_FILES, title=title, issue_id=3
            )

    def test_pack_with_archive(self):
        content = build_torrent('Everything', ['1939.zip'])
        self.torrent_reply = (200, {}, content)
        self.assert_refused(
            EDFR.PACK_NOT_INSPECTABLE, title='Example Chronology 1939'
        )
        self.assertEqual(
            len(self.grab('Example Chronology 1939', force=True)), 1
        )

    def test_range_pack_larger_than_volume(self):
        self.grab('Example Comics 1-50 (1939)')
        self.assertIsNone(self.handler.queue[0].covered_issues)

    def test_refused_release_is_not_requested_again(self):
        self.torrent_reply = (406, {}, b'')
        for _ in range(3):
            self.assert_refused(EDFR.LINK_ACCESS_DENIED)
        self.assertEqual(len(self.indexer.requests), 1)

    def test_vip_through_prowlarr(self):
        """Prowlarr gives a code 500 for every failure."""
        self.torrent_reply = (500, {}, b'')
        self.assert_refused(
            EDFR.LINK_ACCESS_DENIED, title='Example Comics #1 (1939) [VIP]'
        )
        self.assertEqual(len(self.indexer.requests), 1)

    def test_rate_limit_pauses_indexer(self):
        self.torrent_reply = (429, {'Retry-After': '60'}, b'')
        self.assert_refused(EDFR.LINK_RATE_LIMITED)
        self.assert_refused(EDFR.LINK_RATE_LIMITED, force=True)
        self.assertEqual(len(self.indexer.requests), 1)

    def test_link_is_not_logged(self):
        with self.assertLogs('Inkwell', 'DEBUG') as logs:
            self.handler.add(
                self.indexer.url + '/dl?apikey=x&link=somesecret', 10,
                'Example Comics #1 (1939)', 1
            )
        self.assertNotIn('somesecret', '\n'.join(
            line for line in logs.output if 'Settings' not in line
        ))


if __name__ == '__main__':
    unittest.main()
