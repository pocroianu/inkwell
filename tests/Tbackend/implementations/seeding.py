# -*- coding: utf-8 -*-

from io import BytesIO
from os import link, listdir, makedirs, rename, stat
from os.path import basename, exists, join, relpath
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch
from zipfile import ZipFile

from backend.base.custom_exceptions import ClientNotWorking, FileUsedByTorrent
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.file_matching import scan_files
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.seeding import (get_protected_files,
                                             register_own_files)
from backend.implementations.volumes import Volume, delete_issue_file
from backend.internals.db import close_db, commit, get_db

from ..environment import EnvironmentTestCase
from ..library_env import comic


class SyncPool:
    "Does the work of the pool in this process"

    def __init__(self, max_processes=None):
        return

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return

    def map(self, func, args):
        return [func(a) for a in args]

    def starmap(self, func, args):
        return [func(*a) for a in args]


class SeedingTestCase(EnvironmentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.seeding = self.add_file('Example Comics 001 (1939) (scan).zip')
        self.normal = self.add_file('Example Comics 002 (1939) (scan).zip')
        scan_files(1)
        commit()

    def add_file(self, name: str) -> str:
        filepath = join(self.volume_folder, name)
        with open(filepath, 'wb') as f:
            f.write(comic())
        return filepath

    def add_client(self, path: str, enabled: bool = True):
        client = self.add_qbittorrent()
        client.put('a' * 40, 'uploading', path)
        get_db().execute(
            "UPDATE external_download_clients SET enabled = ?;", (enabled,)
        )
        commit()
        return client

    def expire(self) -> None:
        "Make that the client is asked again"
        from backend.implementations import seeding
        for client in ExternalClients.get_all_torrent_clients():
            seeding._get_state(client).update_after = 0.0

    def file_id(self, filepath: str) -> int:
        return get_db().execute(
            "SELECT id FROM files WHERE filepath = ?;", (filepath,)
        ).exists()

    def snapshot(self, filepath: str):
        s = stat(filepath)
        with open(filepath, 'rb') as f:
            return s.st_ino, s.st_mode, s.st_mtime_ns, s.st_ctime_ns, f.read()


class ProtectedFilesTests(SeedingTestCase):
    def protected(self):
        return set(get_protected_files((self.seeding, self.normal)))

    def test_no_client(self):
        self.assertEqual(self.protected(), set())

    def test_file_and_folder_of_torrent(self):
        client = self.add_client(self.seeding)
        self.assertEqual(self.protected(), {self.seeding})
        self.assertEqual(
            set(get_protected_files((self.volume_folder,))),
            {self.volume_folder}
        )

        client.put('a' * 40, 'uploading', self.volume_folder)
        self.expire()
        self.assertEqual(self.protected(), {self.seeding, self.normal})

        self.settings.update({'keep_torrents_seeding': False})
        self.assertEqual(self.protected(), set())

    def test_remote_mapping(self):
        self.add_client('/data/x/Example Comics 001 (1939) (scan).zip')
        self.assertEqual(self.protected(), set())
        get_db().execute("""
            INSERT INTO remote_mappings(
                external_download_client_id, remote_path, local_path
            ) VALUES (1, '/data/x/', ?);
            """,
            (self.volume_folder + '/',)
        )
        self.expire()
        self.assertEqual(self.protected(), {self.seeding})

    def test_missing_remote_mapping(self):
        self.add_client(
            '/data/Example Comics/Example Comics 001 (1939) (scan).zip'
        )
        self.assertEqual(self.protected(), {self.seeding})

    def test_unreachable_client(self):
        client = self.add_client(self.seeding)
        client.close()
        self.assertEqual(self.protected(), {self.seeding, self.normal})
        # We made it, so it can't be of a torrent
        register_own_files((self.normal,))
        self.assertEqual(self.protected(), {self.seeding})

    def test_reused_inode_of_own_file(self):
        client = self.add_client(self.seeding)
        client.close()
        register_own_files((self.normal,))
        self.assertEqual(self.protected(), {self.seeding})
        # Same inode, but the content of something else
        with open(self.normal, 'r+b') as f:
            f.write(b'something else that is longer')
        self.assertEqual(self.protected(), {self.seeding, self.normal})

    def test_unreachable_client_that_was_known(self):
        client = self.add_client(self.seeding)
        linked = self.add_file('Example Comics 003 (1939).zip')
        link(linked, join(self.folder, 'link.zip'))
        self.assertEqual(self.protected(), {self.seeding})
        client.close()
        self.expire()
        self.assertEqual(
            set(get_protected_files((self.seeding, self.normal, linked))),
            {self.seeding, linked}
        )

    def test_unreachable_disabled_client(self):
        "Doesn't make it impossible to use the library"
        client = self.add_client(self.seeding, enabled=False)
        client.close()
        link(self.seeding, join(self.folder, 'link.zip'))
        self.assertEqual(self.protected(), {self.seeding})


class SharedFolderTests(SeedingTestCase):
    """
    Torrents without their own folder. The client only tells the folder that
    they share with others, unless it's asked for the files.
    """

    def setUp(self) -> None:
        super().setUp()
        self.client = self.add_qbittorrent()
        self.linked = self.add_file('Example Comics 003 (1939).zip')
        link(self.linked, join(self.folder, 'link.zip'))
        self.all = (self.seeding, self.normal, self.linked)

    def protected(self):
        return set(get_protected_files(self.all))

    def put(self, folder: str, *files: str, infohash: str = 'a' * 40) -> None:
        self.client.put_folderless(infohash, folder, list(files))
        return

    def test_seeding_from_volume_folder(self):
        from backend.implementations.naming import mass_rename
        self.put(self.volume_folder, basename(self.seeding), 'missing.zip')
        self.assertEqual(self.protected(), {self.seeding})
        self.assertEqual(
            set(get_protected_files((self.volume_folder,))),
            {self.volume_folder}
        )

        with self.assertRaises(FileUsedByTorrent):
            delete_issue_file(self.file_id(self.seeding))
        get_db().execute("UPDATE volumes SET title = 'Other Name';")
        mass_rename(1)
        self.assertTrue(exists(self.seeding))
        self.assertFalse(exists(self.normal))

    def test_seeding_from_root_folder(self):
        name = relpath(self.seeding, join(self.folder, 'library'))
        self.put(join(self.folder, 'library') + '/', name)
        self.assertEqual(self.protected(), {self.seeding})

    def test_remote_mapping(self):
        RemoteMappings.add(1, '/data', self.folder)
        self.put('/data/library', 'Example Comics/' + basename(self.seeding))
        self.assertEqual(self.protected(), {self.seeding})

    def test_missing_remote_mapping(self):
        self.put('/data/Example Comics', basename(self.seeding))
        self.assertEqual(self.protected(), {self.seeding})

    def test_unrelated_torrents(self):
        "They never get in the way, and the files are asked once at most"
        movies = join(self.folder, 'movies')
        makedirs(movies)
        for i in range(300):
            infohash = f'{i:040}'
            if i % 3 == 0:
                # Not visible to us, and the client refuses to tell the files
                self.client.put_folderless(infohash, '/data/movies', None)
            elif i % 3 == 1:
                self.put('/data/series', f'{i}.mkv', infohash=infohash)
            else:
                self.put(movies, f'{i}.mkv', infohash=infohash)
        self.assertEqual(self.protected(), set())
        first = self.client.files_requests
        self.assertEqual(len(first), 200)

        self.put(movies, 'new.mkv')
        self.expire()
        self.assertEqual(self.protected(), set())
        again = self.client.files_requests[len(first):]
        self.assertEqual(len(again), 100)
        self.assertTrue(all(int(infohash) % 3 == 0 for infohash in again))

    def test_files_not_known(self):
        "Only the folder of that torrent is affected"
        self.client.put_folderless('a' * 40, self.volume_folder, None)
        self.assertEqual(self.protected(), set(self.all))
        register_own_files((self.normal,))
        self.assertEqual(self.protected(), {self.seeding, self.linked})

        self.client.put_folderless('a' * 40, self.download_folder, None)
        self.expire()
        self.assertEqual(self.protected(), set())

        # Gone between the two requests
        self.client.torrents.clear()
        client = ExternalClients.get_all_torrent_clients()[0]
        self.assertEqual(list(client.list_files(['a' * 40])), [])

    def test_renamed_in_client(self):
        self.put(self.volume_folder, basename(self.seeding))
        for _ in range(3):
            self.expire()
            self.assertEqual(self.protected(), {self.seeding})
        self.assertEqual(len(self.client.files_requests), 1)

        renamed = join(self.volume_folder, 'Renamed 001.zip')
        rename(self.seeding, renamed)
        self.put(self.volume_folder, basename(renamed))
        self.expire()
        self.assertEqual(
            set(get_protected_files((renamed, *self.all))), {renamed}
        )

    def test_too_many_torrents(self):
        "The ones that could be in the library go first, the rest comes later"
        for i in range(3):
            self.put('/data/movies', f'{i}.mkv', infohash=f'{i:040}')
        self.put(self.volume_folder, basename(self.seeding))
        with patch(
            'backend.implementations.seeding.MAX_FILES_TIME', -1.0
        ):
            for count in range(1, 6):
                self.assertEqual(self.protected(), {self.seeding})
                self.assertEqual(
                    len(self.client.files_requests), min(count, 4)
                )
                self.expire()

    def test_emptying_download_folder(self):
        from backend.features.download_queue import DownloadHandler
        ghost = join(self.download_folder, '.inkwell-download-' + 'a' * 32)
        used = join(self.download_folder, '.inkwell-download-' + 'b' * 32)
        for folder in (ghost, used):
            makedirs(folder)
        self.client.put_folderless('b' * 40, '/data/movies', None)
        self.put(self.download_folder, 'x.cbz', basename(used) + '/y.cbz')
        self.assertEqual(
            DownloadHandler().empty_download_folder(), [basename(used)]
        )
        self.assertEqual(listdir(self.download_folder), [basename(used)])

        makedirs(ghost)
        self.client.put_folderless('b' * 40, self.download_folder, None)
        with self.assertRaises(ClientNotWorking):
            DownloadHandler().empty_download_folder()
        self.assertTrue(exists(ghost))


class NotRespondingTests(SeedingTestCase):
    "The user is waiting for the answer"

    def setUp(self) -> None:
        super().setUp()
        self.client = self.add_client(self.seeding)
        self.responds = Event()
        self.asked = Event()
        self.addCleanup(self.responds.set)
        self.real_respond = self.client.respond

    def protected(self):
        return set(get_protected_files((self.seeding, self.normal)))

    def hang(self) -> None:
        def respond(*args):
            self.asked.set()
            self.responds.wait(10)
            return self.real_respond(*args)
        self.client.respond = respond # type: ignore
        return

    def test_one_quick_attempt(self):
        self.hang()
        with patch('backend.implementations.seeding.REQUEST_TIMEOUT', 0.2):
            start = monotonic()
            self.assertEqual(self.protected(), {self.seeding, self.normal})
            # Not tried again for every file
            self.protected()
        self.assertLess(monotonic() - start, 2.0)
        self.assertEqual(len(self.client.requests), 1)

    def test_error_is_not_retried(self):
        self.client.respond = lambda *_: (503, {}, b'') # type: ignore
        self.protected()
        self.assertEqual(len(self.client.requests), 1)

    def test_other_requests_are_still_retried(self):
        self.client.respond = lambda *_: (503, {}, b'') # type: ignore
        self.protected()
        with self.assertRaises(ClientNotWorking):
            ExternalClients.get_all_torrent_clients()[0].get_all_torrents()
        self.assertGreater(len(self.client.requests), 3)

    def test_last_answer_while_asking(self):
        "Others don't have to wait for the thread that is asking"
        self.assertEqual(self.protected(), {self.seeding})
        self.hang()
        self.expire()
        results = []

        def check() -> None:
            with self.app.app_context():
                results.append(self.protected())
                close_db()

        thread = Thread(target=check)
        thread.start()
        self.assertTrue(self.asked.wait(5))
        start = monotonic()
        self.assertEqual(self.protected(), {self.seeding})
        self.assertLess(monotonic() - start, 1.0)
        self.assertEqual(results, [])

        self.responds.set()
        thread.join(10)
        self.assertEqual(results, [{self.seeding}])


class ActionTests(SeedingTestCase):
    "Everything that changes files should leave the ones of torrents alone"

    def setUp(self) -> None:
        super().setUp()
        self.add_client(self.seeding)
        self.before = self.snapshot(self.seeding)

    def tearDown(self) -> None:
        self.assertEqual(self.snapshot(self.seeding), self.before)
        self.assertIsNotNone(self.file_id(self.seeding))
        super().tearDown()

    def test_rename(self):
        from backend.implementations.naming import mass_rename
        get_db().execute("UPDATE volumes SET title = 'Other Name';")
        mass_rename(1)
        self.assertFalse(exists(self.normal))
        self.assertEqual(Volume(1).vd.folder, self.volume_folder)

    def test_rename_of_other_file(self):
        from backend.implementations.naming import mass_rename
        mass_rename(1, filepath_filter=[self.normal])
        self.assertFalse(exists(self.normal))
        self.assertEqual(Volume(1).vd.folder, self.volume_folder)

    def test_convert(self):
        from backend.implementations.conversion import (mass_convert,
                                                        preview_mass_convert)
        self.settings.update({'format_preference': ['cbz']})
        self.assertEqual(list(preview_mass_convert(1)), [self.normal])
        with patch('backend.implementations.conversion.PortablePool', SyncPool):
            mass_convert(1)
        self.assertFalse(exists(self.normal))

    def test_delete(self):
        with self.assertRaises(FileUsedByTorrent):
            delete_issue_file(self.file_id(self.seeding))
        delete_issue_file(self.file_id(self.normal))
        self.assertFalse(exists(self.normal))

    def test_delete_volume(self):
        with patch(
            'backend.features.tasks.TaskHandler.task_for_volume_running',
            return_value=False
        ), patch(
            'backend.features.download_queue.DownloadHandler'
        ) as handler:
            handler().download_for_volume_queued.return_value = False
            with self.assertRaises(FileUsedByTorrent):
                Volume(1).delete(delete_folder=True)
        self.assertTrue(exists(self.normal))

    def test_move(self):
        from backend.implementations.root_folders import RootFolders
        root = join(self.folder, 'other')
        makedirs(root)
        with self.assertRaises(FileUsedByTorrent):
            Volume(1).change_volume_folder('Other')
        with self.assertRaises(FileUsedByTorrent):
            RootFolders().rename(1, root)
        self.assertEqual(len(RootFolders().get_all()), 1)
        with self.assertRaises(FileUsedByTorrent):
            Volume(1).change_root_folder(RootFolders().add(root).id)
        self.assertTrue(exists(self.normal))

    def test_import_library(self):
        from backend.base.custom_exceptions import VolumeAlreadyAdded
        from backend.features.library_import import import_library
        matches = [{'id': 1, 'filepath': self.seeding}]
        with self.assertRaises(FileUsedByTorrent):
            import_library(matches, rename_files=True)

        # Would be moved to the folder of the existing volume
        get_db().execute(
            "UPDATE volumes SET folder = ?;",
            (join(self.folder, 'library', 'Elsewhere'),)
        )
        with patch(
            'backend.features.library_import.Library.add',
            side_effect=VolumeAlreadyAdded(1, 1)
        ):
            import_library(matches, rename_files=False)

    def test_metadata_and_properties(self):
        from backend.base.definitions import FileDate
        from backend.implementations.metadata_export import (
            export_issues_metadata)
        self.settings.update({
            'chmod_folder': '750',
            'change_file_date': FileDate.ISSUE_RELEASE_DATE
        })
        with patch(
            'backend.implementations.metadata_export.PortablePool', SyncPool
        ):
            export_issues_metadata(1, force=True)
        with open(self.normal, 'rb') as f, ZipFile(BytesIO(f.read())) as zip:
            self.assertIn('ComicInfo.xml', zip.namelist())
        self.assertEqual(stat(self.normal).st_mode & 0o777, 0o640)
