import unittest
from base64 import b64decode
from json import dumps, load, loads
from os import remove, rename, stat
from os.path import exists, join
from sqlite3 import OperationalError
from stat import S_IMODE
from unittest import skipUnless
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from requests import ConnectionError

from backend.base.archives import ArchiveError, is_archive_tool_installed
from backend.base.custom_exceptions import (FolderNotFound, InvalidKeyValue,
                                            MetadataSourceDataEntryNotFound,
                                            MetadataSourceNotWorking,
                                            RootFolderInvalid)
from backend.base.definitions import (BrokenMetadataSourceReason, Constants,
                                      ReaderLinkMode, SpecialVersion)
from backend.features.tasks import TaskHandler
from backend.implementations import reader_export
from backend.implementations.file_matching import scan_files
from backend.implementations.reader_export import (FetchBudget, export_volume,
                                                   export_volumes)
from backend.implementations.root_folders import RootFolders
from backend.implementations.volumes import Volume, delete_issue_file
from backend.internals.db import commit, get_db
from backend.internals.settings import Settings
from tests.Tbackend.base.archives import RAR4, RAR5, RAR_FILES
from tests.Tbackend.library_env import LibraryTestCase, comic


class ReaderTestCase(LibraryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.reader = self.make_folder('library', 'reader')
        self.settings(reader_folder=self.reader + '/')

        self.credits = {}
        "Issue CV ID to response"
        self.fetch = AsyncMock(side_effect=lambda ids: {
            i: self.credits.get(i, {
                'writer': ['Writer', 'Writer', 'Second Writer'],
                'store_date': '2003-01-22',
                'cover_date': '2003-01-31'
            })
            for i in ids
        })
        comicvine = MagicMock()
        comicvine.return_value.fetch_extended_metadata_issues = self.fetch
        for target, value in (
            ('ComicVine', comicvine),
            ('sleep', MagicMock()),
            ('_queue_webhook', MagicMock())
        ):
            patcher = patch.object(reader_export, target, value)
            setattr(self, target.strip('_').lower(), patcher.start())
            self.addCleanup(patcher.stop)

        FetchBudget.fetch_times = []
        FetchBudget.blocked_until = 0.0

    def add_files(self, volume_id, *names, content=None):
        folder = Volume(volume_id).vd.folder
        for name in names:
            self.write(join(folder, name), content)
        scan_files(volume_id)

    def invincible(self, amount=3, **kwargs):
        volume_id = self.add_volume(
            'Invincible', 2003, range(1, amount + 1), **kwargs
        )
        self.add_files(volume_id, *(
            f'Invincible {n:03} (2003).cbz' for n in range(1, amount + 1)
        ))
        return volume_id

    def comics(self):
        return [f for f in self.tree(self.reader) if not f.endswith('.json')]

    def sidecar(self, name):
        with open(join(self.reader, name + '.metadata.json')) as f:
            return load(f)

    def comicinfo(self, index=0):
        with ZipFile(join(self.reader, self.comics()[index])) as zip:
            names = [n for n in zip.namelist() if 'comicinfo' in n.lower()]
            self.assertEqual(names, ['ComicInfo.xml'])
            root = ElementTree.fromstring(zip.read('ComicInfo.xml'))
        return {e.tag: e.text for e in root}

    def file_id(self, issue_number='1'):
        return get_db().execute("""
            SELECT file_id FROM issues_files if
            INNER JOIN issues i ON i.id = if.issue_id
            WHERE issue_number = ?;
            """,
            (issue_number,)
        ).fetchone()[0]


class publishing(ReaderTestCase):
    def test_names_and_modes(self):
        volume_id = self.invincible(monitored=[1, 2])
        self.assertEqual(export_volume(volume_id), (2, 0))
        self.assertEqual(self.tree(self.reader), [
            'Invincible (2003)/Invincible #001 (2003).cbz',
            'Invincible (2003)/Invincible #001 (2003).metadata.json',
            'Invincible (2003)/Invincible #002 (2003).cbz',
            'Invincible (2003)/Invincible #002 (2003).metadata.json'
        ])
        for file in self.tree(self.reader):
            self.assertEqual(
                S_IMODE(stat(join(self.reader, file)).st_mode), 0o644
            )
        # Nothing to do the second time
        self.assertEqual(export_volume(volume_id), (0, 0))
        self.assertEqual(self.fetch.await_count, 1)

    def test_failing_database_leaves_nothing_unknown(self):
        volume_id = self.invincible(1)

        def fail(after):
            original, calls = reader_export.commit, []

            def commit():
                calls.append(1)
                if len(calls) > after:
                    raise OperationalError('database is locked')
                original()
            return patch.object(reader_export, 'commit', commit)

        def attempt():
            for after in range(3):
                with fail(after):
                    try:
                        export_volume(volume_id, fetch_metadata=False)
                    except OperationalError:
                        pass

            export_volume(volume_id, fetch_metadata=False)
            # Everything is known, as it can be updated and removed
            known = [row[0] for row in get_db().execute(
                "SELECT filepath FROM reader_files;"
            )]
            self.assertEqual(
                known, [join(self.reader, f) for f in self.comics()]
            )
            self.assertEqual(len(known), 1)
            self.assertEqual(len(self.tree(self.reader)), 2)

        attempt()
        # Different content
        self.write(
            join(Volume(volume_id).vd.folder, 'Invincible 001 (2003).cbz'),
            comic(20)
        )
        attempt()
        with ZipFile(join(self.reader, self.comics()[0])) as zip:
            self.assertEqual(len(zip.namelist()), 21)
        # Different name
        get_db().execute("UPDATE volumes SET title = 'Other';")
        commit()
        attempt()
        self.assertTrue(self.comics()[0].startswith('Other'))
        self.assertEqual(
            export_volume(volume_id, fetch_metadata=False), (0, 0)
        )

    def test_disabled(self):
        volume_id = self.invincible()
        self.settings(reader_folder='')
        self.assertEqual(export_volumes(), (0, 0))
        self.assertEqual(self.tree(self.reader), [])
        delete_issue_file(self.file_id())
        self.assertEqual(self.downloaded(volume_id), ['2', '3'])

    def test_foreign_file_is_untouched(self):
        volume_id = self.invincible(2)
        folder = 'Invincible (2003)'
        foreign = self.write(
            join(self.reader, folder, 'Invincible #001 (2003).cbz'), b'mine'
        )
        other = self.write(join(self.reader, folder, 'other.txt'), b'mine')
        sidecar = self.write(
            join(self.reader, folder, 'Invincible #002 (2003).metadata.json'),
            b'mine'
        )
        self.assertEqual(export_volume(volume_id), (1, 0))
        export_volumes(reconcile=True)
        Volume(volume_id)
        reader_export.handle_deleted_volume(volume_id, volume_id * 1000)
        for file in (foreign, other, sidecar):
            with open(file, 'rb') as f:
                self.assertEqual(f.read(), b'mine')
        self.assertEqual(len(self.tree(self.reader)), 3)

    def test_changed_published_file_is_untouched(self):
        volume_id = self.invincible(1)
        export_volume(volume_id)
        published = join(self.reader, self.comics()[0])
        self.write(published, b'annotated by reader')
        self.add_files(
            volume_id, 'Invincible 001 (2003).cbz', content=comic(30)
        )
        export_volume(volume_id)
        delete_issue_file(self.file_id())
        with open(published, 'rb') as f:
            self.assertEqual(f.read(), b'annotated by reader')

    def test_volumes_with_same_name(self):
        ids = [
            self.add_volume('Batman', 2016, [1], folder=f'Batman {i} (2016)')
            for i in range(3)
        ] + [self.add_volume('BATMAN', 2011, [1], folder='Batman (2011)')]
        for i in ids:
            self.add_files(i, 'Batman 001.cbz')
        export_volumes()
        self.assertEqual(self.comics(), [
            'BATMAN (2011)/BATMAN #001 (2011).cbz',
            'Batman (2016) [cv-2000]/Batman #001 (2016).cbz',
            'Batman (2016) [cv-3000]/Batman #001 (2016).cbz',
            'Batman (2016)/Batman #001 (2016).cbz'
        ])
        self.assertEqual(
            {
                self.sidecar(f[:-4])['metadata']['series']['name'].casefold()
                for f in self.comics()
            },
            {
                'batman', 'batman (2016)', 'batman (2016) [cv-3000]',
                'batman (2011)'
            }
        )

    def test_same_number_in_volume(self):
        volume_id = self.add_volume('Invincible', 2003, ['1', '1'])
        self.add_files(volume_id, 'Invincible 001 (2003).cbz')
        # One file for both issues
        export_volume(volume_id)
        self.assertEqual(len(self.comics()), 1)

    def test_trades(self):
        run_id = self.invincible(1)
        for sv in (SpecialVersion.TPB, SpecialVersion.ONE_SHOT):
            volume_id = self.add_volume(
                'Invincible', 2003, [1], special_version=sv, folder=sv.value
            )
            self.add_files(volume_id, 'Invincible (2003).cbz')
        vai_id = self.add_volume(
            'Invincible', 2003, [1, 2], folder='vai',
            special_version=SpecialVersion.VOLUME_AS_ISSUE
        )
        self.add_files(vai_id, 'Invincible Volume 2.cbz')
        export_volumes()
        self.assertEqual(self.comics(), [
            'Invincible (2003) (One-Shots)/Invincible (One-Shot) (2003).cbz',
            'Invincible (2003) (Trade Paperbacks) [cv-4000]/Invincible Vol. 002 (2003).cbz',
            'Invincible (2003) (Trade Paperbacks)/Invincible (Trade Paperback) (2003).cbz',
            'Invincible (2003)/Invincible #001 (2003).cbz'
        ])
        names = [
            self.sidecar(f[:-4])['metadata']['series']['name']
            for f in self.comics()
        ]
        self.assertEqual(len(set(names)), 4)
        self.assertIn('Invincible (Trade Paperbacks)', names)
        self.assertEqual(run_id, 1)

    def test_path_traversal_in_title(self):
        for index, title in enumerate((
            '../../../escaped', '..', '/etc/passwd', '..\\..\\escaped',
            '.hidden', 'a/../../../b', 'x' * 400, 'é' * 300
        )):
            volume_id = self.add_volume(title, 2000, [1], folder=f'v{index}')
            self.add_files(volume_id, 'Issue 001 (2000).cbz')
        before = [
            f for f in self.tree(self.dir) if not f.startswith('library/reader')
        ]
        export_volumes()
        self.assertEqual(before, [
            f for f in self.tree(self.dir) if not f.startswith('library/reader')
        ])
        self.assertEqual(len(self.comics()), 8)
        for file in self.comics():
            self.assertEqual(file.count('/'), 1)
            self.assertFalse(file.startswith('.'))

    def test_series_folder_that_is_symlink(self):
        from os import symlink
        volume_id = self.invincible(1)
        outside = self.make_folder('outside')
        symlink(outside, join(self.reader, 'Invincible (2003)'))
        export_volume(volume_id)
        self.assertEqual(self.tree(outside), [])

    def test_special_numbers(self):
        volume_id = self.add_volume(
            'Invincible', 2003, ['0', '½', '1.5', '-1', '1-2'], ['0', '½', '1.5', '-1']
        )
        self.add_files(
            volume_id, 'Invincible #0.cbz', 'Invincible #½.cbz',
            'Invincible #1.5.cbz', 'Invincible #-1.cbz'
        )
        export_volume(volume_id)
        numbers = {
            f.split('#')[1].split(' ')[0]:
            self.sidecar(f[:-4])['metadata']['series']['number']
            for f in self.comics()
        }
        self.assertEqual(
            numbers, {'000': 0, '000.5': 0.5, '001.5': 1.5, '-001': -1}
        )

    def test_preferred_format(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        self.settings(format_preference='cbz')
        self.add_files(volume_id, 'Invincible 001.cbz')
        self.add_files(volume_id, 'Invincible 001.pdf', content=b'0' * 10_000)
        self.add_files(volume_id, 'Invincible 001 cover.jpg', content=b'0')
        export_volume(volume_id)
        self.assertEqual(
            self.comics(), ['Invincible (2003)/Invincible #001 (2003).cbz']
        )

    def test_real_format(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        # Is actually a zip file
        self.add_files(volume_id, 'Invincible 001.cbr')
        export_volume(volume_id)
        self.assertEqual(
            self.comics(), ['Invincible (2003)/Invincible #001 (2003).cbz']
        )

    def test_hardlink(self):
        volume_id = self.invincible(1)
        self.settings(reader_link_mode=ReaderLinkMode.HARDLINK)
        export_volume(volume_id)
        source = join(
            self.root, 'Volume Invincible', 'Invincible 001 (2003).cbz'
        )
        published = join(self.reader, self.comics()[0])
        self.assertTrue(stat(source).st_ino == stat(published).st_ino)

        # In-place change of library file is not a change by someone else
        with open(source, 'ab') as f:
            f.write(b'x')
        export_volume(volume_id)
        delete_issue_file(self.file_id())
        self.assertEqual(self.tree(self.reader), [])

    def test_hardlink_falls_back_to_copy(self):
        volume_id = self.invincible(1)
        self.settings(reader_link_mode=ReaderLinkMode.HARDLINK)
        with patch.object(
            reader_export, 'link_to_temp', side_effect=OSError(18, 'x-device')
        ):
            export_volume(volume_id)
        self.assertEqual(len(self.comics()), 1)
        self.assertEqual(
            stat(join(self.reader, self.comics()[0])).st_nlink, 1
        )

    def test_changes_are_followed(self):
        volume_id = self.invincible(1)
        export_volume(volume_id)
        self.add_files(
            volume_id, 'Invincible 001 (2003).cbz', content=comic(30)
        )
        get_db().execute("UPDATE volumes SET title = 'Vincible';")
        get_db().execute("UPDATE issues SET description = '<p>New</p>';")
        commit()
        self.assertEqual(export_volume(volume_id), (1, 0))
        self.assertEqual(self.tree(self.reader), [
            'Vincible (2003)/Vincible #001 (2003).cbz',
            'Vincible (2003)/Vincible #001 (2003).metadata.json'
        ])
        with ZipFile(join(self.reader, self.comics()[0])) as zip:
            self.assertEqual(len(zip.namelist()), 31)
        self.assertEqual(
            self.sidecar(self.comics()[0][:-4])['metadata']['description'], 'New'
        )
        self.assertEqual(self.comicinfo()['Summary'], 'New')

    def test_not_inside_volume_folder(self):
        volume_id = self.invincible(1)
        get_db().execute("UPDATE volumes SET folder = ?;", (self.root,))
        commit()
        self.assertEqual(export_volume(volume_id), (0, 0))
        self.assertEqual(self.tree(self.reader), [])

    def test_scan_ignores_reader_folder(self):
        volume_id = self.invincible(1)
        export_volume(volume_id)
        get_db().execute("UPDATE volumes SET folder = ?;", (self.root,))
        commit()
        scan_files(volume_id)
        self.assertFalse(any(
            '/reader/' in f['filepath']
            for f in Volume(volume_id).get_all_files()
        ))

    def test_tasks(self):
        volume_id = self.invincible(1)
        TaskHandler.get_task_class('export_reader')(volume_id).run()
        self.assertEqual(len(self.comics()), 1)
        remove(join(self.reader, self.comics()[0]))
        TaskHandler.get_task_class('export_reader_all')().run()
        self.assertEqual(len(self.comics()), 1)


class removing(ReaderTestCase):
    def test_deleting_file(self):
        volume_id = self.invincible(2)
        export_volume(volume_id)
        delete_issue_file(self.file_id())
        self.assertEqual(self.tree(self.reader), [
            'Invincible (2003)/Invincible #002 (2003).cbz',
            'Invincible (2003)/Invincible #002 (2003).metadata.json'
        ])
        delete_issue_file(self.file_id('2'))
        self.assertFalse(exists(join(self.reader, 'Invincible (2003)')))
        self.assertTrue(exists(self.reader))

    def test_deleting_one_of_two_files(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        self.add_files(volume_id, 'Invincible 001.cbz', content=comic(20))
        self.add_files(volume_id, 'Invincible 001 (2003).cbz')
        export_volume(volume_id)
        delete_issue_file(next(
            f['id'] for f in Volume(volume_id).get_all_files()
            if f['filepath'].endswith('Invincible 001.cbz')
        ))
        with ZipFile(join(self.reader, self.comics()[0])) as zip:
            self.assertEqual(len(zip.namelist()), 11)

    def test_deleting_volume(self):
        volume_id = self.invincible(2)
        export_volume(volume_id)
        with patch(
            'backend.features.download_queue.DownloadHandler'
            '.download_for_volume_queued',
            return_value=False
        ):
            Volume(volume_id).delete()
        self.assertEqual(self.tree(self.reader), [])
        self.assertEqual(len(self.tree(join(self.root, 'Volume Invincible'))), 2)

    def test_unavailable_library_removes_nothing(self):
        volume_id = self.invincible(2)
        export_volume(volume_id)
        published = self.tree(self.reader)

        folder = join(self.root, 'Volume Invincible')
        rename(folder, join(self.dir, 'unmounted'))
        for _ in range(2):
            export_volumes(reconcile=True)
            self.assertEqual(self.tree(self.reader), published)
            # A scan of the empty folder makes us forget all files
            scan_files(volume_id)

    def test_only_reconcile_removes_unmonitored(self):
        volume_id = self.invincible(2)
        export_volume(volume_id)
        get_db().execute("UPDATE issues SET monitored = 0 WHERE issue_number = 1;")
        commit()
        export_volume(volume_id)
        self.assertEqual(len(self.comics()), 2)
        self.assertEqual(export_volume(volume_id, reconcile=True), (0, 1))
        self.assertEqual(len(self.comics()), 1)

    def test_unavailable_reader_folder(self):
        volume_id = self.invincible(1)
        export_volume(volume_id)
        rename(self.reader, self.reader + '2')
        self.assertEqual(export_volumes(reconcile=True), (0, 0))
        delete_issue_file(self.file_id())
        self.assertFalse(exists(self.reader))
        self.assertEqual(self.downloaded(volume_id), [])


class sidecars(ReaderTestCase):
    def test_shape(self):
        volume_id = self.add_volume(
            'Invincible', 2003, range(1, 145), issue_title='Family Matters',
            description='<p>First <b>issue</b>&nbsp;of <a href="/x">it</a>.</p>'
        )
        self.add_files(volume_id, 'Invincible 001 (2003).cbz')
        export_volume(volume_id)
        self.assertEqual(
            self.sidecar('Invincible (2003)/Invincible #001 (2003)'),
            {
                'version': '1.0',
                'metadata': {
                    'title': 'Invincible #1',
                    'subtitle': 'Family Matters',
                    'authors': ['Writer', 'Second Writer'],
                    'publisher': 'Publisher',
                    'publishedDate': '2003-01-22',
                    'description': 'First issue of it .',
                    'series': {'name': 'Invincible', 'number': 1, 'total': 144},
                    'identifiers': {'comicvineId': '4000-1001'}
                }
            }
        )

    def test_empty_keys_are_left_out(self):
        self.credits[1001] = {
            'writer': [], 'store_date': None, 'cover_date': None
        }
        volume_id = self.add_volume('Invincible', None, [1])
        get_db().execute("UPDATE volumes SET publisher = NULL;")
        self.add_files(volume_id, 'Invincible 001.cbz')
        export_volume(volume_id)
        self.assertEqual(
            set(self.sidecar('Invincible/Invincible #001')['metadata']),
            {'title', 'series', 'identifiers'}
        )

    def test_dates(self):
        volume_id = self.invincible(2, date='2003-02-01')
        self.credits[1001] = {
            'writer': ['W'], 'store_date': None, 'cover_date': '2003-03-01'
        }
        export_volume(volume_id)
        self.assertEqual(
            [
                self.sidecar(f[:-4])['metadata']['publishedDate']
                for f in self.comics()
            ],
            ['2003-03-01', '2003-01-22']
        )

    def test_failure_is_completed_later(self):
        volume_id = self.invincible(1)
        working = self.fetch.side_effect
        self.fetch.side_effect = MetadataSourceNotWorking(
            BrokenMetadataSourceReason.CONNECTION_ERROR
        )
        export_volume(volume_id)
        name = 'Invincible (2003)/Invincible #001 (2003)'
        self.assertNotIn('authors', self.sidecar(name)['metadata'])

        # Doesn't try again immediately
        self.fetch.side_effect = working
        self.assertEqual(export_volume(volume_id), (0, 0))
        FetchBudget.blocked_until = 0.0
        self.assertEqual(export_volume(volume_id), (1, 0))
        self.assertIn('authors', self.sidecar(name)['metadata'])

    def test_unknown_issue_does_not_block_others(self):
        volume_id = self.invincible(3)
        working = self.fetch.side_effect

        def fetch(ids):
            if 1002 in ids:
                raise MetadataSourceDataEntryNotFound
            return working(ids)
        self.fetch.side_effect = fetch
        export_volume(volume_id)
        self.assertEqual(
            [
                'authors' in self.sidecar(f[:-4])['metadata']
                for f in self.comics()
            ],
            [True, False, True]
        )

    def test_fetches_are_limited(self):
        volume_id = self.invincible(3)
        with patch.object(reader_export, 'METADATA_FETCH_LIMIT', 2):
            export_volume(volume_id)
            export_volume(volume_id)
        self.assertEqual(
            [len(c.args[0]) for c in self.fetch.await_args_list], [2]
        )

    def test_edited_sidecar_is_preserved(self):
        volume_id = self.invincible(1)
        export_volume(volume_id)
        name = 'Invincible (2003)/Invincible #001 (2003).metadata.json'
        edited = self.write(join(self.reader, name), dumps({'a': 'b'}).encode())
        get_db().execute("UPDATE issues SET title = 'New';")
        commit()
        export_volume(volume_id)
        with open(edited) as f:
            self.assertEqual(load(f), {'a': 'b'})

        # Moves along with the file
        get_db().execute("UPDATE volumes SET title = 'Vincible';")
        commit()
        export_volume(volume_id)
        name = name.replace('Invincible', 'Vincible')
        with open(join(self.reader, name)) as f:
            self.assertEqual(loads(f.read()), {'a': 'b'})

        # Also kept when file is deleted
        delete_issue_file(self.file_id())
        self.assertEqual(self.tree(self.reader), [name])

    def test_disabled(self):
        volume_id = self.invincible(1)
        self.settings(export_reader_sidecar=False)
        export_volume(volume_id)
        self.assertEqual(len(self.tree(self.reader)), 1)
        self.fetch.assert_not_awaited()


class embedded_metadata(ReaderTestCase):
    def library_file(self, name):
        with open(join(self.root, 'Volume Invincible', name), 'rb') as f:
            return f.read()

    def test_same_as_sidecar(self):
        volume_id = self.invincible(2)
        get_db().execute(
            "UPDATE issues SET description = '<p>A \x01& <b>B</b></p>';"
        )
        commit()
        export_volume(volume_id)
        sidecar = self.sidecar('Invincible (2003)/Invincible #001 (2003)')
        metadata = sidecar['metadata']
        cv_id = metadata['identifiers']['comicvineId']
        self.assertEqual(self.comicinfo(), {
            'Title': metadata['title'],
            'Series': metadata['series']['name'],
            'Number': '1',
            'Count': '2',
            'Summary': 'A & B',
            'Notes': f'Exported by Inkwell. [CVID {cv_id}]',
            'Year': '2003', 'Month': '1', 'Day': '22',
            'Writer': 'Writer, Second Writer',
            'Publisher': metadata['publisher'],
            'Web': f'https://comicvine.gamespot.com/issue/{cv_id}/'
        })
        # Library is left alone
        self.assertEqual(self.library_file('Invincible 001 (2003).cbz'), comic())

    def test_replaces_other_metadata(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        self.add_files(volume_id, 'Invincible 001.cbz')
        source = join(self.root, 'Volume Invincible', 'Invincible 001.cbz')
        with ZipFile(source, 'a') as zip:
            zip.writestr('comicinfo.xml', '<ComicInfo/>')
            zip.writestr('sub/ComicInfo.xml', '<ComicInfo/>')
        export_volume(volume_id)
        self.assertEqual(self.comicinfo()['Number'], '1')
        with ZipFile(source) as zip:
            self.assertIn('sub/ComicInfo.xml', zip.namelist())

    def test_disabled(self):
        volume_id = self.invincible(1)
        self.settings(export_reader_sidecar=False)
        export_volume(volume_id)
        with open(join(self.reader, self.comics()[0]), 'rb') as f:
            self.assertEqual(f.read(), comic())

    def test_changed_metadata_keeps_file(self):
        volume_id = self.invincible(1)
        export_volume(volume_id)
        published = join(self.reader, self.comics()[0])
        before = stat(published)
        get_db().execute("UPDATE issues SET description = 'New';")
        commit()
        self.assertEqual(export_volume(volume_id), (1, 0))
        self.assertEqual(stat(published).st_ino, before.st_ino)
        self.assertEqual(export_volume(volume_id), (0, 0))

    def test_damaged_zip_is_published_as_is(self):
        volume_id = self.invincible(1)
        with patch.object(
            reader_export, 'add_comicinfo_to_zip', side_effect=BadZipFile
        ):
            self.assertEqual(export_volume(volume_id), (1, 0))
        with open(join(self.reader, self.comics()[0]), 'rb') as f:
            self.assertEqual(f.read(), comic())
        self.assertEqual(export_volume(volume_id), (0, 0))

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_cbr(self):
        for number, content in enumerate((RAR4, RAR5), 1):
            # Links can't be read, but aren't pages either
            with self.subTest(number):
                volume_id = self.add_volume(f'Comic {number}', 2003, [1])
                name = f'Comic {number} 001.cbr'
                self.add_files(volume_id, name, content=b64decode(content))
                self.assertEqual(export_volume(volume_id), (1, 0))
                self.assertEqual(
                    self.comics()[number - 1],
                    f'Comic {number} (2003)/Comic {number} #001 (2003).cbz'
                )
                self.assertEqual(self.comicinfo(number - 1)['Number'], '1')
                with ZipFile(
                    join(self.reader, self.comics()[number - 1])
                ) as zip:
                    self.assertIsNone(zip.testzip())
                    for page, expected in RAR_FILES.items():
                        if page != 'ComicInfo.xml':
                            self.assertEqual(zip.read(page), expected)
                self.assertEqual(export_volume(volume_id), (0, 0))

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_unreadable_cbr(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        rar = b64decode(RAR5)
        self.add_files(volume_id, 'Invincible 001.cbr', content=rar)
        export_volume(volume_id)
        self.assertEqual(
            self.comics(), ['Invincible (2003)/Invincible #001 (2003).cbz']
        )

        # New version of the file can't be converted, so it's a CBR again
        self.add_files(volume_id, 'Invincible 001.cbr', content=rar + b'0')
        with patch.object(
            reader_export, 'convert_rar_to_temp_zip', side_effect=ArchiveError
        ):
            self.assertEqual(export_volume(volume_id), (1, 0))
        self.assertEqual(self.tree(self.reader), [
            'Invincible (2003)/Invincible #001 (2003).cbr',
            'Invincible (2003)/Invincible #001 (2003).metadata.json'
        ])

        # What's already published isn't converted
        self.assertEqual(export_volume(volume_id), (0, 0))
        self.assertEqual(
            self.comics(), ['Invincible (2003)/Invincible #001 (2003).cbr']
        )

        # Unless it's gone
        remove(join(self.reader, self.comics()[0]))
        export_volume(volume_id)
        self.assertEqual(
            self.comics(), ['Invincible (2003)/Invincible #001 (2003).cbz']
        )


class webhook(LibraryTestCase):
    def setUp(self) -> None:
        super().setUp()
        reader_export.pending_webhook.clear()
        self.timer = patch.object(reader_export, 'Timer').start()
        self.post = patch.object(reader_export, 'post').start()
        self.post.return_value.status_code = 200
        self.addCleanup(patch.stopall)
        self.addCleanup(setattr, reader_export, 'webhook_timer', None)
        self.settings(
            reader_webhook_url='https://reader.example/hook',
            reader_webhook_token='secret'
        )

    def test_changes_are_combined(self):
        reader_export._queue_webhook(5, 2, 0)
        reader_export._queue_webhook(5, 0, 1)
        reader_export._queue_webhook(5, 0, 0)
        self.post.assert_not_called()
        reader_export._flush_webhook()
        reader_export._flush_webhook()
        self.post.assert_called_once()
        args, kwargs = self.post.call_args
        self.assertEqual(args, ('https://reader.example/hook',))
        self.assertEqual(kwargs['json'], {
            'event': 'reader_export', 'published': 2, 'removed': 1,
            'volume_id': 5
        })
        self.assertEqual(kwargs['headers']['Authorization'], 'Bearer secret')
        self.assertFalse(kwargs['allow_redirects'])

    def test_failure_is_only_logged(self):
        for outcome in (ConnectionError('secret'), ValueError('secret')):
            self.post.side_effect = outcome
            with self.assertLogs(level='WARNING') as logs:
                self.assertFalse(reader_export.send_webhook('http://x', 's', {}))
            self.assertNotIn('secret', ''.join(logs.output))

        self.post.side_effect = None
        self.post.return_value.status_code = 500
        self.assertFalse(reader_export.send_webhook('http://x', '', {}))

    def test_disabled(self):
        self.settings(reader_webhook_url='')
        reader_export._queue_webhook(5, 2, 0)
        self.timer.assert_not_called()


class reader_settings(LibraryTestCase):
    def update(self, **values):
        Settings().update(values, from_public=True)

    def test_reader_folder(self):
        self.add_volume('Invincible', 2003, [1], folder='sub/Invincible')
        for folder in (
            self.dir, self.root, self.downloads,
            self.make_folder('downloads', 'reader'),
            self.make_folder('library', 'sub'),
            self.make_folder('library', 'sub', 'Invincible'),
            self.make_folder('library', 'sub', 'Invincible', 'reader')
        ):
            with self.subTest(folder=folder), \
                    self.assertRaises(InvalidKeyValue):
                self.update(reader_folder=folder)

        with self.assertRaises(FolderNotFound):
            self.update(reader_folder=join(self.dir, 'missing'))

        for folder in (
            self.make_folder('reader'), self.make_folder('library', 'reader')
        ):
            self.update(reader_folder=folder)
            self.assertEqual(Settings().sv.reader_folder, folder + '/')

        with self.assertRaises(InvalidKeyValue):
            self.update(download_folder=folder)
        with self.assertRaises(RootFolderInvalid):
            RootFolders().add(folder)

        # Can still save settings when folder is gone
        from os import rmdir
        rmdir(folder)
        self.update(reader_folder=folder + '/')
        self.update(reader_folder='')

    def test_webhook_url(self):
        for url in (
            'ftp://x', 'file:///etc/passwd', 'reader.example', 'http://',
            'http://x:port', 'http://a b'
        ):
            with self.subTest(url=url), self.assertRaises(InvalidKeyValue):
                self.update(reader_webhook_url=url)
        self.update(reader_webhook_url=' https://reader.example:80/x ')
        self.assertEqual(
            Settings().sv.reader_webhook_url, 'https://reader.example:80/x'
        )

    def test_token_is_masked(self):
        with self.assertLogs(level='INFO') as logs:
            self.update(reader_webhook_token='secret')
        self.assertNotIn('secret', ''.join(logs.output))
        self.assertEqual(
            Settings().get_public_settings().todict()['reader_webhook_token'],
            Constants.CREDENTIAL_REPLACEMENT
        )
        self.update(reader_webhook_token=Constants.CREDENTIAL_REPLACEMENT)
        self.assertEqual(Settings().sv.reader_webhook_token, 'secret')
        self.update(reader_webhook_token='')
        self.assertEqual(Settings().sv.reader_webhook_token, '')
        with self.assertRaises(InvalidKeyValue):
            self.update(reader_webhook_token='a\nb')

    def test_link_mode(self):
        self.update(reader_link_mode='hardlink', import_only_monitored=False)
        self.assertEqual(
            Settings().sv.reader_link_mode, ReaderLinkMode.HARDLINK
        )
        self.assertEqual(
            Settings().sv.todict()['reader_link_mode'], 'hardlink'
        )
        with self.assertRaises(InvalidKeyValue):
            self.update(reader_link_mode='symlink')


if __name__ == '__main__':
    unittest.main()
