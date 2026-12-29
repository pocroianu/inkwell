# -*- coding: utf-8 -*-

import unittest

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
        self.assertEqual(DatabaseMigrationHandler.latest_db_version(), 55)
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


if __name__ == '__main__':
    unittest.main()
