# -*- coding: utf-8 -*-

from time import sleep, time
from typing import Any, Collection, Dict, Iterator, List, Sequence, Tuple, Union

from requests import Response
from requests.exceptions import RequestException

from backend.base.custom_exceptions import ClientNotWorking, CredentialInvalid
from backend.base.definitions import (BrokenClientReason, DownloadState,
                                      DownloadType,
                                      ExternalClientField as ECF)
from backend.base.helpers import Session
from backend.base.logging import LOGGER
from backend.implementations.external_client_manager import (
    BaseTorrentClient, ClientTorrent, ExternalClients, filename_magnet_link)
from backend.implementations.torrent_file import (get_magnet_infohash,
                                                  parse_torrent)


@ExternalClients.register_client(
    DownloadType.TORRENT, 'qBittorrent',
    (
        ECF.TITLE, ECF.ENABLED,
        ECF.BASE_URL, ECF.USERNAME, ECF.PASSWORD,
        ECF.CATEGORY
    )
)
class qBittorrent(BaseTorrentClient):
    state_mapping = {
        'queuedDL': DownloadState.QUEUED_STATE,

        'pausedDL': DownloadState.PAUSED_STATE,
        'stoppedDL': DownloadState.PAUSED_STATE,

        'checkingDL': DownloadState.DOWNLOADING_STATE,
        'metaDL': DownloadState.DOWNLOADING_STATE,
        'forcedMetaDL': DownloadState.DOWNLOADING_STATE,
        'checkingResumeData': DownloadState.DOWNLOADING_STATE,
        'downloading': DownloadState.DOWNLOADING_STATE,
        'forcedDL': DownloadState.DOWNLOADING_STATE,
        'stalledDL': DownloadState.DOWNLOADING_STATE,
        'allocating': DownloadState.DOWNLOADING_STATE,
        'moving': DownloadState.DOWNLOADING_STATE,
        'checkingUP': DownloadState.DOWNLOADING_STATE,

        'queuedUP': DownloadState.SEEDING_STATE,
        'uploading': DownloadState.SEEDING_STATE,
        'forcedUP': DownloadState.SEEDING_STATE,
        'stalledUP': DownloadState.SEEDING_STATE,

        # Finished seeding. Named 'stoppedUP' since v5.
        'pausedUP': DownloadState.IMPORTING_STATE,
        'stoppedUP': DownloadState.IMPORTING_STATE,

        'error': DownloadState.FAILED_STATE,
        'missingFiles': DownloadState.FAILED_STATE
    }

    stalled_states = ('metaDL', 'forcedMetaDL', 'stalledDL', 'checkingDL')

    def __init__(self, client_id: int) -> None:
        super().__init__(client_id)

        self._ssn: Union[Session, None] = None
        self._login_timeout: Union[int, None] = None
        self.last_api_call: float = 0.0
        return

    @staticmethod
    def _login(
        base_url: str,
        username: Union[str, None],
        password: Union[str, None]
    ) -> Session:
        """Login into qBittorrent client.

        Args:
            base_url (str): Base URL of instance.
            username (Union[str, None]): Username to access client, if set.
            password (Union[str, None]): Password to access client, if set.

        Raises:
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Returns:
            Session: Request session that is logged in.
        """
        ssn = Session()

        if username or password:
            params = {
                'username': username or '',
                'password': password or ''
            }

            try:
                auth_request = ssn.post(
                    f'{base_url}/api/v2/auth/login',
                    data=params
                )

            except RequestException:
                LOGGER.exception("Can't connect to qBittorrent instance: ")
                raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

            if auth_request.status_code == 404:
                LOGGER.error(
                    f"Can't connect or version too low of qBittorrent instance: {auth_request.text}"
                )
                # Should be at least v4.1
                raise ClientNotWorking(BrokenClientReason.VERSION_NOT_SUPPORTED)

            if auth_request.status_code == 401:
                # Older versions return code 200 without a cookie
                LOGGER.error("Failed to authenticate for qBittorrent instance")
                raise CredentialInvalid

            if not auth_request.ok:
                LOGGER.error(
                    f"Not connected to qBittorrent instance: {auth_request.text}"
                )
                raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

            auth_success = auth_request.headers.get('set-cookie') is not None

            if not auth_success:
                LOGGER.error(
                    f"Failed to authenticate for qBittorrent instance: {auth_request.text}"
                )
                raise CredentialInvalid

            return ssn

        try:
            version_request = ssn.get(f'{base_url}/api/v2/app/version')

        except RequestException:
            LOGGER.exception("Can't connect to qBittorrent instance: ")
            raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

        if version_request.status_code == 404:
            LOGGER.error(
                f"Can't connect or version too low of qBittorrent instance: {version_request.text}"
            )
            raise ClientNotWorking(BrokenClientReason.VERSION_NOT_SUPPORTED)

        if version_request.status_code in (401, 403):
            LOGGER.error(
                f"Authentication required for qBittorrent instance: {version_request.text}"
            )
            raise CredentialInvalid

        if not version_request.ok:
            LOGGER.error(
                f"Not connected to qBittorrent instance: {version_request.text}"
            )
            raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

        return ssn

    def _get_session(self) -> Session:
        if self._ssn is None or self._login_timeout is None:
            self._ssn = self._login(
                self._base_url, self._username, self._password
            )
            try:
                self._login_timeout = int(self._ssn.get(
                    f'{self.base_url}/api/v2/app/preferences'
                ).json()["web_ui_session_timeout"])

            except RequestException:
                LOGGER.exception("Can't connect to qBittorrent instance: ")
                raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

            except (KeyError, TypeError, ValueError):
                raise ClientNotWorking(
                    BrokenClientReason.FAILED_PROCESSING_RESPONSE
                )
            self.last_api_call = time()

        elif self.last_api_call + self._login_timeout < time():
            self._ssn = self._login(
                self._base_url, self._username, self._password
            )
            self.last_api_call = time()

        return self._ssn

    def __api_request(
        self,
        method: str,
        endpoint: str,
        **kwargs: Any
    ) -> Response:
        """Make an API request. Logs in again if the session is not valid
        anymore, e.g. because the client restarted.

        Args:
            method (str): The HTTP method.
            endpoint (str): The endpoint, relative to the base of the API.
            **kwargs (Any): Passed to the request.

        Raises:
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Returns:
            Response: The response, which could have any status code.
        """
        for is_last_try in (False, True):
            ssn = self._get_session()
            try:
                response = ssn.request(
                    method,
                    f'{self.base_url}/api/v2/{endpoint}',
                    **kwargs
                )

            except RequestException:
                LOGGER.exception("Can't connect to qBittorrent instance: ")
                raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

            if response.status_code != 403:
                break

            self._ssn = None
            if is_last_try:
                raise CredentialInvalid

        self.last_api_call = time()
        return response

    def _list_torrents(
        self,
        torrent_ids: Union[Collection[str], None]
    ) -> Dict[str, ClientTorrent]:
        params = {}
        if torrent_ids is not None:
            params['hashes'] = '|'.join(torrent_ids)

        response = self.__api_request('GET', 'torrents/info', params=params)
        try:
            if not response.ok:
                raise ValueError

            result: Dict[str, ClientTorrent] = {}
            for torrent in response.json():
                storage = torrent.get('content_path') or None
                folder = torrent.get('save_path') or None
                for shared_folder in (folder, torrent.get('download_path')):
                    if (
                        storage and shared_folder
                        and storage.rstrip('/\\')
                            == shared_folder.rstrip('/\\')
                    ):
                        # Multiple files without a folder. The path is the
                        # folder that all other downloads are in too. It's
                        # another one as long as the torrent isn't complete.
                        storage, folder = None, shared_folder

                    elif storage and shared_folder and torrent.get('name'):
                        # For a folder with only one file, the path is the
                        # file. Only the folder of the torrent itself is
                        # certain to not be used by others.
                        own_folder = '/'.join((
                            shared_folder.replace('\\', '/').rstrip('/'),
                            torrent['name']
                        ))
                        if storage.replace('\\', '/').startswith(
                            own_folder + '/'
                        ):
                            storage = storage[:len(own_folder)]

                result[torrent['hash']] = {
                    'state': self.state_mapping.get(torrent['state']),
                    'client_state': torrent['state'],
                    'is_stalled': torrent['state'] in self.stalled_states,
                    'size': torrent['total_size'],
                    'progress': round(torrent['progress'] * 100, 2),
                    'speed': torrent['dlspeed'],
                    'storage': storage,
                    'folder': folder
                }
            return result

        except (AttributeError, KeyError, TypeError, ValueError):
            LOGGER.error("qBittorrent instance returned unexpected response")
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

    def list_files(
        self,
        torrent_ids: Sequence[str]
    ) -> Iterator[Tuple[str, Union[List[str], None]]]:
        for torrent_id in torrent_ids:
            response = self.__api_request(
                'GET', 'torrents/files', params={'hash': torrent_id}
            )
            if response.status_code == 404:
                continue

            files = None
            try:
                if response.ok:
                    files = [str(file['name']) for file in response.json()]
            except (KeyError, TypeError, ValueError):
                pass
            yield torrent_id, files
        return

    @staticmethod
    def __is_added(response: Response) -> bool:
        """Check whether the client accepted a torrent.

        Args:
            response (Response): The response to adding a torrent.

        Returns:
            bool: Whether the torrent was accepted.
        """
        if not response.ok:
            return False

        try:
            result = response.json()
        except ValueError:
            # Older versions return 'Ok.' or 'Fails.'
            return not response.text.strip().lower().startswith('fail')

        if not isinstance(result, dict) or 'failure_count' not in result:
            return True
        return bool(
            result.get('success_count')
            or result.get('pending_count')
        )

    def add_download(
        self,
        download_link: str,
        target_folder: str,
        download_name: Union[str, None],
        torrent: Union[bytes, None] = None
    ) -> Tuple[str, bool]:
        # (None, value) makes it a form field instead of a file
        files: Dict[str, Any] = {
            'savepath': (None, target_folder)
        }
        if self._category:
            files['category'] = (None, self._category)

        if torrent is not None:
            torrent_ids = parse_torrent(torrent).client_ids
            files['torrents'] = (
                f'{torrent_ids[0]}.torrent',
                torrent,
                'application/x-bittorrent'
            )
            # Ensures that torrent with multiple files has its own folder
            files['contentLayout'] = (None, 'Original')

        else:
            infohash = get_magnet_infohash(download_link)
            if infohash is None:
                LOGGER.error("Magnet link doesn't have a valid infohash")
                raise ClientNotWorking(
                    BrokenClientReason.FAILED_PROCESSING_RESPONSE
                )
            torrent_ids = [infohash]

            if download_name is not None:
                download_link = filename_magnet_link.sub(
                    lambda _: download_name, download_link
                )
            files['urls'] = (None, download_link)

        response = self.__api_request('POST', 'torrents/add', files=files)

        if not self.__is_added(response):
            # Also fails when it was added already
            existing_id = self.find_torrent(torrent_ids)
            if existing_id is not None:
                return existing_id, True

            LOGGER.error(
                "qBittorrent instance refused torrent with code %d",
                response.status_code
            )
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

        torrent_id = torrent_ids[0]
        if len(torrent_ids) > 1:
            # Hybrid torrent, so depends on the client what is used as the ID
            for _ in range(5):
                existing_id = self.find_torrent(torrent_ids)
                if existing_id is not None:
                    torrent_id = existing_id
                    break
                sleep(1.0)

        self._track(torrent_id)
        return torrent_id, False

    def delete_download(self, download_id: str, delete_files: bool) -> None:
        self.__api_request(
            'POST', 'torrents/delete',
            data={
                'hashes': download_id,
                'deleteFiles': delete_files
            }
        )
        self.forget_download(download_id)
        return

    def on_shutdown(self) -> None:
        if (
            self._login_timeout is not None
            and self.last_api_call + self._login_timeout < time()
        ):
            ssn = self._get_session()
            try:
                ssn.post(f'{self._base_url}/api/v2/auth/logout')

            except RequestException:
                LOGGER.exception("Can't connect to qBittorrent instance: ")
                raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)
        return

    @classmethod
    def test(
        cls,
        base_url: str,
        username: Union[str, None] = None,
        password: Union[str, None] = None,
        api_token: Union[str, None] = None
    ) -> None:
        cls._login(base_url, username, password).close()
        return
