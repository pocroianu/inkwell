# -*- coding: utf-8 -*-

import unittest
from contextlib import closing
from os import listdir, makedirs, remove
from os.path import join
from sqlite3 import connect
from tempfile import TemporaryDirectory
from typing import Dict, Union
from unittest.mock import patch

from flask import g

from backend.base.custom_exceptions import DatabaseTooNew, InvalidDatabaseFile
from backend.base.definitions import Constants
from backend.implementations.blocklist import blocklist_contains
from backend.internals.db import (DB_SCHEMA, DBConnection,
                                  DBConnectionManager, get_db, set_db_location,
                                  setup_db)
from backend.internals.db_backup_import import validate_db_file
from backend.internals.db_migration import DatabaseMigrationHandler
from backend.internals.settings import Settings
from tests.Tbackend.environment import EnvironmentTestCase

NEW_COLUMNS = {
    'download_queue': (
        'issue_id', 'external_id', 'torrent_name', 'torrent_file',
        'was_in_client', 'files_copied'
    ),
    'indexer_clients': ('skip_vip', 'min_search_interval')
}


class adding_torrent_file_support(EnvironmentTestCase):
    def get_columns(self, table: str) -> list:
        return [
            c['name']
            for c in get_db().execute(f"PRAGMA table_info({table});")
        ]

    def test_migration(self):
        self.add_indexer('http://indexer.example')
        new = {t: self.get_columns(t) for t in NEW_COLUMNS}
        for table, columns in NEW_COLUMNS.items():
            for column in columns:
                get_db().execute(f"ALTER TABLE {table} DROP COLUMN {column};")
        get_db().execute("""
            INSERT INTO download_queue(
                volume_id, client_type, download_link, covered_issues,
                force_original_name, source_type, source_name
            ) VALUES (1, 'torrent', 'magnet:?xt=x', '1.0', 0, 'Torrent', 'x');
        """)

        migrate = DatabaseMigrationHandler.inkwell_handlers[1]
        migrate()
        # Tables were made with the columns already
        migrate()

        self.assertEqual({t: self.get_columns(t) for t in NEW_COLUMNS}, new)
        row = get_db().execute("SELECT * FROM download_queue;").fetchone()
        self.assertEqual(row['download_link'], 'magnet:?xt=x')
        self.assertIsNone(row['torrent_file'])
        self.assertFalse(row['was_in_client'])
        row = get_db().execute(
            "SELECT * FROM indexer_clients WHERE id = 10;"
        ).fetchone()
        self.assertIs(row['skip_vip'], False)
        self.assertEqual(row['min_search_interval'], 0)

    def test_removing_api_keys(self):
        secret = 'http://indexer.example/dl?apikey=secret&id='
        cursor = get_db()
        cursor.executemany("""
            INSERT INTO download_queue(
                volume_id, client_type, download_link, torrent_file,
                source_type, source_name
            ) VALUES (1, ?, ?, ?, 'x', 'x');
            """,
            (
                ('torrent', secret + '1', b'x'),
                ('torrent', 'magnet:?xt=x', None),
                # Still has to be downloaded
                ('usenet', secret + '2', None)
            )
        )
        cursor.executemany("""
            INSERT INTO blocklist(
                web_link, download_link, download_service, reason, added_at
            ) VALUES (?, ?, ?, 1, 1);
            """,
            (
                ('http://a.example', secret + '1', 'Torrent'),
                (secret + '3', None, None),
                (secret + '3', None, None),
                ('http://b.example', 'http://c.example/x?a=b', 'GetComics'),
                ('http://d.example', None, None)
            )
        )

        for _ in range(2):
            DatabaseMigrationHandler.inkwell_handlers[2]()

        links = [row[0] for row in cursor.execute(
            "SELECT download_link FROM download_queue ORDER BY id;"
        ).fetchall()]
        self.assertNotIn('secret', links[0])
        self.assertEqual(links[1:], ['magnet:?xt=x', secret + '2'])

        blocklist = cursor.execute("SELECT * FROM blocklist;").fetchalldict()
        self.assertEqual(len(blocklist), 4)
        self.assertNotIn('secret', str(blocklist))
        for link in (
            secret + '1', secret + '3', 'http://c.example/x?a=b',
            'http://d.example'
        ):
            self.assertTrue(blocklist_contains(link), link)
        self.assertFalse(blocklist_contains(secret + '2'))


class database_versions(EnvironmentTestCase):
    "Migrations of Kapowarr and of Inkwell have separate versions"

    def setUp(self) -> None:
        super().setUp()
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db_folder = join(temp.name, 'db')
        makedirs(self.db_folder)
        return

    def make_db(
        self,
        version: Union[int, None],
        inkwell_version: Union[int, None] = None,
        name: str = Constants.DB_LEGACY_NAME
    ) -> str:
        "Make a database how Kapowarr 1.3.2 (51) and later (53) have it"
        db_file = join(self.db_folder, name)
        with closing(connect(db_file)) as db:
            db.executescript(DB_SCHEMA)
            db.executescript("""
                ALTER TABLE external_download_clients DROP COLUMN category;
                ALTER TABLE indexer_clients DROP COLUMN skip_vip;
                ALTER TABLE indexer_clients DROP COLUMN min_search_interval;
            """)
            for column in NEW_COLUMNS['download_queue']:
                db.execute(f"ALTER TABLE download_queue DROP COLUMN {column};")
            if version is not None and version < 53:
                db.execute("ALTER TABLE issues DROP COLUMN site_url;")
                for column in ('api_path', 'api_key', 'categories'):
                    db.execute(
                        f"ALTER TABLE indexer_clients DROP COLUMN {column};"
                    )
            db.executemany(
                "INSERT INTO config(key, value) VALUES (?, ?);",
                [
                    (key, value)
                    for key, value in (
                        ('database_version', version),
                        ('inkwell_database_version', inkwell_version),
                        ('download_folder', '/app/temp_downloads'),
                        # Not possible to connect to, but that shouldn't matter
                        ('proxy_type', 'http'),
                        ('proxy_host', '127.0.0.1'),
                        ('proxy_port', 9)
                    )
                    if value is not None
                ]
            )
            db.executescript("""
                INSERT INTO external_download_clients(
                    id, download_type, client_type, title, base_url
                ) VALUES (1, 2, 'qBittorrent', 'Client', 'http://client');
                INSERT INTO remote_mappings(
                    external_download_client_id, remote_path, local_path
                ) VALUES
                    (1, '/app/D:\\Torrents\\Comics/', '/downloads/'),
                    (1, '/data/torrents/', '/app/temp_downloads/');
            """)
            db.commit()
        return db_file

    def start(self) -> Dict[str, int]:
        "Start with the database folder and get the resulting versions"
        DBConnectionManager.close_connection_of_thread()
        set_db_location(self.db_folder)
        # Only when it's created, the default settings are inserted
        g.pop('cursors', None)
        with patch(
            'backend.internals.settings.Settings',
            side_effect=self.recreate_settings
        ):
            setup_db()
        return dict(get_db().execute("""
            SELECT key, value FROM config
            WHERE key LIKE '%database_version';
        """).fetchall())

    def recreate_settings(self) -> Settings:
        self.settings._insert_missing_settings()
        self.settings.clear_cache()
        return self.settings

    def test_versions(self):
        "Upstream can add its own migration from 53, without a conflict"
        self.assertEqual(DatabaseMigrationHandler.latest_db_version(), 53)
        self.assertEqual(self.start(), {
            'database_version': 53,
            'inkwell_database_version':
                DatabaseMigrationHandler.latest_inkwell_db_version()
        })

    def test_default_download_folder(self):
        self.assertTrue(
            Settings().get_default_value('download_folder').endswith('/')
        )
        self.start()
        self.assertTrue(self.settings.sv.download_folder.endswith('/'))

    def test_adopting(self):
        for version in (51, 53):
            with self.subTest(version=version):
                legacy_file = self.make_db(version)
                with open(legacy_file, 'rb') as f:
                    before = f.read()

                expected = {
                    'database_version': 53,
                    'inkwell_database_version':
                        DatabaseMigrationHandler.latest_inkwell_db_version()
                }
                self.assertEqual(self.start(), expected)
                self.assertEqual(
                    self.settings.sv.download_folder, '/app/temp_downloads/'
                )
                self.assertEqual(get_db().execute(
                    "SELECT category FROM external_download_clients;"
                ).exists(), 'kapowarr')
                self.assertEqual([row[0] for row in get_db().execute(
                    "SELECT remote_path FROM remote_mappings ORDER BY id;"
                ).fetchall()], ['D:\\Torrents\\Comics\\', '/data/torrents/'])
                get_db().execute(
                    "SELECT torrent_file, issue_id FROM download_queue;"
                )
                # Nothing to do the second time
                self.assertEqual(self.start(), expected)

                with open(legacy_file, 'rb') as f:
                    self.assertEqual(f.read(), before)
                DBConnectionManager.close_connection_of_thread()
                for name in listdir(self.db_folder):
                    remove(join(self.db_folder, name))

    def test_refusing_newer_version(self):
        latest = DatabaseMigrationHandler.latest_inkwell_db_version()
        for version, inkwell_version, name, text in (
            (54, None, Constants.DB_LEGACY_NAME, 'Kapowarr database version 54'),
            (54, latest, Constants.DB_NAME, 'Kapowarr database version 54'),
            (53, latest + 1, Constants.DB_NAME,
                f'Inkwell database version {latest + 1}')
        ):
            with self.subTest(version=version, name=name):
                db_file = self.make_db(version, inkwell_version, name)
                with open(db_file, 'rb') as f:
                    before = f.read()

                old_file = DBConnection.default_file
                with self.assertRaisesRegex(DatabaseTooNew, text):
                    set_db_location(self.db_folder)
                self.assertEqual(DBConnection.default_file, old_file)
                self.assertEqual(listdir(self.db_folder), [name])
                with open(db_file, 'rb') as f:
                    self.assertEqual(f.read(), before)

                with self.assertRaises(InvalidDatabaseFile):
                    validate_db_file(db_file)
                remove(db_file)


if __name__ == '__main__':
    unittest.main()
