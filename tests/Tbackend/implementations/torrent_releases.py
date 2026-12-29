# -*- coding: utf-8 -*-

import unittest
from os import makedirs
from os.path import dirname, join
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from backend.implementations.pack_import import (ImportFailure,
                                                 collect_units,
                                                 pack_contains_wanted,
                                                 select_units)
from backend.implementations.torrent_releases import (clean_release_title,
                                                      get_publisher_name,
                                                      get_publisher_pack_reason,
                                                      is_vip_release,
                                                      pack_has_archives)
from backend.implementations.volumes import Volume
from tests.Tbackend.environment import EnvironmentTestCase


class titles(unittest.TestCase):
    def test_vip(self):
        for title in ('Example [VIP]', 'Example [ENG / CBZ] [vip]',
                      '(VIP) Example'):
            self.assertTrue(is_vip_release(title), title)
        for title in ('VIP #1 (2001)', 'The VIP Treatment', 'Example'):
            self.assertFalse(is_vip_release(title), title)

    def test_whitespace(self):
        title = f'Example {" " * 30000}#1 {" " * 30000}[VIP]'
        start = monotonic()
        self.assertTrue(is_vip_release(title))
        self.assertEqual(clean_release_title(title), 'Example #1')
        self.assertLess(monotonic() - start, 3)

    def test_cleaning(self):
        for title, result in (
            ('Example #1-50 by Some Writer, A. Nother [ENG / CBZ] [VIP]',
             'Example #1-50'),
            ('Example (2003-2018) by Some Writer [ENG / CBR CBZ]',
             'Example (2003-2018)'),
            # Not sure that it's an author
            ('Stand by Me 001 (2001)', 'Stand by Me 001 (2001)'),
            ('Example 001 (1939)', 'Example 001 (1939)'),
            ('[VIP]', '[VIP]')
        ):
            self.assertEqual(clean_release_title(title), result)

    def test_publisher(self):
        for publisher, name in (
            ('Marvel Comics', 'marvel'), ('Marvel', 'marvel'),
            ('DC Comics', 'dc'), ('Timely', 'marvel'),
            ('Image Comics Inc.', 'image'), ('Comics', ''), (None, '')
        ):
            self.assertEqual(get_publisher_name(publisher), name)


class packs(EnvironmentTestCase):
    def setUp(self) -> None:
        super().setUp()
        volume = Volume(1)
        self.volume_data = volume.get_data()
        self.issues = volume.get_issues()
        return

    def test_publisher_packs(self):
        for title, is_pack in (
            ('Complete Example Chronology 1939', True),
            ('Example Chronology 1938-1941 [ENG / CBZ] [VIP]', True),
            ('Example Comics - All issues from 1939', True),
            ('Example Comics (1939)', True),
            ('Example Chronology 1941', False),
            ('Example Chronology', False),
            ('Other Chronology 1939', False),
            ('Example Zombies Complete Collection 1939', False)
        ):
            reason = get_publisher_pack_reason(
                title, self.volume_data, (1939, 1940)
            )
            self.assertEqual(reason is not None, is_pack, title)

        self.volume_data.publisher = None
        self.assertIsNone(get_publisher_pack_reason(
            'Example Chronology 1939', self.volume_data, (1939, 1940)
        ))

    def contains(self, files, issue_id=None) -> bool:
        return pack_contains_wanted(
            files, self.volume_data, self.issues, issue_id
        )

    def test_files(self):
        files = [
            'Pack/Other Series 001 (1939).cbz',
            'Pack/Example Comics 002 (1939).cbz',
            'Pack/Example Comics 003 (1939).txt'
        ]
        self.assertTrue(self.contains(files))
        self.assertTrue(self.contains(files, 2))
        self.assertFalse(self.contains(files, 1))
        self.assertFalse(self.contains(files, 3))
        self.assertFalse(self.contains(files[:1]))
        self.assertFalse(self.contains([]))

    def test_only_monitored(self):
        for issue in self.issues:
            issue.monitored = False
        files = ['Example Comics 002 (1939).cbz']
        self.assertFalse(self.contains(files))
        self.assertTrue(self.contains(files, 2))

    def test_downloaded(self):
        for issue in self.issues:
            issue.monitored = issue.id == 2
        self.issues[1].files = [{'filepath': __file__ + '.cbz'}]
        files = ['Pack/Example Comics 002 (1939).cbz']
        with patch('backend.implementations.pack_import.exists',
                   return_value=True):
            self.assertFalse(self.contains(files))
            self.assertTrue(self.contains(files, 2))

    def test_same_as_import(self):
        "The check before downloading and the import see the same files"
        for issue in self.issues:
            issue.monitored = issue.id == 1
        for name, is_match in (
            ('001 - Example Comics 001 (1939).cbz', True),
            ('001 Example Comics 001 (1939) (Digital).cbr', True),
            ('001_Example_Comics_001_(1939).cbz', True),
            ('Example Comics 001 (October 1939) (Digital).cbr', True),
            ('1939-10 - Example Comics 001.cbz', True),
            ('001 - 1939-10 - Example Comics 001.cbz', True),
            ('[1939-10-31] Example Comics #1.cbz', True),
            ('10 October/012 - Example Comics 001 (1939).cbz', True),
            ('1999-10 - Example Comics 001.cbz', False),
            ('001 - Other Comics 001 (1939).cbz', False),
            ('001 - Example Comics 002 (1939).cbz', False),
            ('TPB/Example Comics 001 (1939).cbz', False)
        ):
            files = [f'Pack/{name}', 'Pack/002 - Different 001 (1939).cbz']
            with self.subTest(name), TemporaryDirectory() as folder:
                self.assertEqual(self.contains(files), is_match)
                self.assertEqual(self.contains(files, 1), is_match)

                for file in files:
                    makedirs(dirname(join(folder, file)), exist_ok=True)
                    with open(join(folder, file), 'wb') as f:
                        f.write(b'example')
                units = collect_units(join(folder, 'Pack'), folder)
                self.assertEqual(len(units), 2)
                try:
                    selection = [s.unit.name for s in select_units(
                        units, self.volume_data, self.issues, ()
                    )]
                except ImportFailure:
                    selection = []
                self.assertEqual(selection, files[:1] if is_match else [])

    def test_page_folders(self):
        pages = [f'Pack/Example Comics 001 (1939)/{p}.jpg' for p in range(9)]
        self.assertTrue(self.contains(pages, 1))
        self.assertFalse(self.contains(pages, 2))

    def test_archives(self):
        self.assertTrue(pack_has_archives(['a/1939.ZIP']))
        self.assertFalse(pack_has_archives(['a/001.cbz', 'a/info.txt']))


if __name__ == '__main__':
    unittest.main()
