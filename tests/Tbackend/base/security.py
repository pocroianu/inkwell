# -*- coding: utf-8 -*-

from os import environ
from unittest import TestCase
from unittest.mock import patch

from backend.base.security import (LoginRateLimiter, create_device_token,
                                   get_client_ip, get_device_id,
                                   get_security_headers, is_origin_allowed,
                                   is_web_url, sanitize_html)

PROXY = {'INKWELL_TRUSTED_PROXIES': '192.0.2.1, 198.51.100.0/24'}


class ClientIPTests(TestCase):
    def ip(self, remote: str, forwarded: str) -> str:
        return get_client_ip({
            'REMOTE_ADDR': remote, 'HTTP_X_FORWARDED_FOR': forwarded
        })

    @patch.dict(environ, {'INKWELL_TRUSTED_PROXIES': ''})
    def test_header_ignored_by_default(self):
        self.assertEqual(self.ip('192.0.2.1', '203.0.113.5'), '192.0.2.1')

    @patch.dict(environ, PROXY)
    def test_trusted_proxies(self):
        cases = (
            ('192.0.2.1', '203.0.113.5', '203.0.113.5'),
            ('::ffff:192.0.2.1', '203.0.113.5', '203.0.113.5'),
            # Client made up the first one
            ('192.0.2.1', '1.1.1.1, 203.0.113.5', '203.0.113.5'),
            # Multiple proxies
            ('192.0.2.1', '1.1.1.1, 203.0.113.5, 198.51.100.7', '203.0.113.5'),
            # Not a proxy
            ('203.0.113.9', '203.0.113.5', '203.0.113.9'),
            ('192.0.2.1', 'nonsense', '192.0.2.1'),
            ('192.0.2.1', '', '192.0.2.1')
        )
        for remote, forwarded, expected in cases:
            with self.subTest(remote=remote, forwarded=forwarded):
                self.assertEqual(self.ip(remote, forwarded), expected)

    @patch.dict(environ, {'INKWELL_TRUSTED_PROXIES': 'nonsense'})
    def test_invalid_value_trusts_nothing(self):
        with self.assertLogs('Inkwell', 'ERROR'):
            self.assertEqual(self.ip('192.0.2.1', '203.0.113.5'), '192.0.2.1')


class OriginTests(TestCase):
    @patch.dict(environ, {
        **PROXY, 'INKWELL_ALLOWED_ORIGINS': 'https://other.example/'
    })
    def test_origins(self):
        direct = {
            'REMOTE_ADDR': '203.0.113.9', 'HTTP_HOST': 'comics.example:5656',
            'HTTP_X_FORWARDED_HOST': 'evil.example'
        }
        proxied = {
            'REMOTE_ADDR': '192.0.2.1', 'HTTP_HOST': 'inkwell:5656',
            'HTTP_X_FORWARDED_HOST': 'comics.example'
        }
        for origin, wsgi_environ, expected in (
            (None, direct, True),
            ('http://comics.example:5656', direct, True),
            ('http://comics.example', direct, False),
            ('http://evil.example', direct, False),
            ('https://other.example', direct, True),
            ('null', direct, False),
            ('file://', direct, False),
            ('https://comics.example', proxied, True),
            ('https://evil.example', proxied, False)
        ):
            with self.subTest(origin=origin):
                self.assertEqual(
                    is_origin_allowed(origin, wsgi_environ), expected
                )


class HeaderTests(TestCase):
    @patch.dict(environ, {'INKWELL_FRAME_ANCESTORS': ''})
    def test_default(self):
        headers = get_security_headers()
        csp = headers['Content-Security-Policy']
        self.assertIn("default-src 'self'", csp)
        self.assertIn("frame-ancestors 'self'", csp)
        self.assertNotIn('unsafe', csp)
        self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
        self.assertEqual(headers['X-Frame-Options'], 'SAMEORIGIN')
        self.assertIn('Referrer-Policy', headers)

    @patch.dict(environ, {
        'INKWELL_FRAME_ANCESTORS': "'self' https://dash.example ;script-src;"
    })
    def test_frame_ancestors(self):
        headers = get_security_headers()
        self.assertTrue(headers['Content-Security-Policy'].endswith(
            "frame-ancestors 'self' https://dash.example"
        ))
        self.assertNotIn('X-Frame-Options', headers)


class RateLimiterTests(TestCase):
    def test_limit_window_and_clear(self):
        limiter = LoginRateLimiter(max_attempts=3, window=60, slowdown=20)
        with patch('backend.base.security.monotonic') as now:
            now.return_value = 1000.0
            for _ in range(3):
                self.assertEqual(limiter.register_attempt('192.0.2.1'), 0)
            self.assertEqual(limiter.register_attempt('192.0.2.1'), 20)
            self.assertEqual(limiter.register_attempt('192.0.2.2'), 0)

            # Slowed down instead of locked out
            now.return_value = 1020.0
            self.assertEqual(limiter.register_attempt('192.0.2.1'), 0)
            self.assertEqual(limiter.register_attempt('192.0.2.1'), 20)

            now.return_value = 1081.0
            self.assertEqual(limiter.register_attempt('192.0.2.1'), 0)

            limiter.clear('192.0.2.1')
            for _ in range(3):
                self.assertEqual(limiter.register_attempt('192.0.2.1'), 0)

    def test_same_address(self):
        "Everyone can have the same address, for example behind a proxy"
        limiter = LoginRateLimiter(max_attempts=3)
        for _ in range(10):
            limiter.register_attempt('192.0.2.1', 'admin')
            limiter.register_attempt('192.0.2.1', 'owner', 'other device')
        self.assertGreater(limiter.register_attempt('192.0.2.1', 'admin'), 0)
        self.assertEqual(limiter.register_attempt('192.0.2.1', 'owner'), 0)
        self.assertEqual(
            limiter.register_attempt('192.0.2.1', 'admin', 'device'), 0
        )

    def test_brute_force_from_many_addresses(self):
        limiter = LoginRateLimiter()
        with patch('backend.base.security.monotonic') as now:
            allowed = 0
            for second in range(300):
                now.return_value = 1000.0 + second
                allowed += sum(
                    not limiter.register_attempt(f'192.0.2.{i}', f'{second}')
                    for i in range(20)
                )
            self.assertLessEqual(allowed, 400)
            # Never locked out for long
            self.assertLessEqual(limiter.register_attempt('198.51.100.1'), 1)

    def test_new_address_during_attack(self):
        """An attack from some addresses doesn't use up all attempts"""
        limiter = LoginRateLimiter()
        with patch('backend.base.security.monotonic') as now:
            for tick in range(600):
                now.return_value = 1000.0 + tick / 10
                for i in range(12):
                    limiter.register_attempt(f'192.0.2.{i}', f'{tick}-{i}')
                if tick in (300, 310, 320):
                    # Typed wrong a few times
                    self.assertEqual(
                        limiter.register_attempt('198.51.100.1', 'owner'), 0
                    )
            self.assertLessEqual(
                sum(map(len, limiter._address_attempts.values())), 63
            )

    def test_attack_from_huge_amount_of_addresses(self):
        limiter = LoginRateLimiter()
        with patch('backend.base.security.monotonic') as now:
            allowed = 0
            for second in range(100):
                for part in range(10):
                    now.return_value = 1000.0 + second + part / 10
                    allowed += sum(
                        not limiter.register_attempt(f'2001:db8:{second}:{i}::')
                        for i in range(part * 50, part * 50 + 50)
                    )
        self.assertLessEqual(allowed, 100 + 5 * 100)
        self.assertLessEqual(len(limiter._address_attempts), 1024)

    def test_device_token(self):
        token = create_device_token('hash')
        self.assertEqual(get_device_id(token, 'hash'), token.split('.')[0])
        for wrong in (None, '', '.', 'é.é', token[:-1], 'a' + token):
            self.assertIsNone(get_device_id(wrong, 'hash'))
        self.assertIsNone(get_device_id(token, 'other hash'))

    def test_memory_is_bounded(self):
        limiter = LoginRateLimiter(max_clients=10)
        for i in range(200):
            limiter.register_attempt(f'192.0.2.{i}')
        self.assertEqual(len(limiter._attempts), 10)

    def test_ipv6_network_is_one_client(self):
        limiter = LoginRateLimiter(max_attempts=1)
        self.assertEqual(limiter.register_attempt('2001:db8::1'), 0)
        self.assertGreater(limiter.register_attempt('2001:db8::2'), 0)
        self.assertEqual(limiter.register_attempt('2001:db8:0:1::1'), 0)


class SanitizeTests(TestCase):
    def test_harmful_html_is_removed(self):
        for html in (
            '<script>alert(1)</script>',
            '<img src=x onerror=alert(1)>',
            '<p onclick="alert(1)">a</p>',
            '<svg><script>alert(1)</script></svg>',
            '<iframe srcdoc="<script>alert(1)</script>"></iframe>',
            '<a href="javascript:alert(1)">a</a>',
            '<a href=" java\nscript:alert(1)">a</a>',
            '<a href="data:text/html,alert(1)">a</a>',
            '<!--><img src=x onerror=alert(1)>-->',
            '<![CDATA[<img src=x onerror=alert(1)>]]>',
            '<style>*{background:url(//alert)}</style>',
            '<p style="background:url(//alert)">a</p>',
            '<noscript><p title="</noscript><img src=x onerror=alert(1)>">'
        ):
            with self.subTest(html):
                self.assertNotIn('alert', sanitize_html(html).replace(
                    '&lt;img src=x onerror=alert(1)&gt;', ''
                ))

    def test_markup_is_kept(self):
        self.assertEqual(
            sanitize_html('<p>A <b>bold</b> &amp; <i>b</i><br/></p>'),
            '<p>A <b>bold</b> &amp; <i>b</i><br/></p>'
        )
        link = sanitize_html('<a class="x" href="https://example.com/">a</a>')
        self.assertIn('href="https://example.com/"', link)
        self.assertIn('noopener', link)
        self.assertNotIn('class', link)

    def test_web_url(self):
        self.assertTrue(is_web_url('https://example.com/a'))
        for url in (
            'javascript:alert(1)', 'file:///etc/passwd', '//example.com',
            'ftp://example.com', 'https://', 'http://exa mple.com', None, 1
        ):
            self.assertFalse(is_web_url(url), url)
