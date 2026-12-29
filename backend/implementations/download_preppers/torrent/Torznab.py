# -*- coding: utf-8 -*-

from typing import List, Tuple, Union

from backend.base.custom_exceptions import (DownloadLinkBroken,
                                            EnqueuingDownloadFailure,
                                            ExternalClientNotFound,
                                            IssueNotFound)
from backend.base.definitions import (Download, DownloadClientIdentifier,
                                      DownloadPrepper, DownloadService,
                                      DownloadType,
                                      EnqueuingDownloadFailureReason,
                                      SpecialVersion)
from backend.base.file_extraction import (extract_filename_data,
                                          refine_special_version)
from backend.base.helpers import extract_year_from_date
from backend.base.logging import LOGGER
from backend.implementations.download_client_manager import DownloadClients
from backend.implementations.download_prepper_manager import DownloadPreppers
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.indexer_throttle import indexer_throttle
from backend.implementations.pack_import import pack_contains_wanted
from backend.implementations.torrent_file import (ACCESS_DENIED_COOLDOWN,
                                                  DEFAULT_RATE_LIMIT_PAUSE,
                                                  FETCH_FAILED_COOLDOWN,
                                                  TorrentFetchFailure,
                                                  TorrentFile,
                                                  fetch_cooldowns,
                                                  fetch_torrent,
                                                  public_links)
from backend.implementations.torrent_releases import (
    clean_release_title, get_publisher_pack_reason, is_vip_release,
    pack_has_archives)
from backend.implementations.volumes import Volume
from backend.internals.settings import Settings

EDFR = EnqueuingDownloadFailureReason


@DownloadPreppers.register_prepper(DownloadType.TORRENT, "Torznab")
class TorznabPrepper(DownloadPrepper):
    @property
    def web_title(self) -> str:
        return self.title

    def __init__(
        self,
        link: str,
        indexer_id: int,
        title: str,
        volume_id: int,
        issue_id: Union[int, None] = None,
        web_link: Union[str, None] = None,
        force_match: bool = False
    ) -> None:
        self.link = link
        self.web_link = web_link
        self.indexer_id = indexer_id
        self.title = title
        self.volume_id = volume_id
        self.issue_id = issue_id
        self.force_match = force_match
        self.is_public = public_links.contains(indexer_id, link)

        return

    def __fetch(self) -> Union[TorrentFile, str]:
        """Fetch what the link leads to. Doesn't bother the indexer if it
        recently refused the release or if it wants less requests.

        Raises:
            EnqueuingDownloadFailure: Not possible to fetch it.

        Returns:
            Union[TorrentFile, str]: The torrent or a magnet link.
        """
        if indexer_throttle.is_paused(self.indexer_id):
            raise EnqueuingDownloadFailure(EDFR.LINK_RATE_LIMITED)

        # The link can be different every time, so prefer the web page
        key = f"{self.indexer_id}|{self.web_link or self.link}"
        if not self.force_match:
            previous_reason = fetch_cooldowns.get(key)
            if previous_reason is not None and not (
                previous_reason == EDFR.MAGNET_NOT_PUBLIC and self.is_public
            ):
                raise EnqueuingDownloadFailure(previous_reason)

        indexer_url = IndexerClients.get_client(
            self.indexer_id
        ).get_indexer_data()['url']
        try:
            result = fetch_torrent(self.link, indexer_url)
            if isinstance(result, str) and not self.is_public:
                fetch_cooldowns.set(
                    key, EDFR.MAGNET_NOT_PUBLIC, ACCESS_DENIED_COOLDOWN
                )
            return result

        except TorrentFetchFailure as e:
            reason = e.reason
            if reason == EDFR.LINK_RATE_LIMITED:
                indexer_throttle.pause(
                    self.indexer_id,
                    e.retry_after or DEFAULT_RATE_LIMIT_PAUSE
                )

            elif (
                reason == EDFR.LINK_ACCESS_DENIED
                or (e.status_code or 0) >= 500 and is_vip_release(self.title)
            ):
                # Prowlarr turns the refusal of the tracker into a code 500
                reason = EDFR.LINK_ACCESS_DENIED
                fetch_cooldowns.set(key, reason, ACCESS_DENIED_COOLDOWN)

            elif reason != EDFR.LINK_NOT_ON_INDEXER:
                # In that case, the user first has to change something and the
                # indexer wasn't bothered
                fetch_cooldowns.set(key, reason, FETCH_FAILED_COOLDOWN)

            raise EnqueuingDownloadFailure(reason) from None

    def __determine_covered_issues(
        self,
        torrent: Union[TorrentFile, None]
    ) -> Union[float, Tuple[float, float], None]:
        """Determine what issues the release covers. If it's a pack, check that
        it has something that we want.

        Args:
            torrent (Union[TorrentFile, None]): The torrent, or `None` if it's
                a magnet link.

        Raises:
            EnqueuingDownloadFailure: The pack doesn't have a file that is
                wanted, or it's not possible to check that.

        Returns:
            Union[float, Tuple[float, float], None]: The issue number (range),
                or `None` if not applicable or not known.
        """
        volume = Volume(self.volume_id)
        volume_data = volume.get_data()
        volume_issues = volume.get_issues()

        covered_issues = refine_special_version(
            volume_data,
            extract_filename_data(
                clean_release_title(self.title),
                assume_volume_number=False,
                fix_year=True
            )
        )["issue_number"]

        years = list(filter(None, (
            extract_year_from_date(i.date)
            for i in volume_issues
            if self.issue_id in (None, i.id)
        )))
        is_publisher_pack = get_publisher_pack_reason(
            self.title,
            volume_data,
            (
                min(years, default=volume_data.year),
                max(years, default=volume_data.year)
            )
        ) is not None

        if is_publisher_pack:
            # The year in the title is seen as the issue number
            covered_issues = None

        elif isinstance(covered_issues, tuple):
            issue_numbers = {i.calculated_issue_number for i in volume_issues}
            if not issue_numbers.issuperset(covered_issues):
                if torrent is None and not self.force_match:
                    raise EnqueuingDownloadFailure(EDFR.NO_MATCHES)
                covered_issues = None

        elif (
            covered_issues is not None
            or volume_data.special_version not in (
                SpecialVersion.NORMAL,
                SpecialVersion.VOLUME_AS_ISSUE
            )
        ):
            # Not a pack
            return covered_issues

        if self.force_match:
            return covered_issues

        if torrent is None:
            if is_publisher_pack:
                raise EnqueuingDownloadFailure(EDFR.PACK_NOT_INSPECTABLE)
            return covered_issues

        if not pack_contains_wanted(
            torrent.files, volume_data, volume_issues, self.issue_id,
            Settings().sv.import_only_monitored
        ):
            raise EnqueuingDownloadFailure(
                EDFR.PACK_NOT_INSPECTABLE
                if pack_has_archives(torrent.files) else
                EDFR.PACK_NO_MATCHING_FILES
            )

        return covered_issues

    def get_downloads(self) -> List[Download]:
        try:
            # Before fetching, to not waste a download on the indexer
            external_client = ExternalClients.get_least_used_client(
                DownloadType.TORRENT
            )

        except ExternalClientNotFound:
            raise EnqueuingDownloadFailure(EDFR.NO_DOWNLOAD_CLIENT_AVAILABLE)

        link = self.link
        torrent = None
        if not link.lower().startswith("magnet:?"):
            result = self.__fetch()
            if isinstance(result, TorrentFile):
                torrent = result
            else:
                link = result

        if torrent is None and not self.is_public:
            # Both looking up a magnet link and adding it to a client can reveal
            # the torrent to public trackers and DHT
            LOGGER.warning(
                "Refusing magnet link as indexer %d doesn't say it's public. "
                "The item in its search results needs a <prowlarrindexer> or "
                "<jackettindexer> with type=\"public\", or "
                "<type>public</type>, and no minimumratio or minimumseedtime",
                self.indexer_id
            )
            raise EnqueuingDownloadFailure(EDFR.MAGNET_NOT_PUBLIC)

        covered_issues = self.__determine_covered_issues(torrent)

        try:
            download = DownloadClients.get_client(
                DownloadClientIdentifier.TORRENT
            )(
                download_link=link,
                volume_id=self.volume_id,
                covered_issues=covered_issues,
                download_service=DownloadService.TORRENT,
                source_name=IndexerClients.get_client(self.indexer_id).title,
                web_link=self.web_link,
                web_title=self.title,
                web_sub_title=None,
                forced_match=self.force_match,
                external_client=external_client,
                issue_id=self.issue_id,
                torrent_file=torrent.content if torrent else None,
                is_public=self.is_public
            )

        except IssueNotFound:
            raise EnqueuingDownloadFailure(EDFR.NO_MATCHES)

        except DownloadLinkBroken:
            raise EnqueuingDownloadFailure(EDFR.LINK_BROKEN)

        return [download]
