# -*- coding: utf-8 -*-

from os import chmod, geteuid, link, listdir, makedirs, name, remove, stat
from os.path import basename, dirname, exists, join
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from zipfile import ZipFile

from defusedxml.common import DefusedXmlException

from backend.base.files import (set_file_date, set_volume_folder_owner_group,
                                set_volume_folder_permissions)

from ..library_env import comic

BOMB = '''<?xml version="1.0"?>
<!DOCTYPE lolz [
 <!ENTITY a "aaaaaaaaaa">
 <!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">
]>
<rss><channel><title>&b;</title></channel></rss>'''


class HardlinkTests(TestCase):
    "Hardlinks to a library file, like the file of a torrent, never change"

    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = join(folder.name, 'library', 'A', '1.cbz')
        self.other = join(folder.name, 'other.cbz')
        makedirs(dirname(self.file))

    def link(self, content: bytes) -> None:
        for file in (self.file, self.other):
            if exists(file):
                remove(file)
        with open(self.other, 'wb') as f:
            f.write(content)
        chmod(self.other, 0o644)
        link(self.other, self.file)
        self.before = self.snapshot()

    def snapshot(self):
        s = stat(self.other)
        with open(self.other, 'rb') as f:
            return s.st_ino, s.st_mode, s.st_mtime_ns, s.st_gid, f.read()

    def assert_untouched(self) -> None:
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(
            sorted(listdir(dirname(self.file))), [basename(self.file)]
        )

    def test_metadata_in_zip(self):
        from backend.implementations.metadata_formats import _export_to_zip
        for xml in ('<a/>', '<b/>'):
            self.link(comic())
            _export_to_zip(xml, self.file)
            self.assert_untouched()
            # The second time, there already is a metadata file
            with open(self.file, 'rb') as f:
                content = f.read()
            self.link(content)
            _export_to_zip(xml * 2, self.file)
            self.assert_untouched()
            with ZipFile(self.file) as zip:
                self.assertEqual(zip.read('ComicInfo.xml'), xml.encode() * 2)
                self.assertEqual(len(zip.namelist()), 11)
            self.assertEqual(stat(self.file).st_mode & 0o777, 0o644)

    def test_metadata_file(self):
        from backend.implementations.metadata_formats import \
            export_volume_cover_file
        self.file = join(dirname(self.file), 'cover.jpg')
        self.link(b'old')
        export_volume_cover_file(b'new', dirname(self.file))
        self.assert_untouched()
        with open(self.file, 'rb') as f:
            self.assertEqual(f.read(), b'new')

    def test_properties(self):
        root = dirname(dirname(self.file))
        folder = dirname(self.file)
        for change in (
            lambda: set_file_date(self.file, '2000-01-01'),
            lambda: set_volume_folder_permissions(folder, root, '770')
        ):
            self.link(comic())
            change()
            self.assert_untouched()
            self.assertNotEqual(stat(self.file).st_ino, self.before[0])

            # Not copied when there's nothing to change
            remove(self.other)
            link(self.file, self.other)
            self.before = self.snapshot()
            change()
            self.assert_untouched()
            self.assertEqual(stat(self.file).st_ino, self.before[0])

    @skipUnless(
        name == 'posix' and geteuid() == 0, 'Only root can use any group'
    )
    def test_group(self):
        self.link(comic())
        set_volume_folder_owner_group(
            dirname(self.file), dirname(dirname(self.file)), '12345'
        )
        self.assert_untouched()
        self.assertEqual(stat(self.file).st_gid, 12345)


class XMLTests(TestCase):
    def test_entities_are_refused(self):
        from backend.implementations import metadata_formats
        from backend.implementations.indexer_clients.torrent import Torznab
        from backend.implementations.indexer_clients.usenet import Newznab

        for module in (metadata_formats, Torznab, Newznab):
            parsers = [
                v for k, v in vars(module).items()
                if getattr(v, '__module__', '').startswith('defusedxml')
                or getattr(v, '__name__', '').startswith('defusedxml')
            ]
            self.assertTrue(parsers, module.__name__)
            for parser in parsers:
                func = getattr(parser, 'fromstring', parser)
                with self.assertRaises(DefusedXmlException):
                    func(BOMB)
