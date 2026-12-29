# -*- coding: utf-8 -*-

import unittest

from backend.implementations.blocklist import blocklist_contains
from backend.internals.db import get_db
from backend.internals.db_migration import DatabaseMigrationHandler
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
        self.assertEqual(DatabaseMigrationHandler.latest_db_version(), 56)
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

        migrate = DatabaseMigrationHandler.handlers[54]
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
            DatabaseMigrationHandler.handlers[55]()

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


if __name__ == '__main__':
    unittest.main()
