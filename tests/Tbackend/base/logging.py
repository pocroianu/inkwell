# -*- coding: utf-8 -*-

from logging import INFO, LogRecord, makeLogRecord
from unittest import TestCase

from backend.base.logging import (REDACTED, RedactionFormatter,
                                  mask_sensitive_values, redact)


class RedactionTests(TestCase):
    def test_message_is_one_line(self):
        record = makeLogRecord({
            'msg': 'File %s', 'args': ('a\r\n[INFO] fake.cbz',)
        })
        self.assertEqual(
            RedactionFormatter('%(message)s').format(record),
            'File a\\r\\n[INFO] fake.cbz'
        )

    def test_secrets_are_removed(self):
        for text in (
            "GET https://indexer.example/api?t=search&apikey=S3CRET&q=batman",
            "GET https://comicvine.example/api/?api_key=S3CRET",
            "url=https%3A%2F%2Findexer.example%2Fapi%3Fapikey%3DS3CRET%26t%3D1",
            "https://user:S3CRET@proxy.example:8080/path",
            "socks5://user:S3CRET@proxy.example",
            "{'comicvine_api_key': 'S3CRET'}",
            "{'auth_password': 'a\"b,}&S3CRET', 'port': 1}",
            "{'password': \"it's S3CRET\"}",
            '{"api_token": "S3CRET with spaces"}',
            '{\\"api_key\\": \\"S3CRET\\"}',
            "Authorization: Bearer S3CRET",
            "Authorization: Basic S3CRET==",
            "{'Authorization': 'Bearer S3CRET'}",
            "X-Api-Key: S3CRET",
            "https://tracker.example/rss?torrent_pass=S3CRET&id=1",
            "https://tracker.example/S3CRETS3CRETS3CRETS3CRET/announce",
            "https://tracker.example/announce?passkey=S3CRET",
            "https://indexer.example/getnzb/1.nzb&i=1&r=S3CRETS3CRETS3CRET",
            "token='S3CRET'",
            "passwd=S3CRET"
        ):
            with self.subTest(text):
                result = redact(text)
                self.assertNotIn('S3CRET', result)
                self.assertIn(REDACTED, result)

    def test_context_is_kept(self):
        self.assertEqual(
            redact("https://indexer.example/api?apikey=abc&q=batman"),
            f"https://indexer.example/api?apikey={REDACTED}&q=batman"
        )
        for text in (
            "Added volume 5: Batman (2016)",
            "/comics/Batman/Batman 001 (2016).cbz",
            "GET https://comicvine.example/api/volumes?limit=50"
        ):
            self.assertEqual(redact(text), text)

    def test_mask_by_key_name(self):
        self.assertEqual(
            mask_sensitive_values({
                'comicvine_api_key': 'abc', 'auth_password': 'def',
                'proxy_password': '', 'port': 5656
            }),
            {
                'comicvine_api_key': REDACTED, 'auth_password': REDACTED,
                'proxy_password': '', 'port': 5656
            }
        )

    def test_formatter_covers_arguments_and_exceptions(self):
        try:
            raise ValueError("https://example.com/?apikey=S3CRET")
        except ValueError as e:
            exc_info = (type(e), e, e.__traceback__)

        record = LogRecord(
            'test', INFO, '', 0, 'Settings: %s',
            ({'api_key': 'S3CRET'},), exc_info
        )
        self.assertNotIn(
            'S3CRET', RedactionFormatter('%(message)s').format(record)
        )
