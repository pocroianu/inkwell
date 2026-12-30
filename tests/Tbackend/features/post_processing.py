from base64 import b64decode
from io import BytesIO
from os import mkdir, stat, symlink, walk
from os.path import basename, dirname, exists, getsize, islink, join
from sqlite3 import OperationalError
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from backend.base.archives import is_archive_tool_installed, is_rar_intact
from backend.base.definitions import (Constants, DownloadClientIdentifier,
                                      DownloadState, SpecialVersion,
                                      StatusType)
from backend.features.post_processing import (PostProcessor,
                                              PostProcessorExternalComplete,
                                              PostProcessorExternalCopySeeding)
from backend.implementations import pack_import
from backend.implementations.volumes import determine_special_version
from backend.internals.db import commit, get_db
from backend.internals.status import StatusHandlers
from tests.Tbackend.base.archives import RAR5
from tests.Tbackend.library_env import LibraryTestCase, comic

# Folder 'Sub [x] é' with 'Invincible 001 (2003).cbz' up to and including 003
RAR_PACK = (
    'UmFyIRoHAQDz4YLrCwEFBwAGAQGAgIAAS6dG0UICAwvXAATuAKSDAqUgSmKABQEkU3ViIFt4'
    'XSDDqS9JbnZpbmNpYmxlIDAwMyAoMjAwMykuY2J6CgMTLDA0a0gzAxLHyVQlVEJPkzdXnqCQ'
    '46gOl4EaMYWgWZBiZGBgaSbFaHYHdQZGks00zMD+VT8+fPze9T7mo6UYlQLP8rf04zL04r/j'
    'KE2ZIDqRwPaqBt6zlPZUAeYL/aB3sVPXQgIDC9oABO4ApIMCfGt3uoAFASRTdWIgW3hdIMOp'
    'L0ludmluY2libGUgMDAyICgyMDAzKS5jYnoKAxMsMDRrJ0wCEsDNVzREQj+TM8GOgihXK0m3'
    'RjhdAuYSIBEhAQBSJQxVhRxAf4kSFJd69d3Jb1U6tWrZsyn/vUbKMSgE/5Uq04zL029csct/'
    'dyA6kaDyogbOr5TuVAHvBfjAAKdOB6NCAgML2AAE7gCkgwJWsUEJgAUBJFN1YiBbeF0gw6kv'
    'SW52aW5jaWJsZSAwMDEgKDIwMDMpLmNiegoDEywwNGtZDwESxcpVJVRCT5M3V56gmhel4E6T'
    'qEYWgWZBiZGBgaSa3aKZ2B3UGRpLNNMzA/lU/Pnz83vU+1iOlGJTCrv7WucZl6cV+wi+S8kB'
    '1I4HtUA29ZynsqAPfC/mgFns95MiAgMLAAEA7YMBgAABClN1YiBbeF0gw6kKAxMsMDRrJ0wC'
    'Eh13VlEDBQQA'
)


class DownloadTestCase(LibraryTestCase):
    def make_download(
        self, source, volume_id, issue_id=None, covered_issues=None,
        forced=False, identifier=DownloadClientIdentifier.TORRENT
    ):
        download_id = get_db().execute("""
            INSERT INTO download_queue(
                volume_id, client_type, download_link, force_original_name,
                source_type, source_name
            ) VALUES (?, 'x', 'x', ?, 'x', 'x');
            """,
            (volume_id, forced)
        ).lastrowid
        commit()
        return SimpleNamespace(
            id=download_id, volume_id=volume_id, issue_id=issue_id,
            covered_issues=covered_issues, files=[source],
            filename_body='The Download', title='The Download',
            identifier=identifier, state=DownloadState.IMPORTING_STATE,
            web_link=None, web_title=None, web_sub_title=None,
            source_name='Source', download_link='link', download_service=None
        )

    def make_folder_pack(self, files, name='Invincible Pack'):
        folder = join(self.dir, 'torrents', name)
        for file, content in files.items():
            self.write(join(folder, file), content)
        return folder

    def make_zip_pack(self, files, name='pack.zip'):
        path = join(self.downloads, name)
        with ZipFile(path, 'w') as zip:
            for file, content in files.items():
                zip.writestr(file, content)
        return path

    def snapshot(self, folder):
        result = {}
        for base, _, files in walk(folder):
            s = stat(base)
            result[base] = (s.st_mtime_ns, s.st_mode)
            for file in files:
                path = join(base, file)
                s = stat(path)
                with open(path, 'rb') as f:
                    result[path] = (
                        s.st_mtime_ns, s.st_ctime_ns, s.st_mode, s.st_nlink,
                        f.read()
                    )
        return result

    def history(self):
        return [row[0] for row in get_db().execute(
            "SELECT success FROM download_history;"
        ).fetchall()]

    def library(self, volume_id):
        return self.tree(get_db().execute(
            "SELECT folder FROM volumes WHERE id = ?;", (volume_id,)
        ).fetchone()[0])

    def assert_failed(self, volume_id, source):
        self.assertEqual(self.library(volume_id), [])
        self.assertTrue(exists(source))
        self.assertEqual(self.history(), [0])
        self.assertTrue(
            StatusHandlers().problem_reported(StatusType.IMPORT_FAILED)
        )
        self.assertEqual(self.tree(self.downloads), [
            f for f in self.tree(self.downloads) if not f.startswith('.')
        ])


class torrent_packs(DownloadTestCase):
    def test_chronology_pack_with_one_wanted(self):
        volume_id = self.add_volume(
            'Marvel Comics', 1939, [1], date='1939-10-01'
        )
        source = self.make_folder_pack({
            '001 - Marvel Comics #1 (1939-10).cbz': comic(filler='wanted'),
            **{
                f'{n:03} - Marvel Mystery Comics #{n} (1939-12).cbz': None
                for n in range(2, 120)
            },
            '120 - Daring Mystery Comics #1 (1940-01).cbz': None,
            'info.txt': b'text'
        }, 'Marvel Chronology')
        before = self.snapshot(source)

        download = self.make_download(source, volume_id, issue_id=1)
        pp = PostProcessorExternalCopySeeding(download)
        pp.seeding()

        files = self.library(volume_id)
        self.assertEqual(len(files), 1)
        self.assertNotIn('001 -', files[0])
        self.assertEqual(self.downloaded(volume_id), ['1'])
        self.assertEqual(self.history(), [1])
        self.assertEqual(download.files, [source])

        pp.success()
        self.assertEqual(self.snapshot(source), before)
        self.assertEqual(self.tree(self.downloads), [])

    def test_one_issue_volume_is_probably_tpb(self):
        volume_id = self.add_volume('Example', 2003, [1], date='2003-12-01')
        self.assertEqual(
            determine_special_version(volume_id), SpecialVersion.TPB
        )

    def test_chronology_pack_with_compact_dates(self):
        for title, year, number, wanted in (
            ('Marvel Comics', 1939, 1,
             '193910 Marvel Comics v1 001.cbz'),
            ('Marvel Mystery Comics', 1939, 2,
             '193912 Marvel Mystery Comics v1 002.cbz'),
            ('Fantastic Four', 1961, 1,
             '196111 Fantastic Four v1 001.cbz')
        ):
            with self.subTest(title=title):
                volume_id = self.add_volume(
                    title, year, [number], date=f'{year}-12-01'
                )
                # Old volumes with one issue used to be seen as a TPB
                self.assertEqual(
                    determine_special_version(volume_id), SpecialVersion.NORMAL
                )
                source = self.make_folder_pack({
                    file: comic(filler=file) for file in (
                        '193910 Marvel Comics v1 001.cbz',
                        '193912 Marvel Mystery Comics v1 002.cbz',
                        '196111 Fantastic Four v1 001.cbz',
                        '199801 Fantastic Four v3 001.cbz'
                    )
                }, f'Chronology for {title}')
                issue_id = self.issue_ids(volume_id)[str(number)]
                PostProcessorExternalCopySeeding(self.make_download(
                    source, volume_id, issue_id=issue_id
                )).seeding()

                self.assertEqual(self.downloaded(volume_id), [str(number)])
                file, = self.library(volume_id)
                with open(
                    join(self.root, f'Volume {title}', file), 'rb'
                ) as f:
                    self.assertEqual(f.read(), comic(filler=wanted))

    def test_first_ten_of_run_with_trades_and_variants(self):
        volume_id = self.add_volume(
            'Invincible', 2003, range(1, 145), monitored=range(1, 11)
        )
        files = {
            f'Issues/Invincible {n:03} (2003) (digital).cbz': None
            for n in range(1, 145)
        }
        files.update({
            f'Trades/Invincible {n:02} (2003).cbz': comic(60)
            for n in range(1, 5)
        })
        files.update({
            f'Invincible v{n:02} (2003) (TPB).cbz': comic(60)
            for n in range(1, 5)
        })
        files.update({
            f'Issues/Invincible {n:03} (2003) (Variant Cover).cbz': comic(1)
            for n in range(1, 20)
        })
        files['Issues/Invincible 003 (2003) (Variant).cbz'] = comic(12, 'x' * 99)
        files['Spin-offs/Invincible Universe 001 (2003).cbz'] = None
        source = self.make_folder_pack(files)

        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id, covered_issues=(1.0, 144.0))
        ).seeding()

        self.assertEqual(
            self.downloaded(volume_id), [str(n) for n in range(1, 11)]
        )
        self.assertEqual(len(self.library(volume_id)), 10)
        for file in self.library(volume_id):
            # So not a trade, cover or variant
            self.assertEqual(
                getsize(join(self.root, 'Volume Invincible', file)),
                len(comic())
            )

    def test_only_covers_is_not_an_issue(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_folder_pack({
            'Invincible 001 (2003) (variant).cbz': comic(1),
            'Invincible 002 (2003).cbz': None,
            'covers/001.jpg': b'image'
        })
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        self.assertEqual(self.downloaded(volume_id), ['2'])

    def test_nothing_matches(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_folder_pack({
            f'Something Else {n:03} (2003).cbz': None for n in range(1, 4)
        })
        before = self.snapshot(source)
        for keep in (True, False):
            with patch(
                'backend.features.post_processing.getattr',
                return_value=keep, create=True
            ):
                get_db().execute("DELETE FROM download_history;")
                pp = PostProcessorExternalCopySeeding(
                    self.make_download(source, volume_id)
                )
                pp.seeding()
                self.assert_failed(volume_id, source)
                pp.success()
                self.assert_failed(volume_id, source)
        self.assertEqual(self.snapshot(source), before)

    def test_setting_off_keeps_all_matches_but_not_the_rest(self):
        self.settings(import_only_monitored=False)
        volume_id = self.add_volume('Invincible', 2003, range(1, 6), [1])
        source = self.make_folder_pack({
            **{f'Invincible {n:03} (2003).cbz': None for n in range(1, 6)},
            'Something Else 001 (2003).cbz': None
        })
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        self.assertEqual(len(self.downloaded(volume_id)), 5)
        self.assertEqual(len(self.library(volume_id)), 5)

    def test_setting_off_nothing_matches(self):
        self.settings(import_only_monitored=False)
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_folder_pack({
            'Other 001 (2003).cbz': None, 'Other 002 (2003).cbz': None
        })
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        self.assert_failed(volume_id, source)

    def test_not_imported_again(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_folder_pack({
            'Invincible 001 (2003).cbz': None, 'Invincible 002 (2003).cbz': None
        })
        download = self.make_download(source, volume_id, issue_id=1)
        PostProcessorExternalCopySeeding(download).seeding()
        # E.g. after a restart
        PostProcessorExternalCopySeeding(download).seeding()
        self.assertEqual(self.history(), [1])
        self.assertEqual(len(self.library(volume_id)), 2)

    def test_success_without_seeding_first(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.write(join(self.dir, 'torrents', 'x.cbz'))
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id, issue_id=1, covered_issues=1.0)
        ).success()
        self.assertEqual(self.library(volume_id), ['The Download.cbz'])
        self.assertEqual(self.downloaded(volume_id), ['1'])
        self.assertTrue(exists(source))

    def test_other_outcomes_keep_torrent_files(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_folder_pack({'Invincible 001 (2003).cbz': None})
        for pp_class in (
            PostProcessorExternalCopySeeding, PostProcessorExternalComplete
        ):
            for outcome in ('canceled', 'shutdown', 'failed', 'success'):
                with self.subTest(pp=pp_class, outcome=outcome):
                    pp = pp_class(self.make_download(source, volume_id))
                    getattr(pp, outcome)()
                    self.assertEqual(
                        self.tree(source), ['Invincible 001 (2003).cbz']
                    )

    def test_torrent_files_deleted_when_not_kept(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_folder_pack({'Invincible 001 (2003).cbz': None})
        pp = PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        )
        self.settings(keep_torrents_seeding=False)
        pp.seeding()
        self.assertTrue(exists(source))
        pp.success()
        self.assertFalse(exists(source))
        self.assertEqual(self.downloaded(volume_id), ['1'])

    def test_protected_torrent_always_kept(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_folder_pack({'Invincible 001 (2003).cbz': None})
        download = self.make_download(source, volume_id)
        download.is_protected = True
        with patch(
            'backend.features.post_processing.getattr',
            side_effect=lambda obj, name, default: (
                False if name == 'keep_torrents_seeding' else
                getattr(obj, name, default)
            ),
            create=True
        ):
            pp = PostProcessorExternalCopySeeding(download)
            pp.seeding()
            pp.success()
            pp.canceled()
        self.assertTrue(exists(join(source, 'Invincible 001 (2003).cbz')))
        self.assertEqual(self.downloaded(volume_id), ['1'])

    def test_not_enough_space(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_folder_pack({
            'Invincible 001 (2003).cbz': None, 'Other 001.cbz': None
        })
        with patch(
            'backend.implementations.pack_import.has_free_space',
            return_value=False
        ):
            PostProcessorExternalCopySeeding(
                self.make_download(source, volume_id)
            ).seeding()
        self.assert_failed(volume_id, source)

    def test_failed_copy_leaves_nothing(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_folder_pack({
            'Invincible 001 (2003).cbz': None, 'Invincible 002 (2003).cbz': None
        })
        from backend.base.atomic import copy_to_temp
        with patch(
            'backend.implementations.pack_import.copy_to_temp',
            side_effect=[copy_to_temp(
                join(source, 'Invincible 001 (2003).cbz'),
                self.make_folder('library', 'Volume Invincible')
            ), OSError(28, 'No space left on device')]
        ):
            PostProcessorExternalCopySeeding(
                self.make_download(source, volume_id)
            ).seeding()
        self.assert_failed(volume_id, source)


    def test_failure_halfway_restores_everything(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2, 3])
        PostProcessorExternalCopySeeding(self.make_download(
            self.make_folder_pack({
                'Invincible 001 (2003).cbz': comic(filler='good'),
                'Other 001.cbz': None
            }, 'First'),
            volume_id
        )).seeding()
        folder = join(self.root, 'Volume Invincible')
        name, = self.library(volume_id)

        def contents():
            result = {}
            for file in self.tree(self.root):
                with open(join(self.root, file), 'rb') as f:
                    result[file] = f.read()
            return result

        before = contents()
        source = self.make_folder_pack({
            f'Invincible {n:03} (2003).cbz': comic(11) for n in (1, 2, 3)
        }, 'Second')

        from backend.base.atomic import commit_new
        placed = []

        def fail_on_last(temp_file, target):
            if placed:
                raise FileExistsError(target)
            commit_new(temp_file, target)
            placed.append(target)

        with patch(
            'backend.implementations.pack_import.commit_new', fail_on_last
        ):
            PostProcessorExternalCopySeeding(self.make_download(
                source, volume_id, covered_issues=(1.0, 3.0), forced=True
            )).seeding()
        self.assertEqual(len(placed), 1)
        self.assertEqual(self.history()[-1], 0)
        self.assertEqual(contents(), before)
        self.assertEqual(stat(join(folder, name)).st_nlink, 1)


class selecting(DownloadTestCase):
    def test_duplicates_use_format_preference_then_size(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        self.settings(format_preference='cbz')
        source = self.make_folder_pack({
            'a/Invincible 001 (2003).cbz': comic(10, 'small'),
            'b/Invincible 001 (2003).pdf': b'0' * 100_000,
            'a/Invincible 002 (2003).cbz': comic(10),
            'b/Invincible 002 (2003).cbz': comic(20)
        })
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        files = self.library(volume_id)
        self.assertEqual(len(files), 2)
        sizes = [
            getsize(join(self.root, 'Volume Invincible', f)) for f in files
        ]
        self.assertEqual(
            sizes, [len(comic(10, 'small')), len(comic(20))]
        )

    def test_already_downloaded_unless_asked_for(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2, 3], [1, 2])
        files = {
            f'Invincible {n:03} (2003).cbz': comic(filler='first')
            for n in (1, 2)
        }
        PostProcessorExternalCopySeeding(self.make_download(
            self.make_folder_pack(files, 'First'), volume_id
        )).seeding()
        before = self.snapshot(self.root)
        names = self.library(volume_id)

        files = {f'Invincible {n:03} (2003).cbz': comic(11) for n in (1, 2, 3)}
        source = self.make_folder_pack(files, 'Second')
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        self.assertEqual(self.snapshot(self.root), before)
        self.assertEqual(self.history(), [1, 0])

        # Asked for issue replaces exactly that file
        PostProcessorExternalCopySeeding(self.make_download(
            source, volume_id, issue_id=self.issue_ids(volume_id)['2']
        )).seeding()
        self.assertEqual(self.library(volume_id), names)
        after = self.snapshot(self.root)
        path = join(self.root, 'Volume Invincible')
        self.assertEqual(before[join(path, names[0])], after[join(path, names[0])])
        self.assertEqual(after[join(path, names[1])][-1], comic(11))

        # Forced download covers everything
        PostProcessorExternalCopySeeding(self.make_download(
            source, volume_id, covered_issues=(1.0, 3.0), forced=True
        )).seeding()
        self.assertEqual(self.downloaded(volume_id), ['1', '2', '3'])

    def test_only_replaced_by_readable_comic(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        issue_id = self.issue_ids(volume_id)['1']
        damaged = bytearray(comic(filler='x' * 100))
        damaged[60] ^= 1

        def grab(name, content):
            PostProcessorExternalCopySeeding(self.make_download(
                self.write(join(self.dir, 'torrents', name), content),
                volume_id, issue_id=issue_id
            )).seeding()
            return self.history()[-1]

        self.assertEqual(grab('a.cbz', comic(filler='good')), 1)
        for content in (
            b'<html>404', comic(0), comic()[:-50], bytes(damaged)
        ):
            self.assertEqual(grab('b.cbz', content), 0)
            target = join(self.root, 'Volume Invincible', 'The Download.cbz')
            with open(target, 'rb') as f:
                self.assertEqual(f.read(), comic(filler='good'))
            self.assertEqual(self.library(volume_id), ['The Download.cbz'])

        self.assertEqual(grab('c.cbz', comic(12)), 1)
        with open(target, 'rb') as f:
            self.assertEqual(f.read(), comic(12))

    def test_unknown_library_file_is_not_replaced(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        existing = self.write(
            join(self.root, 'Volume Invincible', 'The Download.cbz'), b'mine'
        )
        source = self.write(join(self.dir, 'torrents', 'x.cbz'))
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id, issue_id=1)
        ).seeding()
        with open(existing, 'rb') as f:
            self.assertEqual(f.read(), b'mine')
        self.assertEqual(
            self.library(volume_id), ['The Download (1).cbz', 'The Download.cbz']
        )

    def test_range_file(self):
        volume_id = self.add_volume('Invincible', 2003, range(1, 7), [1, 2, 3])
        source = self.make_folder_pack({
            'Invincible 001-003 (2003).cbz': comic(60),
            'Invincible 001-006 (2003).cbz': comic(120)
        })
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        self.assertEqual(self.downloaded(volume_id), ['1', '2', '3'])
        self.assertEqual(len(self.library(volume_id)), 1)

    def test_half_and_annual(self):
        volume_id = self.add_volume('Invincible', 2003, ['0', '½', '1'])
        annual_id = self.add_volume('Invincible Annual', 2003, [1])
        source = self.make_folder_pack({
            'Invincible #0 (2003).cbz': None,
            'Invincible #½ (2003).cbz': None,
            'Invincible Annual 01 (2003).cbz': None
        })
        for v in (volume_id, annual_id):
            PostProcessorExternalCopySeeding(
                self.make_download(source, v)
            ).seeding()
        self.assertEqual(self.downloaded(volume_id), ['0', '½'])
        self.assertEqual(self.downloaded(annual_id), ['1'])

    def test_only_file_with_other_number(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_folder_pack({'Invincible 002 (2003).cbz': None})
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id, issue_id=1)
        ).seeding()
        self.assert_failed(volume_id, source)

    def test_page_folder(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_folder_pack({
            f'page{n:02}.jpg': b'image' for n in range(10)
        }, 'Invincible 001 (2003)')
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id, issue_id=1)
        ).seeding()
        self.assertEqual(len(self.library(volume_id)), 10)
        self.assertEqual(self.downloaded(volume_id), ['1'])

    def test_trade(self):
        volume_id = self.add_volume(
            'Invincible', 2003, [1], special_version=SpecialVersion.TPB
        )
        source = self.make_folder_pack({
            'Invincible 001 (2003).cbz': None,
            'Invincible (2003) (TPB).cbz': comic(60)
        })
        PostProcessorExternalCopySeeding(
            self.make_download(source, volume_id)
        ).seeding()
        self.assertEqual(self.downloaded(volume_id), ['1'])
        self.assertEqual(len(self.library(volume_id)), 1)


class importing_from_unreliable_sources(DownloadTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.volume_id = self.add_volume('Invincible', 2003, [1, 2])
        self.pack = self.make_folder_pack({'Invincible 002 (2003).cbz': None})
        self.secret = self.write(join(self.dir, 'secret', 'x.cbz'))
        return

    def grab(self, source):
        PostProcessorExternalCopySeeding(
            self.make_download(source, self.volume_id)
        ).seeding()
        return self.history()[-1]

    def test_link_to_file_outside(self):
        symlink(self.secret, join(self.pack, 'Invincible 001 (2003).cbz'))
        symlink('nowhere', join(self.pack, 'Invincible 003 (2003).cbz'))
        self.assertEqual(self.grab(self.pack), 1)
        self.assertEqual(self.downloaded(self.volume_id), ['2'])

    def test_link_to_file_inside(self):
        self.write(join(self.pack, 'files', '1.cbz'), comic(12))
        symlink(
            join('files', '1.cbz'),
            join(self.pack, 'Invincible 001 (2003).cbz')
        )
        self.assertEqual(self.grab(self.pack), 1)
        self.assertEqual(self.downloaded(self.volume_id), ['1', '2'])
        for file in self.library(self.volume_id):
            self.assertFalse(islink(join(self.root, 'Volume Invincible', file)))

    def test_link_to_folder(self):
        "To somewhere else, and ones that would never end"
        self.write(join(self.dir, 'secret', 'Invincible 001 (2003).cbz'))
        symlink(join(self.dir, 'secret'), join(self.pack, 'a'))
        symlink('.', join(self.pack, 'b'))
        symlink('..', join(self.pack, 'c'))
        symlink(self.pack, join(self.pack, 'd'))
        self.assertEqual(self.grab(self.pack), 1)
        self.assertEqual(self.downloaded(self.volume_id), ['2'])

    def test_download_is_link(self):
        for target in (self.secret, dirname(self.secret)):
            source = join(self.dir, 'torrents', basename(target))
            symlink(target, source)
            self.assertEqual(self.grab(source), 0)
            self.assertEqual(self.library(self.volume_id), [])

        # For example a folder with a nicer name next to it
        source = join(self.dir, 'torrents', 'Invincible')
        symlink('Invincible Pack', source)
        self.assertEqual(self.grab(source), 1)

    def test_database_locked_while_registering(self):
        self.write(join(self.pack, 'Invincible 001 (2003).cbz'))
        real_scan_files = pack_import.scan_files
        for failures, result in ((1000, 0), (2, 1)):
            remaining = iter(range(failures))

            def scan_files(*args, **kwargs):
                if next(remaining, None) is not None:
                    raise OperationalError('database is locked')
                return real_scan_files(*args, **kwargs)

            with self.subTest(failures=failures), \
                    patch.object(pack_import, 'scan_files', scan_files), \
                    patch.object(Constants, 'DB_FAILURE_DELAY', 0.0):
                self.assertEqual(self.grab(self.pack), result)
                # Nothing left behind, so nothing is there twice afterwards
                self.assertEqual(
                    len(self.library(self.volume_id)), 2 * result
                )
        self.assertEqual(self.downloaded(self.volume_id), ['1', '2'])

    @skipUnless(is_archive_tool_installed(), 'bsdtar is needed')
    def test_damaged_rar_never_replaces(self):
        issue_id = self.issue_ids(self.volume_id)['1']

        def grab(content):
            source = self.write(join(self.dir, 'torrents', 'a.cbr'), content)
            PostProcessorExternalCopySeeding(self.make_download(
                source, self.volume_id, issue_id=issue_id
            )).seeding()
            return self.library(self.volume_id)

        def read():
            path = join(self.root, 'Volume Invincible', 'The Download.cbr')
            with open(path, 'rb') as f:
                return f.read()

        good = b64decode(RAR5)
        self.assertEqual(grab(good), ['The Download.cbr'])
        for number, damaged in enumerate((
            good[:200], good.replace(b'page one', b'XXXXXXXX')
        ), 1):
            # Both are kept, as it could also be something the tool can't read
            self.assertIn(f'The Download ({number}).cbr', grab(damaged))
            self.assertEqual(read(), good)

        self.assertTrue(is_rar_intact(
            self.write(join(self.dir, 'x.cbr'), good)
        ))


class direct_downloads(DownloadTestCase):
    def import_direct(self, source, volume_id, **kwargs):
        PostProcessor(self.make_download(
            source, volume_id, identifier=DownloadClientIdentifier.DDL,
            **kwargs
        )).success()

    def test_zip_pack(self):
        volume_id = self.add_volume('Invincible', 2003, range(1, 30), [1, 2, 3])
        nested = BytesIO()
        with ZipFile(nested, 'w') as zip:
            zip.writestr('Invincible 003 (2003).cbz', comic())
        source = self.make_zip_pack({
            **{
                f'Invincible/Invincible {n:03} (2003).cbz': comic()
                for n in range(1, 30) if n != 3
            },
            'more.zip': nested.getvalue(),
            'Invincible 001 (2003) (cover).cbz': comic(1),
            '__MACOSX/._Invincible 001 (2003).cbz': b'junk'
        })
        self.import_direct(source, volume_id)
        self.assertEqual(self.downloaded(volume_id), ['1', '2', '3'])
        self.assertEqual(len(self.library(volume_id)), 3)
        self.assertEqual(self.tree(self.downloads), [])

    def test_zip_pack_without_match_is_kept(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.make_zip_pack({
            'Other 001.cbz': comic(), 'Other 002.cbz': comic()
        })
        self.import_direct(source, volume_id)
        self.assert_failed(volume_id, source)

    def test_names_in_zip_are_not_used_as_path(self):
        self.settings(rename_downloaded_files=False)
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_zip_pack({
            '../../../Invincible 001 (2003).cbz': comic(),
            '..\\..\\Invincible 002 (2003).cbz': comic()
        })
        before = set(self.tree(self.dir))
        self.import_direct(source, volume_id)
        new = set(self.tree(self.dir)) - before
        self.assertTrue(new)
        for file in new:
            if not file.startswith('test.db'):
                self.assertTrue(file.startswith('library/Volume Invincible/'))
        self.assertIn('1', self.downloaded(volume_id))

    def test_damaged_pack_is_kept(self):
        volume_id = self.add_volume('Invincible', 2003, [1, 2])
        source = self.make_zip_pack({
            'Invincible 001 (2003).cbz': comic(),
            'Invincible 002 (2003).cbz': comic()
        })
        with open(source, 'r+b') as f:
            f.seek(200)
            f.write(b'damage')
        self.import_direct(source, volume_id)
        self.assert_failed(volume_id, source)

    def test_page_archive_is_one_issue(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = self.write(join(self.downloads, 'x.cbr'))
        self.import_direct(source, volume_id, issue_id=1, covered_issues=1.0)
        # Also gets proper extension
        self.assertEqual(self.library(volume_id), ['The Download.cbz'])
        self.assertFalse(exists(source))

    @skipUnless(is_archive_tool_installed(), 'bsdtar not installed')
    def test_rar_pack(self):
        volume_id = self.add_volume('Invincible', 2003, range(1, 4), [2])
        source = join(self.downloads, 'pack.rar')
        with open(source, 'wb') as f:
            f.write(b64decode(RAR_PACK))
        self.import_direct(source, volume_id)
        self.assertEqual(self.downloaded(volume_id), ['2'])
        file, = self.library(volume_id)
        folder = get_db().execute("SELECT folder FROM volumes;").fetchone()[0]
        with ZipFile(join(folder, file)) as zip:
            self.assertEqual(zip.read('1.jpg'), b'x2')
        self.assertEqual(self.tree(self.downloads), [])

    def test_usenet_folder_is_removed(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        source = join(self.downloads, 'job')
        mkdir(source)
        self.write(join(source, 'abcdef.cbz'))
        PostProcessorExternalComplete(self.make_download(
            source, volume_id, issue_id=1,
            identifier=DownloadClientIdentifier.USENET
        )).success()
        self.assertEqual(self.downloaded(volume_id), ['1'])
        self.assertFalse(exists(source))

    def test_download_folder_itself_is_not_deleted(self):
        volume_id = self.add_volume('Invincible', 2003, [1])
        self.write(join(self.downloads, 'Invincible 001 (2003).cbz'))
        PostProcessorExternalComplete(self.make_download(
            self.downloads, volume_id, issue_id=1,
            identifier=DownloadClientIdentifier.USENET
        )).success()
        self.assertEqual(self.downloaded(volume_id), ['1'])
        self.assertTrue(exists(self.downloads))
