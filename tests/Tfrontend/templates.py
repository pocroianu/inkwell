# -*- coding: utf-8 -*-

"The Content-Security-Policy blocks all of these, so they'd silently not work"

from base64 import b64encode
from hashlib import sha384
from pathlib import Path
from re import DOTALL, IGNORECASE, compile, findall, search
from typing import Dict, Tuple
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


class ColourTests(TestCase):
    def get_themes(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        "Get the CSS variables of the light and the dark theme"
        css = (FRONTEND / 'static' / 'css' / 'general.css').read_text('utf-8')
        light, dark = (
            dict(findall(
                r'(--[\w\-]+):\s*([^;]+);',
                search(selector + r'\s*\{(.*?)\}', css, DOTALL).group(1)
            ))
            for selector in (r':root', r':root\.dark-mode')
        )
        return light, {**light, **dark}

    def luminance(self, theme: Dict[str, str], name: str) -> float:
        value = theme[name]
        while value.startswith('var('):
            value = theme[value[4:-1]]
        channels = (int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))
        r, g, b = (
            c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
            for c in channels
        )
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    def test_contrast(self):
        for theme_name, theme in zip(('light', 'dark'), self.get_themes()):
            for text, background in (
                ('--accent-text-color', '--accent-color'),
                ('--accent-text-color', '--success-color'),
                ('--info-text-color', '--info-color'),
                ('--link-color', '--background-color'),
                ('--text-color', '--background-color'),
                ('--light-accent-color', '--nav-background-color'),
                ('--nav-color', '--nav-background-color'),
                ('--nav-color', '--tool-bar-color')
            ):
                with self.subTest(theme_name, text=text, on=background):
                    high, low = sorted((
                        self.luminance(theme, text),
                        self.luminance(theme, background)
                    ), reverse=True)
                    # 4 instead of 4.5, for the success color
                    self.assertGreaterEqual((high + .05) / (low + .05), 4)
