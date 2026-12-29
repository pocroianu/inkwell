# -*- coding: utf-8 -*-

from base64 import b64encode
from typing import Any, Collection, Dict, Iterator, List, Sequence, Tuple, Union

from requests import Response
from requests.exceptions import RequestException

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (BrokenClientReason, DownloadState,
                                      DownloadType,
                                      ExternalClientField as ECF)
from backend.base.helpers import Session, batched
from backend.base.logging import LOGGER
from backend.implementations.external_client_manager import (
    FILES_BATCH_SIZE, BaseTorrentClient, ClientTorrent, ExternalClients,
    filename_magnet_link, join_client_path)
from backend.implementations.torrent_file import (get_magnet_infohash,
                                                  parse_torrent)


@ExternalClients.register_client(
    DownloadType.TORRENT, 'Deluge',
    (ECF.TITLE, ECF.ENABLED, ECF.BASE_URL, ECF.PASSWORD)
)
class Deluge(BaseTorrentClient):
    # The name of the torrent stays the same when its files are renamed
    IS_STORAGE_CERTAIN = False

    state_mapping = {
        'Queued': DownloadState.QUEUED_STATE,
        'Paused': DownloadState.PAUSED_STATE,
        'Checking': DownloadState.DOWNLOADING_STATE,
        'Allocating': DownloadState.DOWNLOADING_STATE,
        'Downloading': DownloadState.DOWNLOADING_STATE,
        'Seeding': DownloadState.SEEDING_STATE,
        'Queued Seed': DownloadState.SEEDING_STATE,
        'Error': DownloadState.FAILED_STATE,
        'Moving': DownloadState.DOWNLOADING_STATE
    }

    def __init__(self, client_id: int) -> None:
        super().__init__(client_id)

        self._ssn: Union[Session, None] = None
        return

    @classmethod
    def __api_request(
        cls,
        ssn: Session,
        base_url: str,
        method: str,
        params: List[Any]
    ) -> Any:
        try:
            response: Response = ssn.post(
                f'{base_url}/json',
                json={
                    'method': method,
                    'params': params,
                    'id': 1
                }
            )

        except RequestException:
            LOGGER.exception("Can't connect to Deluge instance: ")
            raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

        if response.status_code in (401, 403):
            LOGGER.error(
                f"Failed to authenticate for Deluge instance: {response.text}"
            )
            raise CredentialInvalid

        if response.status_code == 404:
            LOGGER.error(
                f"Can't connect or version too low of Deluge instance: {response.text}"
            )
            raise ClientNotWorking(BrokenClientReason.VERSION_NOT_SUPPORTED)

        if not response.ok:
            LOGGER.error(
                f"Not connected to Deluge instance: {response.text}"
            )
            raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

        try:
            data = response.json()
        except ValueError:
            LOGGER.error(
                f"Deluge instance returned a non-JSON response: {response.text}"
            )
            raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

        if not isinstance(data, dict) or 'result' not in data:
            LOGGER.error(
                f"Deluge instance returned an unexpected response: {data}"
            )
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

        return data['result']

    @classmethod
    def _login(cls, base_url: str, password: Union[str, None]) -> Session:
        ssn = Session()

        authenticated = cls.__api_request(
            ssn, base_url,
            method='auth.login',
            params=[password or '']
        )
        if authenticated is not True:
            LOGGER.error("Failed to authenticate for Deluge instance")
            raise CredentialInvalid

        return ssn

    def _get_session(self) -> Session:
        if self._ssn is None:
            self._ssn = self._login(self._base_url, self._password)
        return self._ssn

    def _list_torrents(
        self,
        torrent_ids: Union[Collection[str], None]
    ) -> Dict[str, ClientTorrent]:
        ssn = self._get_session()

        torrents = self.__api_request(
            ssn, self._base_url,
            method='core.get_torrents_status',
            params=[
                {},
                [
                    'name', 'total_size', 'progress', 'download_payload_rate',
                    'state', 'download_location', 'is_finished'
                ]
            ]
        )
        if not isinstance(torrents, dict):
            LOGGER.error("Deluge returned invalid torrent statuses")
            # Session could've been expired
            self._ssn = None
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

        result: Dict[str, ClientTorrent] = {}
        for t_hash, torrent in torrents.items():
            if torrent_ids is not None and t_hash not in torrent_ids:
                continue

            deluge_state = torrent.get('state', '')
            speed = int(torrent.get('download_payload_rate', 0))
            state = self.state_mapping.get(deluge_state)
            if deluge_state == 'Paused' and torrent.get('is_finished'):
                state = DownloadState.SEEDING_STATE

            storage = None
            if torrent.get('download_location') and torrent.get('name'):
                storage = join_client_path(
                    torrent['download_location'], torrent['name']
                )

            result[t_hash] = {
                'state': state,
                'client_state': deluge_state,
                'is_stalled': (
                    deluge_state in ('Checking', 'Allocating')
                    or (deluge_state == 'Downloading' and speed == 0)
                ),
                'size': int(torrent.get('total_size', 0)),
                'progress': round(float(torrent.get('progress', 0)), 2),
                'speed': speed,
                'storage': storage,
                'folder': torrent.get('download_location') or None
            }

        return result

    def list_files(
        self,
        torrent_ids: Sequence[str]
    ) -> Iterator[Tuple[str, Union[List[str], None]]]:
        for batch in batched(torrent_ids, FILES_BATCH_SIZE):
            torrents = self.__api_request(
                self._get_session(), self._base_url,
                method='core.get_torrents_status',
                params=[{'id': batch}, ['files']]
            )
            if not isinstance(torrents, dict):
                # Session could've been expired
                self._ssn = None
                raise ClientNotWorking(
                    BrokenClientReason.FAILED_PROCESSING_RESPONSE
                )

            for torrent_id, torrent in torrents.items():
                files = None
                try:
                    files = [str(file['path']) for file in torrent['files']]
                except (KeyError, TypeError):
                    pass
                yield torrent_id, files
        return

    def add_download(
        self,
        download_link: str,
        target_folder: str,
        download_name: Union[str, None],
        torrent: Union[bytes, None] = None
    ) -> Tuple[str, bool]:
        ssn = self._get_session()
        options = {
            'download_location': target_folder,
            'add_paused': False
        }

        if torrent is not None:
            torrent_ids = parse_torrent(torrent).client_ids
            t_hash = self.__api_request(
                ssn, self._base_url,
                method='core.add_torrent_file',
                params=[
                    f'{torrent_ids[0]}.torrent',
                    b64encode(torrent).decode('ascii'),
                    options
                ]
            )

        else:
            infohash = get_magnet_infohash(download_link)
            torrent_ids = [infohash] if infohash else []

            if download_name is not None:
                download_link = filename_magnet_link.sub(
                    lambda _: download_name, download_link
                )

            t_hash = self.__api_request(
                ssn, self._base_url,
                method=(
                    'core.add_torrent_magnet'
                    if download_link.startswith('magnet:')
                    else 'core.add_torrent_url'
                ),
                params=[download_link, options]
            )

        if not isinstance(t_hash, str) or not t_hash:
            # Also fails when it was added already
            existing_id = self.find_torrent(torrent_ids)
            if existing_id is not None:
                return existing_id, True

            LOGGER.error("Deluge refused torrent")
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

        self._track(t_hash)
        return t_hash, False

    def delete_download(self, download_id: str, delete_files: bool) -> None:
        ssn = self._get_session()

        self.__api_request(
            ssn, self._base_url,
            method='core.remove_torrent',
            params=[download_id, delete_files]
        )
        self.forget_download(download_id)
        return

    def on_shutdown(self) -> None:
        if self._ssn is None:
            return

        ssn = self._get_session()
        try:
            self.__api_request(
                ssn, self._base_url,
                method='auth.delete_session',
                params=[]
            )
        finally:
            ssn.close()
        return

    @classmethod
    def test(
        cls,
        base_url: str,
        username: Union[str, None] = None,
        password: Union[str, None] = None,
        api_token: Union[str, None] = None
    ) -> None:
        cls._login(base_url, password).close()
        return
