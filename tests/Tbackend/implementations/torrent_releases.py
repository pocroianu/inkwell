# -*- coding: utf-8 -*-

import unittest

from backend.implementations.torrent_releases import (clean_release_title,
                                                      get_publisher_name,
                                                      get_publisher_pack_reason,
                                                      is_vip_release,
                                                      pack_contains_wanted,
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

    def test_archives(self):
        self.assertTrue(pack_has_archives(['a/1939.ZIP']))
        self.assertFalse(pack_has_archives(['a/001.cbz', 'a/info.txt']))


if __name__ == '__main__':
    unittest.main()
