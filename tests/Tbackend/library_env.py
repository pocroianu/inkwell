"""
A temporary library, with a database and folders, to run tests against.
"""

from io import BytesIO
from os import makedirs, walk
from os.path import dirname, join, relpath
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, Sequence, Union
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from flask import Flask

from backend.base.definitions import SpecialVersion
from backend.base.helpers import Singleton
from backend.implementations.root_folders import RootFolders
from backend.implementations.volumes import Issue
from backend.internals.db import (DB_SCHEMA, DBConnection, close_db, commit,
                                  get_db, setup_db_adapters_and_converters)
from backend.internals.settings import Settings
from backend.internals.status import StatusHandlers


def comic(pages: int = 10, filler: str = '') -> bytes:
    "The content of a cbz file"
    result = BytesIO()
    with ZipFile(result, 'w') as zip:
        for page in range(pages):
            # Without the current time, so that it's always the same
            zip.writestr(ZipInfo(f'page{page:03}.jpg'), f'{filler}{page}')
    return result.getvalue()


class LibraryTestCase(TestCase):
    def setUp(self) -> None:
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.dir = temp_dir.name
        self.root = self.make_folder('library')
        self.downloads = self.make_folder('downloads')

        for target, value in (
            ('backend.internals.server.WebSocket.emit', None),
            ('backend.base.helpers.Session.request', AssertionError('network')),
            ('requests.sessions.Session.request', AssertionError('network'))
        ):
            patcher = patch(target, side_effect=value, return_value=None)
            patcher.start()
            self.addCleanup(patcher.stop)

        instances = dict(Singleton._instances)
        Singleton._instances.clear()
        self.addCleanup(Singleton._instances.update, instances)
        self.addCleanup(Singleton._instances.clear)

        old_file = DBConnection.default_file
        DBConnection.default_file = join(self.dir, 'test.db')
        self.addCleanup(setattr, DBConnection, 'default_file', old_file)

        context = Flask(__name__).app_context()
        context.push()
        self.addCleanup(context.pop)
        self.addCleanup(close_db)

        setup_db_adapters_and_converters()
        get_db().executescript(DB_SCHEMA)
        self.clear_caches()
        self.addCleanup(self.clear_caches)
        self.settings(download_folder=self.downloads)
        self.root_id = RootFolders().add(self.root).id
        commit()

    def clear_caches(self) -> None:
        Settings.get_settings.cache_clear()
        Settings.get_public_settings.cache_clear()
        RootFolders._RootFolders__get_folder_mapping.cache_clear()
        Issue.from_volume_and_calc_number.cache_clear()
        for handler in StatusHandlers.handlers.values():
            handler.clear()

    def settings(self, **values: Any) -> None:
        "Set settings without the validation"
        Settings()
        get_db().executemany(
            "UPDATE config SET value = ? WHERE key = ?;",
            [(v, k) for k, v in values.items()]
        )
        commit()
        Settings().clear_cache()

    def make_folder(self, *path: str) -> str:
        folder = join(self.dir, *path)
        makedirs(folder, exist_ok=True)
        return folder

    def write(self, path: str, content: Union[bytes, None] = None) -> str:
        makedirs(dirname(path), exist_ok=True)
        with open(path, 'wb') as f:
            f.write(comic() if content is None else content)
        return path

    def add_volume(
        self,
        title: str,
        year: Union[int, None],
        numbers: Sequence[Any],
        monitored: Union[Sequence[Any], None] = None,
        folder: Union[str, None] = None,
        special_version: SpecialVersion = SpecialVersion.NORMAL,
        **issue_values: Any
    ) -> int:
        """Add a volume. Issue numbers are given as they are on ComicVine. The
        CV ID is 1000 * volume ID, and those of the issues follow after it."""
        from backend.base.file_extraction import extract_issue_number
        from backend.base.helpers import force_range

        cursor = get_db()
        volume_id = cursor.execute("""
            INSERT INTO volumes(
                comicvine_id, title, year, publisher, volume_number, monitored,
                root_folder, folder, special_version
            ) VALUES (0, ?, ?, 'Publisher', 1, 1, ?, ?, ?);
            """,
            (
                title, year, self.root_id,
                join(self.root, folder or f'Volume {title}'.replace('/', '')),
                special_version
            )
        ).lastrowid
        cursor.execute(
            "UPDATE volumes SET comicvine_id = 1000 * id WHERE id = ?;",
            (volume_id,)
        )
        for index, number in enumerate(numbers):
            cursor.execute("""
                INSERT INTO issues(
                    volume_id, comicvine_id, issue_number,
                    calculated_issue_number, title, date, description, monitored
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    volume_id, volume_id * 1000 + index + 1, str(number),
                    force_range(extract_issue_number(str(number)))[0],
                    issue_values.get('issue_title'),
                    issue_values.get('date', f'{year}-06-01' if year else None),
                    issue_values.get('description', ''),
                    monitored is None or number in monitored
                )
            )
        commit()
        return volume_id

    def issue_ids(self, volume_id: int) -> Dict[str, int]:
        return dict(get_db().execute(
            "SELECT issue_number, id FROM issues WHERE volume_id = ?;",
            (volume_id,)
        ).fetchall())

    def downloaded(self, volume_id: int) -> List[str]:
        "The issue numbers that have a file"
        return [row[0] for row in get_db().execute("""
            SELECT DISTINCT issue_number
            FROM issues i
            INNER JOIN issues_files if ON i.id = if.issue_id
            WHERE volume_id = ?
            ORDER BY calculated_issue_number;
            """,
            (volume_id,)
        ).fetchall()]

    def tree(self, folder: str) -> List[str]:
        "All files in the folder, including hidden ones"
        return sorted(
            relpath(join(base, f), folder)
            for base, _, files in walk(folder)
            for f in files
        )
