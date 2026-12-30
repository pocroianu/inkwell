# -*- coding: utf-8 -*-

import unittest
from asyncio import gather, run
from datetime import datetime, timezone
from email.utils import format_datetime
from threading import Thread
from time import monotonic
from typing import List, Tuple
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import DownloadType, SearchResultData
from backend.features.search_full import auto_search, manual_search
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.indexer_throttle import (_IndexerThrottle,
                                                      indexer_throttle)
from backend.implementations.torrent_file import (get_magnet_infohash,
                                                  public_links)
from tests.Tbackend.environment import EnvironmentTestCase, FakeServer, Reply

SIGNED_URL = 'http://indexer.example/10/download?apikey=k&link=a%2Bb%26c%3D&file=x%20y'


MAGNET = 'magnet:?xt=urn:btih:' + 'a' * 40


def build_item(
    title: str,
    number: int = 1,
    enclosure: str = SIGNED_URL,
    extra: str = '',
    comments: bool = True,
    size: str = '10',
    date: str = 'Tue, 01 Dec 2026 10:00:00 +0000'
) -> str:
    return f"""<item>
        <title>{escape(title)}</title>
        <guid>http://tracker.example/t/{number}</guid>
        {f'<comments>http://tracker.example/t/{number}</comments>'
            if comments else ''}
        <size>{size}</size>
        <pubDate>{date}</pubDate>
        {f'<enclosure url="{escape(enclosure)}" length="{size}" />'
            if enclosure else ''}
        {extra}
    </item>"""


class TorznabTestCase(EnvironmentTestCase):
    skip_vip = False
    interval = 0

    def setUp(self) -> None:
        super().setUp()
        self.items: List[str] = []
        self.reply: Tuple[int, dict] = (200, {})
        self.raw = b''
        self.server = FakeServer(self.respond)
        self.addCleanup(self.server.close)
        self.add_indexer(self.server.url, self.skip_vip, self.interval)
        return

    def respond(self, *_) -> Reply:
        return *self.reply, self.raw or (
            '<?xml version="1.0"?><rss xmlns:torznab='
            '"http://torznab.com/schemas/2015/feed"><channel>'
            + ''.join(self.items)
            + '</channel></rss>'
        ).encode()

    @property
    def queries(self) -> List[str]:
        return [
            parse_qs(urlsplit(r[1]).query)['q'][0]
            for r in self.server.requests
        ]

    def query(self, query: str = 'example') -> List[SearchResultData]:
        async def search():
            indexer = IndexerClients.get_client(10)
            try:
                return (await indexer.search({
                    'query': query, 'page': 1, 'total_available_variations': 1
                })).results
            finally:
                await indexer.shutdown()
        return run(search())

    def get_link(self, **kwargs) -> str:
        indexer_throttle.reset()
        self.items = [build_item('Example Comics #1 (1939)', **kwargs)]
        results = self.query()
        return results[0]['link'] if results else ''


class choosing_link(TorznabTestCase):
    infohash = f'<torznab:attr name="infohash" value="{"A" * 40}" />'

    def test_signed_url_is_kept(self):
        self.assertEqual(self.get_link(), SIGNED_URL)

    def test_file_over_infohash_and_magnet(self):
        magnet = '<torznab:attr name="magneturl" value="magnet:?xt=x" />'
        self.assertEqual(
            self.get_link(extra=self.infohash + magnet), SIGNED_URL
        )
        self.assertEqual(
            self.get_link(
                enclosure='', extra=f'<link>{escape(SIGNED_URL)}</link>'
                + self.infohash
            ),
            SIGNED_URL
        )
        self.assertEqual(
            self.get_link(enclosure='', extra=self.infohash + magnet),
            'magnet:?xt=x'
        )

    def test_infohash_as_last_resort(self):
        for extra in (
            '<prowlarrindexer id="1" type="public">x</prowlarrindexer>',
            '<jackettindexer id="x" /><type>public</type>'
        ):
            link = self.get_link(enclosure='', extra=self.infohash + extra)
        self.assertTrue(link.startswith('magnet:?'))
        self.assertEqual(get_magnet_infohash(link), 'a' * 40)

    def test_infohash_of_private_torrent(self):
        for extra in (
            '<prowlarrindexer id="1" type="private">x</prowlarrindexer>',
            '<prowlarrindexer id="1" type="semi-private">x</prowlarrindexer>',
            '<jackettindexer id="x" /><type>private</type>',
            '<torznab:attr name="minimumseedtime" value="259200" />',
            '<torznab:attr name="minimumratio" value="1.0" />'
        ):
            self.assertEqual(
                self.get_link(enclosure='', extra=self.infohash + extra), ''
            )

    def test_unknown_privacy_is_private(self):
        self.assertEqual(self.get_link(enclosure='', extra=self.infohash), '')

    def test_public_links_are_remembered(self):
        """Magnet links of other torrents can't be used."""
        magnet = f'<torznab:attr name="magneturl" value="{MAGNET}" />'
        for privacy, is_public in (
            ('', False),
            ('<prowlarrindexer type="private">x</prowlarrindexer>', False),
            ('<prowlarrindexer type="public">x</prowlarrindexer>', True),
            ('<prowlarrindexer type="public">x</prowlarrindexer>'
                '<type>private</type>', False)
        ):
            with self.subTest(privacy=privacy):
                link = self.get_link(enclosure='', extra=magnet + privacy)
                self.assertEqual(link, MAGNET)
                self.assertEqual(public_links.contains(10, link), is_public)
                self.assertFalse(public_links.contains(11, link))

                # Automatic searches don't choose something that is refused
                indexer_throttle.reset()
                self.assertEqual(len(auto_search(1, 1)), is_public)

                # Prowlarr redirects to the magnet link
                link = self.get_link(extra=privacy)
                self.assertEqual(public_links.contains(10, link), is_public)

    def test_webpage_is_no_download(self):
        self.assertEqual(
            self.get_link(
                enclosure='', extra='<link>http://tracker.example/t/1</link>'
            ), ''
        )


class limiting_requests(TorznabTestCase):
    def test_identical_queries(self):
        self.query('a')
        self.query('a')
        self.query('b')
        self.assertEqual(self.queries, ['a', 'b'])

    def test_rate_limit(self):
        self.reply = (429, {'Retry-After': '30'})
        self.assertEqual(self.query('a'), [])
        self.assertEqual(self.query('b'), [])
        self.assertEqual(self.queries, ['a'])
        self.assertTrue(indexer_throttle.is_paused(10))
        self.assertFalse(indexer_throttle.is_paused(11))

    def test_limit_in_body(self):
        self.raw = b'<error code="500" description="Limit reached" />'
        self.assertEqual(self.query('a'), [])
        self.assertEqual(self.query('b'), [])
        self.assertEqual(self.queries, ['a'])

    def test_failure_is_not_retried(self):
        self.reply = (503, {})
        self.assertEqual(self.query('a'), [])
        self.assertEqual(self.queries, ['a'])
        # Nor remembered
        self.reply = (200, {})
        self.query('a')
        self.assertEqual(self.queries, ['a', 'a'])

    def test_invalid_response(self):
        self.raw = b'<html>'
        self.assertEqual(self.query('a'), [])

    def test_api_key_is_not_logged(self):
        self.server.close()
        with self.assertLogs('Inkwell', 'DEBUG') as logs:
            with patch(
                'backend.implementations.indexer_clients.torrent.Torznab'
                '.AsyncSession.get', side_effect=TimeoutError('apikey=example')
            ):
                self.query('a')
        self.assertNotIn('apikey=example', '\n'.join(logs.output))

    def test_interval_across_threads(self):
        throttle = _IndexerThrottle()
        moments: List[float] = []

        async def wait():
            async def one():
                self.assertTrue(await throttle.wait_for_turn(1, 0.05))
                moments.append(monotonic())
            await gather(one(), one())

        threads = [Thread(target=lambda: run(wait())) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        moments.sort()
        self.assertEqual(len(moments), 6)
        self.assertGreaterEqual(moments[-1] - moments[0], 0.24)

    def test_paused_while_waiting(self):
        throttle = _IndexerThrottle()

        async def wait():
            await throttle.wait_for_turn(1, 0.05)
            waiting = throttle.wait_for_turn(1, 0.05)
            throttle.pause(1, 10)
            return await waiting

        self.assertFalse(run(wait()))


class searching(TorznabTestCase):
    def test_amount_of_queries(self):
        manual_search(1)
        # Eight for the volume and its issues, one for packs
        self.assertLessEqual(len(self.queries), 9)
        self.assertEqual(self.queries.count('example 1939'), 1)
        self.server.requests.clear()
        indexer_throttle.reset()
        auto_search(1)
        self.assertLessEqual(len(self.queries), 8)
        self.assertNotIn('example 1939', self.queries)

    def test_leechers(self):
        def attributes(**values: str) -> str:
            return ''.join(
                f'<torznab:attr name="{k}" value="{v}" />'
                for k, v in values.items()
            )

        self.items = [
            build_item('Example Comics #1 (1939)', n, extra=extra)
            for n, extra in enumerate((
                attributes(seeders='96', peers='98'), attributes(peers='3'), ''
            ))
        ]
        self.assertEqual(
            {(r['seeders'], r['leechers']) for r in manual_search(1, 1)},
            {(96, 2), (None, 3), (None, None)}
        )

    def test_pack_candidates(self):
        self.items = [
            build_item('Complete Example Chronology 1939', 1),
            build_item('Something Else (2001)', 2),
            build_item('Example Comics #1 (1939)', 3),
            build_item('Example Comics (1939-1940) complete', 4)
        ]
        results = manual_search(1, 1)
        titles = [r['display_title'] for r in results]
        self.assertEqual(titles[0], 'Example Comics #1 (1939)')
        self.assertEqual(
            set(titles[1:3]),
            {'Complete Example Chronology 1939',
             'Example Comics (1939-1940) complete'}
        )
        for result in results:
            is_pack = result['display_title'] in titles[1:3]
            self.assertEqual(result.get('pack_candidate', False), is_pack)
            if is_pack:
                self.assertFalse(result['match'])
                self.assertIn('pack', result['match_issue'] or '')

        indexer_throttle.reset()
        self.assertEqual(
            [r['display_title'] for r in auto_search(1, 1)],
            ['Example Comics #1 (1939)']
        )

    def test_auto_search_ignores_pack_candidates(self):
        self.items = [build_item('Complete Example Chronology 1939')]
        self.assertEqual(auto_search(1, 1), [])
        self.assertEqual(auto_search(1), [])

    def test_different_link_every_time(self):
        """Prowlarr encrypts the link differently for every response."""
        count = iter(range(1000))

        def respond(*_):
            self.items = [build_item(
                'Example Comics #1 (1939)',
                enclosure=f'http://indexer.example/dl?link={next(count)}'
            )]
            return TorznabTestCase.respond(self)

        with patch.object(self, 'respond', respond):
            server = FakeServer(respond)
            self.addCleanup(server.close)
            from backend.internals.db import commit, get_db
            get_db().execute(
                "UPDATE indexer_clients SET url = ?;", (server.url,)
            )
            commit()
            self.assertEqual(len(manual_search(1, 1)), 1)
        self.assertGreater(len(server.requests), 1)

    def test_blocklisted_page(self):
        from backend.base.definitions import BlocklistReason
        from backend.implementations.blocklist import add_to_blocklist

        self.items = [build_item('Example Comics #1 (1939)')]
        self.assertTrue(manual_search(1, 1)[0]['match'])
        add_to_blocklist(
            'http://tracker.example/t/1', 'Example', None, None, None,
            1, None, BlocklistReason.ADDED_BY_USER
        )
        self.assertFalse(manual_search(1, 1)[0]['match'])


class malformed_items(TorznabTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.good = build_item('Example Comics #1 (1939)')
        return

    def discover(self) -> List[SearchResultData]:
        async def discover():
            indexer = IndexerClients.get_client(10)
            try:
                return await indexer.discover(datetime(2020, 1, 1))
            finally:
                await indexer.shutdown()
        indexer_throttle.reset()
        return run(discover())

    def test_numbers(self):
        for size in ('\u00b2', '\u0661', '9' * 5000, '-1', '1.5'):
            for item in (
                build_item('Example Comics #2 (1939)', 2, size=size),
                build_item('Example Comics #2 (1939)', 2, extra=''.join(
                    f'<torznab:attr name="{name}" value="{size}" />'
                    for name in ('size', 'seeders', 'peers')
                ))
            ):
                with self.subTest(size=size[:10]):
                    self.items = [item, self.good]
                    indexer_throttle.reset()
                    results = self.query()
                    self.assertEqual(len(results), 2)
                    self.assertEqual({r['size'] for r in results}, {-1, 10})

    def test_long_titles(self):
        """Regexes for the title take extremely long for a lot of whitespace"""
        for filler in (' ' * 30000, '\n\t' * 15000, 'by ' * 10000,
                       '[' * 30000):
            with self.subTest(filler=filler[:3]):
                self.items = [
                    build_item(f'Example Comics #2 {filler}(1939)', 2),
                    build_item('Example Comics #3 (1939)', 3, extra=(
                        '<torznab:attr name="booktitle" '
                        f'value="Example{filler}Comics" />'
                    )),
                    self.good
                ]
                start = monotonic()
                results = self.discover()
                self.assertLess(monotonic() - start, 3)
                self.assertGreaterEqual(len(results), 2)
                for result in results:
                    self.assertLessEqual(len(result['display_title']), 500)

    def test_dates(self):
        self.items = [
            build_item('Example Comics #2 (1939)', 2, date='nonsense'),
            build_item('Example Comics #3 (1939)', 3, date=''),
            build_item(
                'Example Comics #4 (1939)', 4, date='2026-12-01T10:00:00Z'
            ),
            self.good
        ]
        self.assertEqual(
            [r['issue_number'] for r in self.discover()], [4.0, 1.0]
        )

    def test_unexpected_error_in_item(self):
        self.items = [self.good, build_item('Fail'), self.good]
        module = 'backend.implementations.indexer_clients.torrent.Torznab'

        def fail(title: str) -> bool:
            if title == 'Fail':
                raise RuntimeError
            return False

        with patch(f'{module}.is_vip_release', fail):
            indexer_throttle.reset()
            self.assertEqual(len(self.query()), 2)
            self.assertEqual(len(self.discover()), 2)

    def test_failing_indexer(self):
        """The results of other indexers are still used."""
        from backend.features.search_discover import discover_downloads
        from backend.implementations.indexer_clients.torrent.Torznab import \
            TorznabIndexer
        from backend.internals.db import commit, get_db

        get_db().execute("""
            INSERT INTO indexer_clients(
                id, enabled, download_type, client_type, title, url,
                api_path, api_key, categories, skip_vip, min_search_interval
            ) SELECT
                11, enabled, download_type, client_type, 'Broken', url,
                api_path, api_key, categories, skip_vip, min_search_interval
            FROM indexer_clients WHERE id = 10;
        """)
        commit()
        self.items = [build_item(
            'Example Comics #1 (1939)',
            date=format_datetime(datetime.now(timezone.utc))
        )]

        def fail_for_one(original):
            async def replacement(indexer, *args):
                if indexer.id == 11:
                    raise RuntimeError('Broken')
                return await original(indexer, *args)
            return replacement

        for name in ('search', 'discover', 'shutdown'):
            patcher = patch.object(
                TorznabIndexer, name,
                fail_for_one(getattr(TorznabIndexer, name))
            )
            patcher.start()
            self.addCleanup(patcher.stop)

        self.assertEqual(len(manual_search(1)), 1)
        indexer_throttle.reset()
        self.assertEqual(len(auto_search(1)), 1)
        indexer_throttle.reset()
        self.assertEqual(len(discover_downloads()[1]), 1)


class vip_releases(TorznabTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.items = [build_item(
            'Example Comics #1 (1939) by Some Writer [ENG / CBZ] [VIP]'
        )]

    def test_allowed_by_default(self):
        self.assertEqual(len(auto_search(1, 1)), 1)
        self.assertTrue(manual_search(1, 1)[0].get('vip'))


class skipping_vip_releases(vip_releases):
    skip_vip = True

    def test_allowed_by_default(self):
        self.assertEqual(auto_search(1, 1), [])
        # Still shown with a flag
        result = manual_search(1, 1)[0]
        self.assertTrue(result['match'])
        self.assertTrue(result.get('vip'))


class indexer_options(TorznabTestCase):
    def update(self, **fields) -> dict:
        indexer = IndexerClients.get_client(10)
        with patch.object(type(indexer), 'test'):
            data = {
                k: v for k, v in indexer.get_indexer_data().items()
                if k not in ('skip_vip', 'min_search_interval')
            }
            indexer.update_indexer({**data, **fields})
        return dict(IndexerClients.get_client(10).get_indexer_data())

    def test_saving(self):
        data = self.update(skip_vip=True, min_search_interval=5)
        self.assertIs(bool(data['skip_vip']), True)
        self.assertEqual(data['min_search_interval'], 5)

    def test_masked_api_key(self):
        """The data has the mask, which is not what should be stored."""
        from backend.internals.db import get_db

        def get_key() -> str:
            return get_db().execute(
                "SELECT api_key FROM indexer_clients WHERE id = 10;"
            ).fetchone()[0]

        self.assertNotIn('example', str(IndexerClients.get_all_data()[0][
            'api_key'
        ]))
        data = self.update(title='New')
        self.assertEqual(data['title'], 'New')
        self.assertEqual(data['api_key'], '********')
        self.assertEqual(get_key(), 'example')

        self.raw = b'<caps />'
        self.reply = (200, {'Content-Type': 'application/xml'})
        test_data = {
            k: data[k] for k in ('url', 'title', 'enabled', 'api_path',
                                 'api_key', 'categories')
        }
        self.assertTrue(IndexerClients.test(
            DownloadType.TORRENT, 'Torznab', indexer_id=10, **test_data
        )['success'])
        self.assertIn('apikey=example', self.server.requests[-1][1])

        self.update(api_key='changed')
        self.assertEqual(get_key(), 'changed')

    def test_defaults(self):
        data = self.update()
        self.assertFalse(data['skip_vip'])
        self.assertEqual(data['min_search_interval'], 0)

    def test_invalid(self):
        for value in (-1, 3601, 'a', True):
            with self.assertRaises(InvalidKeyValue, msg=str(value)):
                self.update(min_search_interval=value)
        with self.assertRaises(InvalidKeyValue):
            self.update(skip_vip='yes')


if __name__ == '__main__':
    unittest.main()
