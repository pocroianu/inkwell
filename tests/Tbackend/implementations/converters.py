# -*- coding: utf-8 -*-

from base64 import b64decode
from os import listdir, mkdir, stat
from os.path import join
from unittest import skipUnless
from zipfile import ZipFile

from backend.base.archives import is_archive_tool_installed
from backend.base.definitions import FileDate
from backend.implementations.converters import (ConvertersManager, cbr_to_cbz,
                                                zip_to_cbz)
from backend.implementations.file_processing import mass_set_file_date
from backend.internals.db import get_db
from backend.internals.settings import Settings

from ..app_case import AppTestCase
from ..base.archives import RAR5, RAR_FILES
from ..library_env import comic


class LibraryTestCase(AppTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.volume_folder = join(self.folder, 'library', 'A')
        mkdir(join(self.folder, 'library'))
        mkdir(self.volume_folder)
        context = self.app.app_context()
        context.push()
        self.addCleanup(context.pop)

        cursor = get_db()
        cursor.execute(
            "INSERT INTO root_folders(id, folder) VALUES (1, ?);",
            (join(self.folder, 'library'),)
        )
        cursor.execute("""
            INSERT INTO volumes(id, comicvine_id, title, root_folder, folder)
            VALUES (1, 1, 'A', 1, ?);
            """, (self.volume_folder,)
        )
        cursor.execute("""
            INSERT INTO issues(
                id, volume_id, comicvine_id, issue_number,
                calculated_issue_number, date
            ) VALUES (1, 1, 1, '1', 1.0, '2000-01-01');
        """)

    def add_file(self, filename: str, content: bytes) -> str:
        filepath = join(self.volume_folder, filename)
        with open(filepath, 'wb') as f:
            f.write(content)
        cursor = get_db()
        cursor.execute(
            "INSERT INTO files(filepath, size) VALUES (?, 1);", (filepath,)
        )
        cursor.execute(
            "INSERT INTO issues_files(file_id, issue_id) VALUES (?, 1);",
            (cursor.lastrowid,)
        )
        cursor.connection.commit()
        return filepath


class ConverterTests(LibraryTestCase):
    def test_file_is_kept_when_extracting_fails(self):
        # Also when the tool is missing, then the error is just different
        for name, content in (
            ('corrupt.cbr', b64decode(RAR5)[:150]),
            ('nonsense.cbr', b'nonsense')
        ):
            file = self.add_file(name, content)
            with self.assertLogs('Inkwell', 'ERROR'):
                self.assertEqual(cbr_to_cbz(file), [file])
            with open(file, 'rb') as f:
                self.assertEqual(f.read(), content)
        self.assertEqual(
            sorted(listdir(self.volume_folder)), ['corrupt.cbr', 'nonsense.cbr']
        )

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_cbr_to_cbz(self):
        file = self.add_file("A 001.cbr", b64decode(RAR5))
        result = cbr_to_cbz(file)
        self.assertEqual(result, [join(self.volume_folder, 'A 001.cbz')])
        self.assertEqual(listdir(self.volume_folder), ['A 001.cbz'])
        with ZipFile(result[0]) as zip:
            files = {
                n: zip.read(n) for n in zip.namelist() if not n.endswith('/')
            }
        self.assertEqual(files, RAR_FILES)

    def test_no_conversion_to_rar(self):
        formats = ConvertersManager.get_available_formats()
        self.assertFalse(formats & {'rar', 'cbr'})
        self.assertIn('cbz', formats)


    def test_existing_file_is_not_replaced(self):
        file = join(self.volume_folder, 'A.zip')
        for index, target in enumerate((
            'A.cbz', 'A (1).cbz', 'A (2).cbz'
        )):
            with open(file, 'wb') as f:
                f.write(comic(index + 1))
            result = zip_to_cbz(file)
            self.assertEqual(result, [join(self.volume_folder, target)])
            with open(result[0], 'rb') as f:
                self.assertEqual(f.read(), comic(index + 1))

    @skipUnless(is_archive_tool_installed(), 'bsdtar is not installed')
    def test_existing_file_is_not_replaced_by_rar(self):
        for name in ('A.cbz', 'A.zip'):
            self.add_file(name, b'other file')
        file = self.add_file('A.cbr', b64decode(RAR5))
        self.assertEqual(
            cbr_to_cbz(file), [join(self.volume_folder, 'A (1).cbz')]
        )
        self.assertEqual(
            sorted(listdir(self.volume_folder)),
            ['A (1).cbz', 'A.cbz', 'A.zip']
        )
        for name in ('A.cbz', 'A.zip'):
            with open(join(self.volume_folder, name), 'rb') as f:
                self.assertEqual(f.read(), b'other file')


class FileDateTests(LibraryTestCase):
    def test_filename_with_quote(self):
        "The filename used to be inserted in the query"
        target = self.add_file("A's 001.cbz", b'')
        other = self.add_file("other') OR ('1'='1.cbz", b'')
        before = stat(target).st_mtime, stat(other).st_mtime
        Settings().update({'change_file_date': FileDate.ISSUE_RELEASE_DATE})

        mass_set_file_date(1, filepath_filter=[other])
        self.assertEqual(stat(target).st_mtime, before[0])
        self.assertNotEqual(stat(other).st_mtime, before[1])

        mass_set_file_date(1, filepath_filter=[target])
        self.assertNotEqual(stat(target).st_mtime, before[0])
