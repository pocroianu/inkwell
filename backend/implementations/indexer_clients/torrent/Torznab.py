# -*- coding: utf-8 -*-

from datetime import datetime
from html import unescape
from typing import Any, Dict, List, Union
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import Element  # nosec B405 # only for typing

from aiohttp import ClientError
from defusedxml import ElementTree
from requests import RequestException

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (BrokenClientReason, DownloadType,
                                      IndexerClientField as ICF, QueryResult,
                                      SearchQuery, SearchResultData)
from backend.base.file_extraction import extract_filename_data
from backend.base.helpers import (AsyncSession, CommaList,
                                  Session, build_magnet_link)
from backend.base.logging import LOGGER
from backend.implementations.indexer_client_manager import (
    BaseIndexerClient, IndexerClients, clean_feed_title, parse_feed_date,
    parse_feed_number, process_quietly)
from backend.implementations.indexer_throttle import indexer_throttle
from backend.implementations.torrent_file import (DEFAULT_RATE_LIMIT_PAUSE,
                                                  parse_retry_after,
                                                  public_links)
from backend.implementations.torrent_releases import (clean_release_title,
                                                      is_vip_release)

LIMIT_REACHED_ERRORS = ("429", "500", "501")
"Torznab error codes for reaching the request or download limit"


@IndexerClients.register_client(
    DownloadType.TORRENT, 'Torznab',
    (
        ICF.TITLE, ICF.ENABLED, ICF.URL,
        ICF.API_PATH, ICF.API_KEY, ICF.CATEGORIES,
        ICF.SKIP_VIP, ICF.MIN_SEARCH_INTERVAL
    ),
    allow_multiple_instances=True
)
class TorznabIndexer(BaseIndexerClient):
    def __init__(self, indexer_id: int) -> None:
        super().__init__(indexer_id)

        self.session: Union[AsyncSession, None] = None

        return

    @staticmethod
    def __is_public(item: Element, torznab_keys: Dict[str, str]) -> bool:
        """Check whether an item is explicitly marked as a public torrent.

        Args:
            item (Element): The item.
            torznab_keys (Dict[str, str]): The torznab attributes of the item.

        Returns:
            bool: Whether it's public. `False` if not known.
        """
        privacy = {
            p.strip().lower()
            for p in (
                *(
                    el.attrib.get('type', '')
                    for tag in ('prowlarrindexer', 'jackettindexer')
                    for el in item.findall(tag)
                ),
                item.findtext('type') or ''
            )
            if p.strip()
        }
        return privacy == {'public'} and all(
            torznab_keys.get(key, '0').strip('0.') == ''
            for key in ('minimumratio', 'minimumseedtime')
        )

    @staticmethod
    def __select_link(
        item: Element,
        torznab_keys: Dict[str, str],
        title: str,
        web_link: Union[str, None],
        is_public: bool
    ) -> str:
        """Choose which of the links of an item to download from. A link to a
        torrent file is preferred, as a magnet link doesn't work for the
        torrents of a private tracker.

        Args:
            item (Element): The item.
            torznab_keys (Dict[str, str]): The torznab attributes of the item.
            title (str): The title of the item.
            web_link (Union[str, None]): The link to the page of the release.
            is_public (bool): Whether the torrent is certainly public.

        Returns:
            str: The link, or an empty string if there is no usable one.
        """
        enclosure_el = item.find('enclosure')
        candidates = [
            enclosure_el.attrib.get('url', '')
            if enclosure_el is not None else
            '',
            item.findtext('link') or '',
            torznab_keys.get('magneturl', ''),
            item.findtext('guid') or ''
        ]
        for idx, candidate in enumerate(candidates):
            candidate = candidate.strip()
            if candidate.lower().startswith('magnet:?'):
                return unquote(unescape(candidate))

            if (
                idx != 3 # GUID is often a link to the webpage
                and candidate.lower().startswith(('http://', 'https://'))
                and candidate != web_link
            ):
                # Don't unquote. It would break links with parameters that are
                # encoded, like signatures. XML parser already unescaped it.
                return candidate

        # Last resort, as the magnet link will have public trackers
        if torznab_keys.get('infohash') and is_public:
            return build_magnet_link(torznab_keys['infohash'].lower(), title)

        return ''

    def __process_item(
        self,
        item: Element
    ) -> Union[SearchResultData, None]:
        torznab_keys = {
            tor_key.attrib["name"].lower(): tor_key.attrib["value"]
            for tor_key in item.findall(
                "{http://torznab.com/schemas/2015/feed}attr"
            )
            if "name" in tor_key.attrib and "value" in tor_key.attrib
        }

        # Title
        title = clean_feed_title(item.findtext("title"))
        if not title:
            return None

        # Links
        comments = item.findtext("comments") or ""
        web_link = comments if comments.startswith("http") else None

        enclosure_el = item.find('enclosure')
        is_public = self.__is_public(item, torznab_keys)
        link = self.__select_link(
            item, torznab_keys, title, web_link, is_public
        )
        if not link:
            return None

        # Needed when downloading, but the browser only sends the link back
        if is_public:
            public_links.add(self._id, link)
        else:
            public_links.discard(self._id, link)
        is_refused_magnet = (
            link.lower().startswith('magnet:') and not is_public
        )

        identifier = None
        if web_link and (
            urlsplit(web_link).path.strip('/') or urlsplit(web_link).query
        ):
            # Not just the homepage
            identifier = web_link

        # Size
        size = torznab_keys.get("size", "")
        if (
            not size
            and enclosure_el is not None
            and enclosure_el.attrib.get("length")
        ):
            size = enclosure_el.attrib.get("length", "")
        if not size:
            size = item.findtext("size") or size
        parsed_size = parse_feed_number(size)
        if parsed_size is None:
            parsed_size = -1

        # Seeders/Leechers
        seeders = parse_feed_number(torznab_keys.get("seeders"))
        # The peers are the seeders and leechers together
        leechers = parse_feed_number(torznab_keys.get("peers"))
        if leechers is not None:
            leechers = max(leechers - (seeders or 0), 0)

        # Extract title without author if it's available, as they could be hard
        # to tell apart
        book_title = clean_feed_title(torznab_keys.get("booktitle"))
        if not (book_title and title.startswith(book_title)):
            book_title = clean_release_title(title)

        is_vip = is_vip_release(title)

        return {
            **extract_filename_data(
                book_title,
                assume_volume_number=False,
                fix_year=True
            ),
            "link": link,
            "web_link": web_link,
            "display_title": title,
            "size": parsed_size,
            "indexer_id": self._id,
            "indexer_title": self._title,
            "seeders": seeders,
            "leechers": leechers,
            "identifier": identifier,
            "vip": is_vip,
            "auto_ignore": (
                is_vip and bool(self._skip_vip)
                or is_refused_magnet
            )
        }

    async def __fetch_items(self, query: str) -> List[Element]:
        """Make a search request, while keeping the load on the indexer low:
        respect the search interval, back off when asked to, don't retry and
        reuse the response for identical queries.

        Args:
            query (str): The query to search for.

        Returns:
            List[Element]: The items found. Empty if the request
                failed or shouldn't be made at the moment.
        """
        url = self._url + (self._api_path or '')
        params = {
            't': 'search',
            'apikey': self._api_key or '',
            'extended': 1,
            'q': query,
            'cat': str(self._categories or CommaList(''))
        }
        cache_key = (str(self._id), url, *map(str, params.values()))

        response_text = indexer_throttle.get_cached(cache_key)
        is_cached = response_text is not None
        if response_text is None:
            if not await indexer_throttle.wait_for_turn(
                self._id, self._min_search_interval or 0
            ):
                LOGGER.info("Indexer %d is paused, not searching", self._id)
                return []

            if not self.session:
                self.session = AsyncSession(retry=False)

            try:
                async with self.session.get(url, params=params) as response:
                    if response.status == 429:
                        indexer_throttle.pause(
                            self._id,
                            parse_retry_after(
                                response.headers.get('Retry-After')
                            )
                        )
                        return []

                    if response.status >= 400:
                        LOGGER.warning(
                            "Search on indexer %d failed with code %d",
                            self._id, response.status
                        )
                        return []

                    response_text = await response.text()

            except (ClientError, TimeoutError, UnicodeError) as e:
                # Message could contain the API key
                LOGGER.warning(
                    "Search on indexer %d failed: %s",
                    self._id, e.__class__.__name__
                )
                return []

        try:
            root = ElementTree.XML(response_text)
        except (ElementTree.ParseError, ValueError):
            LOGGER.warning(
                "Indexer %d returned an invalid response", self._id
            )
            return []

        if root.tag == "error":
            code = root.attrib.get("code", "")
            LOGGER.warning("Indexer %d returned error %s", self._id, code)
            if code in LIMIT_REACHED_ERRORS:
                indexer_throttle.pause(self._id, DEFAULT_RATE_LIMIT_PAUSE)
            return []

        if not is_cached:
            indexer_throttle.cache(cache_key, response_text)

        return list(root.iter("item"))

    async def search(self, query: SearchQuery) -> QueryResult:
        formatted_results: List[SearchResultData] = []
        for item in await self.__fetch_items(query['query']):
            processed_item = process_quietly(self.__process_item, item)
            if processed_item is not None:
                formatted_results.append(processed_item)

        return QueryResult(
            formatted_results,
            next_page_available=False
        )

    async def discover(self, last_check: datetime) -> List[SearchResultData]:
        formatted_results: List[SearchResultData] = []
        for item in await self.__fetch_items(''):
            processed_item = process_quietly(self.__process_item, item)
            if processed_item is None:
                continue

            parsed_date = parse_feed_date(item.findtext('pubDate'))
            if parsed_date is None or last_check > parsed_date:
                continue

            formatted_results.append(processed_item)

        return formatted_results

    async def shutdown(self) -> None:
        if self.session:
            await self.session.close()
            self.session = None
        return

    @classmethod
    def test(cls, url: str, **extra_fields: Any) -> None:
        api_path: str = extra_fields["api_path"]
        api_key: str = extra_fields["api_key"]

        with Session() as session:
            try:
                response = session.get(
                    url + (api_path or ''),
                    params={
                        "t": "caps",
                        "apikey": api_key
                    }
                )

            except RequestException:
                raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

        if response.status_code in (401, 403):
            raise CredentialInvalid

        if not response.ok:
            raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

        if response.headers["Content-Type"].split(";")[0] not in (
            "application/xml",
            "application/rss",
            "application/rss+xml"
        ):
            raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

        root = ElementTree.XML(response.text)
        if (
            root.tag == "error"
            and 100 <= int(root.attrib.get("code") or -1) <= 107
        ):
            raise CredentialInvalid

        if root.tag != "caps":
            raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

        return
