# -*- coding: utf-8 -*-

import unittest
from os import makedirs
from os.path import join

from backend.base.custom_exceptions import RemoteMappingInvalid
from backend.implementations.remote_mapping import RemoteMappings
from tests.Tbackend.environment import EnvironmentTestCase

to_local = RemoteMappings.remote_to_local
to_remote = RemoteMappings.local_to_remote


class translating_paths(EnvironmentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.add_qbittorrent()
        self.local = join(self.folder, 'my_dl')
        self.other = join(self.folder, 'myXdl')
        makedirs(self.local)
        makedirs(self.other)
        return

    def test_only_exact_folder(self):
        RemoteMappings.add(1, '/data/my_dl', self.local)
        self.assertEqual(
            to_local(1, '/data/my_dl/A/b.cbz'), self.local + '/A/b.cbz'
        )
        self.assertEqual(
            to_remote(1, self.local + '/A%/b.cbz'), '/data/my_dl/A%/b.cbz'
        )
        for path in (
            '/data/myXdl/b.cbz', '/DATA/MY_DL/b.cbz', '/data/my_dl2/b.cbz',
            '/data', '/x/data/my_dl/b.cbz'
        ):
            self.assertEqual(to_local(1, path), path)
        for path in (self.other + '/b.cbz', self.local.upper() + '/b.cbz'):
            self.assertEqual(to_remote(1, path), path)
        # Of another client
        self.assertEqual(to_local(2, '/data/my_dl/b'), '/data/my_dl/b')

        RemoteMappings.add(1, '/data/myXdl', self.other)
        self.assertEqual(to_local(1, '/data/myXdl/b'), self.other + '/b')

    def test_folder_itself(self):
        "Whether the path ends with a slash doesn't matter"
        RemoteMappings.add(1, '/data/my_dl', self.local)
        for end in ('', '/'):
            self.assertEqual(to_remote(1, self.local + end), '/data/my_dl/')
            self.assertEqual(to_local(1, '/data/my_dl' + end), self.local + '/')

    def test_root(self):
        RemoteMappings.add(1, '/', self.local)
        self.assertEqual(to_local(1, '/a/b'), self.local + '/a/b')
        self.assertEqual(to_remote(1, self.local), '/')

    def test_windows_client(self):
        for remote in ('d:\\Torrents', 'D:/Torrents/x/..', 'D:\\Torrents\\'):
            with self.subTest(remote=remote):
                mapping = RemoteMappings.add(1, remote, self.local)
                self.assertEqual(
                    mapping.get()['remote_path'], 'D:\\Torrents\\'
                )
                for path in (
                    'D:\\Torrents\\A\\b.cbz', 'd:/torrents/A/b.cbz'
                ):
                    self.assertEqual(
                        to_local(1, path), self.local + '/A/b.cbz'
                    )
                self.assertEqual(
                    to_remote(1, self.local + '/A/b.cbz'),
                    'D:\\Torrents\\A\\b.cbz'
                )
                self.assertEqual(to_local(1, 'D:\\Other\\b'), 'D:\\Other\\b')
                with self.assertRaises(RemoteMappingInvalid):
                    RemoteMappings.add(1, 'D:\\Torrents\\Sub', self.other)
                mapping.update(remote_path='E:\\')
                self.assertEqual(to_remote(1, self.local), 'E:\\')
                mapping.delete()

        mapping = RemoteMappings.add(1, '\\\\nas\\share', self.local)
        self.assertEqual(to_local(1, '\\\\nas\\share\\b'), self.local + '/b')

    def test_relative_path(self):
        "It has nothing to do with the folder that we're running in"
        with self.assertRaises(RemoteMappingInvalid):
            RemoteMappings.add(1, 'data/torrents', self.local)


if __name__ == '__main__':
    unittest.main()
