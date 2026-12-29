# -*- coding: utf-8 -*-

from base64 import b64decode
from os import listdir, makedirs, walk
from os.path import exists, getsize, islink, join
from random import Random
from tempfile import TemporaryDirectory
from typing import Dict, List
from unittest import TestCase, skipUnless
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from backend.base.archives import (ArchiveError, ArchiveToolMissing,
                                   extract_archive, is_archive_tool_installed,
                                   is_rar_intact, list_archive,
                                   read_from_archive)
from backend.base.definitions import Constants

# Both contain ComicInfo.xml, 'Page [01].jpg', '-dash.jpg', 'sub/é.jpg' and
# a symlink named 'link' to /etc/passwd
RAR4 = (
    'UmFyIRoHAM+QcwAADQAAAAAAAAD7fnQggC0ALAAAACwAAAADviW5IgAQIVAdMA0ApIEAAE'
    'NvbWljSW5mby54bWw8Q29taWNJbmZvPjxTZXJpZXM+VGVzdDwvU2VyaWVzPjwvQ29taWNJ'
    'bmZvPotNdCCALQAIAAAACAAAAAOqPo+FABAhUB0wDQCkgQAAUGFnZSBbMDFdLmpwZ3BhZ2'
    'Ugb25l8uN0IIApAAQAAAAEAAAAAwDdbpsAECFQHTAJAKSBAAAtZGFzaC5qcGdkYXNomfh0'
    'III0AAYAAAAGAAAAA+nCyaoAECFQHTAUAKSBAABzdWJcw6kuanBnAAHAAukuagBwZ25lc3'
    'RlZETWdCCAJAALAAAACwAAAAMKuR8pABAhUBQwBAD/oQAAbGluay9ldGMvcGFzc3dkhLF0'
    '4IAjAAAAAAAAAAAAAwAAAAAAECFQFDADAO1BAABzdWLEPXsAQAcA'
)
RAR5 = (
    'UmFyIRoHAQAzkrXlCgEFBgAFAQGAgAC+wDQkIwICrAAGrACkgwIA4QteviW5IoAAAQ1Db2'
    '1pY0luZm8ueG1sPENvbWljSW5mbz48U2VyaWVzPlRlc3Q8L1Nlcmllcz48L0NvbWljSW5m'
    'bz78aYC5IwICiAAGiACkgwIA4Qteqj6PhYAAAQ1QYWdlIFswMV0uanBncGFnZSBvbmW+uD'
    'MZHwIChAAGhACkgwIA4QteAN1um4AAAQktZGFzaC5qcGdkYXNoDF3p6SACAoYABoYApIMC'
    'AOELXunCyaqAAAEKc3ViL8OpLmpwZ25lc3RlZO308tYpAgMQAAYL/8MCAOELXgAAAACAAA'
    'EEbGluaw8FAQALL2V0Yy9wYXNzd2Q5XueSFwICAAcA7YMBAOELXgAAAACAAAEDc3ViHXdW'
    'UQMFBAA='
)
RAR_FILES = {
    'ComicInfo.xml': b'<ComicInfo><Series>Test</Series></ComicInfo>',
    'Page [01].jpg': b'page one',
    '-dash.jpg': b'dash',
    'sub/é.jpg': b'nested'
}


class ArchiveTestCase(TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.archive = join(folder.name, '-archive.cbr')
        self.target = join(folder.name, 'a', 'b', 'target')
        makedirs(self.target)

    def extracted(self) -> Dict[str, bytes]:
        result = {}
        for folder, _, files in walk(self.target):
            for file in files:
                path = join(folder, file)
                self.assertFalse(islink(path))
                with open(path, 'rb') as f:
                    result[path[len(self.target) + 1:]] = f.read()
        return result

    def outside(self) -> List[str]:
        return sorted(
            listdir(self.root) + listdir(join(self.root, 'a'))
            + listdir(join(self.root, 'a', 'b'))
        )


class ZipTests(ArchiveTestCase):
    def test_names_can_not_escape(self):
        with ZipFile(self.archive, 'w') as zip:
            for name in (
                '../../evil1.txt', '/evil2.txt', 'a/../../../evil3.txt',
                '..\\..\\evil4.txt', '-rf.txt', '..', './ok.txt'
            ):
                zip.writestr(name, 'a')

        before = self.outside()
        extract_archive(self.archive, self.target)
        self.assertEqual(self.outside(), before)
        self.assertFalse(exists('/evil2.txt'))
        self.assertEqual(set(self.extracted()), {
            'evil1.txt', 'evil2.txt', 'a/evil3.txt',
            'evil4.txt', '-rf.txt', 'ok.txt'
        })

    def test_symlinks_are_skipped(self):
        link = ZipInfo('link')
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        with ZipFile(self.archive, 'w') as zip:
            zip.writestr(link, '/etc')
            zip.writestr('link/passwd', 'a')

        extract_archive(self.archive, self.target)
        self.assertEqual(self.extracted(), {'link/passwd': b'a'})

    def _bomb(self) -> None:
        with ZipFile(self.archive, 'w', ZIP_DEFLATED) as zip:
            zip.writestr('bomb', b'0' * 5_000_000)

    def test_total_size(self):
        self._bomb()
        with (
            patch.object(Constants, 'ARCHIVE_MAX_SIZE', 1_000_000),
            self.assertRaises(ArchiveError)
        ):
            extract_archive(self.archive, self.target)

    def test_ratio(self):
        self._bomb()
        with (
            patch.object(Constants, 'ARCHIVE_RATIO_FREE_SIZE', 1000),
            self.assertRaises(ArchiveError)
        ):
            extract_archive(self.archive, self.target)

        # But a small one is no problem
        extract_archive(self.archive, self.target)

    def test_size_in_header_is_not_trusted(self):
        self._bomb()
        with open(self.archive, 'rb') as f:
            content = f.read()
        with open(self.archive, 'wb') as f:
            f.write(content.replace(
                (5_000_000).to_bytes(4, 'little'), (10).to_bytes(4, 'little')
            ))
        with self.assertRaises(ArchiveError):
            extract_archive(self.archive, self.target)
        self.assertLess(
            sum(
                getsize(join(self.target, f)) for f in listdir(self.target)
            ),
            5_000_000
        )

    def test_entries(self):
        with ZipFile(self.archive, 'w') as zip:
            for i in range(20):
                zip.writestr(str(i), '')
        with (
            patch.object(Constants, 'ARCHIVE_MAX_ENTRIES', 10),
            self.assertRaises(ArchiveError)
        ):
            extract_archive(self.archive, self.target)

    def test_disk_space(self):
        self._bomb()
        with (
            patch.object(Constants, 'ARCHIVE_DISK_RESERVE', 2 ** 62),
            self.assertRaises(ArchiveError)
        ):
            extract_archive(self.archive, self.target)
        self.assertEqual(self.extracted(), {})

    def test_read_is_limited(self):
        self._bomb()
        with self.assertRaises(ArchiveError):
            read_from_archive(self.archive, 'bomb', 1000)
        with self.assertRaises(ArchiveError):
            read_from_archive(self.archive, 'missing')

    def test_other_and_corrupt_files(self):
        # bsdtar would happily read a file on the system with this one
        for content in (
            b'#mtree\n./a type=file contents=/etc/passwd\n',
            b'', b'PK\x03\x04garbage'
        ):
            with open(self.archive, 'wb') as f:
                f.write(content)
            for func in (list_archive, lambda a: extract_archive(a, self.target)):
                with self.subTest(content), self.assertRaises(ArchiveError):
                    func(self.archive)


class RarTests(ArchiveTestCase):
    def write(self, content: str, length: int = -1) -> None:
        with open(self.archive, 'wb') as f:
            data = b64decode(content)
            f.write(data if length < 0 else data[:length])

    def test_missing_tool(self):
        self.write(RAR5)
        with patch('backend.base.archives.which', return_value=None):
            self.assertFalse(is_archive_tool_installed())
            for func in (list_archive, lambda a: extract_archive(a, self.target)):
                with self.assertRaises(ArchiveToolMissing) as e:
                    func(self.archive)
                self.assertIn('libarchive-tools', str(e.exception))

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_rar4_and_rar5(self):
        for version, content in ((4, RAR4), (5, RAR5)):
            with self.subTest(version):
                self.write(content)
                self.assertLessEqual(
                    set(RAR_FILES), set(list_archive(self.archive))
                )
                for name, expected in RAR_FILES.items():
                    self.assertEqual(
                        read_from_archive(self.archive, name), expected
                    )
                extract_archive(self.archive, self.target)
                self.assertEqual(self.extracted(), RAR_FILES)

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_truncated_and_limits(self):
        self.write(RAR5, 150)
        with self.assertRaises(ArchiveError):
            extract_archive(self.archive, self.target)

        self.write(RAR5)
        with (
            patch.object(Constants, 'ARCHIVE_MAX_SIZE', 10),
            self.assertRaises(ArchiveError)
        ):
            extract_archive(self.archive, self.target)
        with self.assertRaises(ArchiveError):
            read_from_archive(self.archive, 'ComicInfo.xml', 5)

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_name_that_is_an_option(self):
        self.write(RAR5)
        with self.assertRaises(ArchiveError):
            read_from_archive(self.archive, '--use-compress-program=id')


@skipUnless(is_archive_tool_installed(), 'bsdtar is needed')
class checking_rar_files(ArchiveTestCase):
    def is_intact(self, content: bytes) -> bool:
        with open(self.archive, 'wb') as f:
            f.write(content)
        with patch.object(Constants, 'ARCHIVE_LIST_TIMEOUT', 10.0):
            return is_rar_intact(self.archive)

    def test_intact(self):
        for rar in (RAR4, RAR5):
            self.assertTrue(self.is_intact(b64decode(rar)))

    def test_damaged(self):
        "At any position, while the tool itself often doesn't notice it"
        for rar in (RAR4, RAR5):
            good = b64decode(rar)
            self.assertFalse(
                self.is_intact(good.replace(b'page one', b'page 0ne'))
            )
            # The size of the end of archive block
            for size in range(0, len(good) - 7, 9):
                self.assertFalse(self.is_intact(good[:size]), size)

    def test_garbage(self):
        good = b64decode(RAR5)
        random = Random(1)
        for start in (b'Rar!\x1A\x07\x00', b'Rar!\x1A\x07\x01\x00'):
            for _ in range(20):
                self.assertFalse(self.is_intact(start + random.randbytes(300)))
        self.assertFalse(self.is_intact(good[:8] + b'\xff' * 50))
        self.assertFalse(self.is_intact(b'PK\x03\x04' + b'0' * 50))
