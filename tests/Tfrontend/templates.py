# -*- coding: utf-8 -*-

"The Content-Security-Policy blocks all of these, so they'd silently not work"

from base64 import b64encode
from hashlib import sha384
from pathlib import Path
from re import IGNORECASE, compile
from unittest import TestCase

FRONTEND = Path(__file__).parents[2] / 'frontend'
VENDOR = FRONTEND / 'static' / 'js' / 'vendor'


class ContentSecurityPolicyTests(TestCase):
    def check(self, files, *patterns: str) -> None:
        files = list(files)
        self.assertTrue(files)
        for file in files:
            content = file.read_text('utf-8')
            for pattern in patterns:
                with self.subTest(file=file.name, pattern=pattern):
                    self.assertIsNone(
                        compile(pattern, IGNORECASE).search(content)
                    )

    def test_templates(self):
        self.check(
            (FRONTEND / 'templates').glob('*.html'),
            r'<script(?![^>]*\bsrc=)', r'<style', r'\sstyle=', r'\son\w+=',
            r'javascript:', r'\|\s*safe', r'<(script|link|img)[^>]+https?://'
        )

    def test_scripts(self):
        self.check(
            (FRONTEND / 'static' / 'js').glob('*.js'),
            r"['\"]javascript:\w", r'\beval\(', r'new Function\(',
            r'<[^>]+\sstyle=', r'<[^>]+\son\w+='
        )

    def test_stylesheets(self):
        self.check(
            (FRONTEND / 'static' / 'css').glob('*.css'),
            r'@import', r'url\(["\']?(https?:)?//'
        )

    def test_vendored_socketio(self):
        "The hash as published by Socket.IO for 4.7.5"
        content = (VENDOR / 'socket.io-4.7.5.min.js').read_bytes()
        self.assertEqual(
            b64encode(sha384(content).digest()).decode(),
            '2huaZvOR9iDzHqslqwpR87isEmrfxqyWOF7hr7BY6KG0'
            '+hVKLoEXMPUJw3ynWuhO'
        )
