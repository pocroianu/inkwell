# -*- coding: utf-8 -*-

from os import listdir
from os.path import join
from sqlite3 import connect
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.base.definitions import Constants
from backend.internals.db import adopt_legacy_db


class adopting_kapowarr_db(TestCase):
    def setUp(self) -> None:
        self.dir = TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.legacy = join(self.dir.name, Constants.DB_LEGACY_NAME)
        self.target = join(self.dir.name, Constants.DB_NAME)

    def test_copies_unmerged_wal_and_keeps_original(self):
        source = connect(self.legacy)
        self.addCleanup(source.close)
        source.execute("PRAGMA journal_mode = WAL;")
        source.execute("CREATE TABLE config(key, value);")
        source.execute("INSERT INTO config VALUES ('a', 'b');")
        source.commit()

        self.assertTrue(adopt_legacy_db(self.target))
        target = connect(self.target)
        self.addCleanup(target.close)
        self.assertEqual(
            target.execute("SELECT value FROM config;").fetchone(), ('b',)
        )
        self.assertIn(Constants.DB_LEGACY_NAME, listdir(self.dir.name))

        # Second start doesn't overwrite
        self.assertFalse(adopt_legacy_db(self.target))

    def test_fresh_install(self):
        self.assertFalse(adopt_legacy_db(self.target))
        self.assertEqual(listdir(self.dir.name), [])
