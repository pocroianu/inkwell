# -*- coding: utf-8 -*-

from asyncio import run
from os.path import basename, dirname, join
from threading import Event, Lock
from typing import Any, Dict, List, Tuple, Union, cast
from urllib.parse import parse_qs, urlsplit

from magnet2torrent import FailedToFetchException, Magnet2Torrent

from backend.base.custom_exceptions import (ClientNotWorking,
                                            DownloadLinkBroken, IssueNotFound)
from backend.base.definitions import (BrokenClientReason,
                                      DownloadClientIdentifier,
                                      DownloadService, DownloadState,
                                      DownloadType, ExternalDownload,
                                      ExternalDownloadClient)
from backend.base.files import extensionless_filepath
from backend.base.helpers import (get_torrent_info,
                                  normalize_download_link_to_filename,
                                  redact_url)
from backend.base.logging import LOGGER
from backend.implementations.download_client_manager import DownloadClients
from backend.implementations.download_clients.base import BaseDirectDownload
from backend.implementations.external_client_manager import (
    BaseTorrentClient, ExternalClients)
from backend.implementations.naming import generate_issue_name
from backend.implementations.remote_mapping import RemoteMappings
from backend.implementations.torrent_file import (InvalidTorrent,
                                                  get_magnet_infohash,
                                                  parse_torrent)
from backend.implementations.volumes import Volume
from backend.internals.settings import Settings


@DownloadClients.register_client(DownloadClientIdentifier.TORRENT)
class TorrentDownload(ExternalDownload, BaseDirectDownload):
    @property
    def external_client(self) -> ExternalDownloadClient:
        return self._external_client

    @external_client.setter
    def external_client(self, value: ExternalDownloadClient) -> None:
        self._external_client = value
        return

    @property
    def external_id(self) -> Union[str, None]:
        return self._external_id

    @property
    def sleep_event(self) -> Event:
        return self._sleep_event

    @property
    def torrent_file(self) -> Union[bytes, None]:
        "The contents of the .torrent file, if it's not a magnet link"
        return self._torrent_file

    @property
    def torrent_name(self) -> str:
        "The name of the file/folder in the torrent"
        return self._torrent_name

    @property
    def was_in_client(self) -> bool:
        "Whether the torrent was already in the client before we added it"
        return self._was_in_client

    @property
    def is_missing(self) -> bool:
        "Whether the torrent is gone from the client, without us removing it"
        return self._is_missing

    @property
    def is_storage_known(self) -> bool:
        "Whether the client told where the files are. If not, it's a guess."
        return self._is_storage_known

    @property
    def files_copied(self) -> bool:
        "Whether the files are already imported while the torrent is seeding"
        return self._files_copied

    @files_copied.setter
    def files_copied(self, value: bool) -> None:
        self._files_copied = value
        return

    @property
    def is_protected(self) -> bool:
        """
        Whether the torrent and its files are off-limits: not allowed to be
        deleted, moved or changed in any way, only read.
        """
        return Settings().sv.keep_torrents_seeding or self._was_in_client

    def __init__(
        self,
        download_link: str,

        volume_id: int,
        covered_issues: Union[float, Tuple[float, float], None],

        download_service: DownloadService,
        source_name: str,

        web_link: Union[str, None],
        web_title: Union[str, None],
        web_sub_title: Union[str, None],

        forced_match: bool = False,
        external_client: Union[ExternalDownloadClient, None] = None,

        issue_id: Union[int, None] = None,
        torrent_file: Union[bytes, None] = None,
        torrent_name: Union[str, None] = None,
        external_id: Union[str, None] = None,
        was_in_client: bool = False,
        files_copied: bool = False,
        is_public: bool = False
    ) -> None:
        """Prepare the download. On top of the standard arguments:

        Args:
            issue_id (Union[int, None], optional): The ID of the issue that the
                download was specifically requested for.
                Defaults to None.

            torrent_file (Union[bytes, None], optional): The contents of the
                torrent file. If given, the link is never contacted.
                Defaults to None.

            torrent_name (Union[str, None], optional): The name of the
                file/folder in the torrent. Given when restoring a download.
                Defaults to None.

            external_id (Union[str, None], optional): The ID of the torrent in
                the client. Given when restoring a download.
                Defaults to None.

            was_in_client (bool, optional): The torrent was in the client before
                we added it.
                Defaults to False.

            files_copied (bool, optional): The files are already imported.
                Defaults to False.

            is_public (bool, optional): The indexer said that the torrent is
                public. If not, a magnet link is never looked up nor added to
                the client, as that could tell the public about it.
                Defaults to False.
        """
        LOGGER.debug(
            'Creating download: %s',
            redact_url(download_link)
        )

        settings = Settings().sv
        volume = Volume(volume_id)

        self._download_link = self._pure_link = download_link
        self._volume_id = volume_id
        self._issue_id = issue_id
        self._covered_issues = covered_issues
        self._download_service = download_service
        self._source_name = source_name
        self._web_link = web_link
        self._web_title = web_title
        self._web_sub_title = web_sub_title

        self._id = None
        self._state = DownloadState.QUEUED_STATE
        self._progress = 0.0
        self._speed = 0.0
        self._size = -1
        self._download_thread = None
        self._download_folder = settings.download_folder
        self._sleep_event = Event()
        self._state_lock = Lock()

        self._torrent_file = torrent_file
        self._was_in_client = was_in_client
        self._files_copied = files_copied
        self._is_missing = False
        self._is_storage_known = False

        self._external_id: Union[str, None] = external_id
        if external_client:
            self._external_client = external_client
        else:
            self._external_client = ExternalClients.get_least_used_client(
                DownloadType.TORRENT
            )

        # When restoring a download, it was already determined that it's okay.
        # And the issues that a pack covers aren't always known.
        is_restored = torrent_name is not None
        self._is_magnet_allowed = (
            is_public
            or is_restored
            or download_service.value == DownloadService.GETCOMICS_TORRENT.value
        )
        is_pack = torrent_file is not None and not isinstance(
            covered_issues, float
        )

        try:
            if isinstance(covered_issues, float):
                covered_issue = volume.get_issue_from_number(covered_issues)
                if self._issue_id is None:
                    self._issue_id = covered_issue.id

        except IssueNotFound as e:
            if not (forced_match or is_restored):
                raise e

        # Find name of torrent as that becomes folder that media is
        # downloaded in
        if not torrent_name:
            if torrent_file is not None:
                try:
                    torrent_name = parse_torrent(torrent_file).name
                except InvalidTorrent:
                    pass

            elif download_link.lower().startswith('magnet:?'):
                params = parse_qs(urlsplit(download_link).query)
                if self._is_magnet_allowed and params.get('tr'):
                    torrent_name = run(self._fetch_torrent_name())
                else:
                    # Good enough, as the client will report the actual name
                    torrent_name = normalize_download_link_to_filename(
                        params.get('dn', [''])[0],
                        settings.replace_illegal_characters
                    ) or get_magnet_infohash(download_link)

        if not torrent_name:
            LOGGER.warning("Failed to get information about torrent")
            raise DownloadLinkBroken(redact_url(download_link))

        self._torrent_name = torrent_name

        self._filename_body = ''
        if settings.rename_downloaded_files:
            try:
                self._filename_body = generate_issue_name(
                    volume.get_data(),
                    covered_issues
                )

            except IssueNotFound as e:
                if not (forced_match or is_restored or is_pack):
                    raise e

        if not self._filename_body:
            self._filename_body = extensionless_filepath(torrent_name)

        self._title = basename(self._filename_body)
        self._files = [join(self._download_folder, torrent_name)]
        return

    async def _fetch_torrent_name(self) -> Union[str, None]:
        """Get the torrent name that will be used as the folder/file name from
        the magnet link. Only uses the trackers in the link itself.

        Returns:
            Union[str, None]: The torrent name, or None if it failed to get it.
        """
        m2t = Magnet2Torrent(
            self._download_link,
            use_additional_trackers=False
        )
        try:
            raw_data = (await m2t.retrieve_torrent())[1]
        except FailedToFetchException:
            return None

        info = get_torrent_info(raw_data)
        if info.get(b"private") == 1:
            LOGGER.warning("Magnet link is for a private torrent, not using it")
            return None

        return normalize_download_link_to_filename(
            info[b"name"].decode(),
            Settings().sv.replace_illegal_characters
        )

    def run(self) -> None:
        if self._external_id is not None:
            # Restored download. If it's not in the client anymore, then that
            # will be noticed when updating the status. Don't add it again.
            return

        torrent_ids: List[str] = []
        if self._torrent_file is not None:
            torrent_ids = parse_torrent(self._torrent_file).client_ids
        else:
            infohash = get_magnet_infohash(self._download_link)
            if infohash:
                torrent_ids = [infohash]

        client = cast(BaseTorrentClient, self.external_client)
        existing_id = client.find_torrent(torrent_ids) if torrent_ids else None
        if existing_id is not None:
            LOGGER.info(
                "Torrent %s is already in the client, using that one",
                existing_id
            )
            self._was_in_client = True
            self._external_id = existing_id
            return

        if self._torrent_file is None and not self._is_magnet_allowed:
            LOGGER.warning(
                "Not adding magnet link to the client, because it's not known "
                "to be for a public torrent: %s",
                self._title
            )
            raise ClientNotWorking(BrokenClientReason.ACCESS_DENIED)

        self._external_id, self._was_in_client = client.add_download(
            self.download_link,
            RemoteMappings.local_to_remote(
                self._external_client.id,
                self._download_folder
            ),
            self.title,
            torrent=self._torrent_file
        )
        return

    def update_status(self) -> None:
        if not self.external_id:
            return

        torrent_status = self.external_client.get_download(self.external_id)
        if not torrent_status:
            self._is_missing = torrent_status is None
            return

        self._progress = torrent_status['progress']
        self._speed = torrent_status['speed']
        self._size = torrent_status['size']
        if torrent_status['storage']:
            storage = RemoteMappings.remote_to_local(
                self._external_client.id,
                torrent_status['storage']
            )
            self._files = [storage]
            self._is_storage_known = True
            self._download_folder = dirname(storage)

        self.__set_state(torrent_status['state'])
        return

    def __set_state(self, state: DownloadState) -> None:
        """Set the state, unless the download has been stopped.

        Args:
            state (DownloadState): The new state.
        """
        with self._state_lock:
            if self._state not in (
                DownloadState.CANCELED_STATE,
                DownloadState.SHUTDOWN_STATE
            ):
                self._state = state
        return

    def remove_from_client(self, delete_files: bool) -> None:
        if not self.external_id:
            return

        if self.is_protected:
            LOGGER.info(
                "Leaving torrent %s in the client", self.external_id
            )
            return

        self.external_client.delete_download(self.external_id, delete_files)
        return

    def stop(self,
        state: DownloadState = DownloadState.CANCELED_STATE
    ) -> None:
        with self._state_lock:
            self._state = state
        self._sleep_event.set()
        return

    def as_dict(self) -> Dict[str, Any]:
        return {
            **super().as_dict(),
            # Contains the API key of the indexer
            'download_link': redact_url(self._download_link),
            'pure_link': redact_url(self._pure_link),
            'client': self.external_client.id if self._external_client else None
        }

    def __repr__(self) -> str:
        return f'<{self.__class__.__name__}(download_link={redact_url(self.download_link)}; file={self.files[0]}; state={self.state.value}); {id(self)}>'
