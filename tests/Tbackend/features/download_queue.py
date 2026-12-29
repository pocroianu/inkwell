# -*- coding: utf-8 -*-

import unittest
from os import listdir, makedirs
from os.path import exists, join
from typing import Any, Dict, List, Union
from unittest.mock import patch

from backend.base.custom_exceptions import (ClientNotWorking,
                                            EnqueuingDownloadFailure)
from backend.base.definitions import (BrokenClientReason, DownloadState,
                                      EnqueuingDownloadFailureReason as EDFR)
from backend.features.download_queue import DownloadHandler
from backend.implementations.blocklist import (blocklist_contains,
                                              get_blocklist)
from backend.implementations.download_clients.Torrent import TorrentDownload
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.torrent_file import parse_torrent
from backend.internals.db import commit, get_db
from tests.Tbackend.environment import (EnvironmentTestCase, FakeServer, Reply,
                                        build_torrent)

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

    def test_api_key_not_shown(self):
        download, = self.grab()
        self.assertNotIn('apikey', str(download))
        self.assertNotIn('apikey', str(self.handler.get_all()))
        self.assertIn('apikey', self.rows()[0]['download_link'])

        self.handler.remove(download['id'], blocklist=True)
        commit()
        self.wait_until_done()
        entry, = get_blocklist()
        self.assertNotIn('apikey', str(entry))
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
        self.grab()
        self.wait_for(lambda: self.handler.queue[0].progress == 100.0)
        self.client.torrents.clear()
        self.wait_until_done()
        self.assert_done()
        self.assertEqual(listdir(self.storage), [ISSUE_FILE])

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
        self.assertEqual(client.get_storage_paths(), [None])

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
        with patch.object(
            TorrentDownload, '_fetch_torrent_name',
            new=lambda _: 'Example Pack'
        ), patch(
            'backend.implementations.download_clients.Torrent.run',
            side_effect=lambda x: x
        ):
            self.restart()
        self.wait_until_done()
        self.assert_done()
        self.assert_imported()
        self.assert_torrent_untouched()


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
            client.add_download('', '/', None, self.torrent), self.infohash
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
            self.infohash
        )

    def test_not_listed_immediately(self):
        client = ExternalClients.get_client(1)
        self.client.add_response = (200, {}, b'')
        client.add_download('', '/', None, self.torrent)
        self.assertIsNotNone(client.get_download(self.infohash))
        client.added_timestamps[self.infohash] = 0.0
        client.last_update = 0.0
        self.assertIsNone(client.get_download(self.infohash))

    def test_same_release_twice(self):
        self.assertEqual(len(self.grab()), 1)
        self.assertEqual(self.grab(), [])


class emptying_download_folder(QueueTestCase):
    def setUp(self) -> None:
        super().setUp()
        with open(join(self.download_folder, 'ghost.cbz'), 'wb'):
            pass
        return

    def test_torrents_are_kept(self):
        for keep in (True, False):
            self.settings.update({'keep_torrents_seeding': keep})
            self.client.put(self.infohash, 'uploading', '/remote/Example Pack')
            self.handler.empty_download_folder()
            self.assertEqual(listdir(self.download_folder), ['Example Pack'])
            self.assert_torrent_untouched()

    def test_nothing_deleted_when_uncertain(self):
        with patch.object(
            self.client, 'respond', return_value=(500, {}, b'')
        ):
            self.assertRaises(
                ClientNotWorking, self.handler.empty_download_folder
            )
        self.assertEqual(len(listdir(self.download_folder)), 2)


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
