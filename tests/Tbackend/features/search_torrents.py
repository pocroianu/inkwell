# -*- coding: utf-8 -*-

import unittest
from asyncio import gather, run
from threading import Thread
from time import monotonic
from typing import List, Tuple
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from xml.sax.saxutils import escape

from backend.base.custom_exceptions import InvalidKeyValue
from backend.base.definitions import SearchResultData
from backend.features.search_full import auto_search, manual_search
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.indexer_throttle import (_IndexerThrottle,
                                                      indexer_throttle)
from backend.implementations.torrent_file import get_magnet_infohash
from tests.Tbackend.environment import EnvironmentTestCase, FakeServer, Reply

SIGNED_URL = 'http://indexer.example/10/download?apikey=k&link=a%2Bb%26c%3D&file=x%20y'


def build_item(
    title: str,
    number: int = 1,
    enclosure: str = SIGNED_URL,
    extra: str = '',
    comments: bool = True
) -> str:
    return f"""<item>
        <title>{escape(title)}</title>
        <guid>http://tracker.example/t/{number}</guid>
        {f'<comments>http://tracker.example/t/{number}</comments>'
            if comments else ''}
        <size>10</size>
        {f'<enclosure url="{escape(enclosure)}" length="10" />'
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
        link = self.get_link(enclosure='', extra=self.infohash)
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
