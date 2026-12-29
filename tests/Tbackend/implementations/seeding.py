# -*- coding: utf-8 -*-

from io import BytesIO
from os import link, makedirs, stat
from os.path import exists, join
from unittest.mock import patch
from zipfile import ZipFile

from backend.base.custom_exceptions import FileUsedByTorrent
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.file_matching import scan_files
from backend.implementations.seeding import (get_protected_files,
                                             register_own_files)
from backend.implementations.volumes import Volume, delete_issue_file
from backend.internals.db import commit, get_db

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
            seeding._client_files[client].update_after = 0.0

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
