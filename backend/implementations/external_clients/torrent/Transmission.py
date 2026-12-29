# -*- coding: utf-8 -*-

from base64 import b64encode
from random import randint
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

LOCAL_ERROR = 3
"The error code of a torrent when there's a problem with its files"


@ExternalClients.register_client(
    DownloadType.TORRENT, 'Transmission',
    (ECF.TITLE, ECF.ENABLED, ECF.BASE_URL, ECF.USERNAME, ECF.PASSWORD)
)
class Transmission(BaseTorrentClient):
    state_mapping = {
        0: DownloadState.PAUSED_STATE,        # Stopped
        1: DownloadState.DOWNLOADING_STATE,   # CheckWait
        2: DownloadState.DOWNLOADING_STATE,   # Checking
        3: DownloadState.QUEUED_STATE,        # DownloadWait
        4: DownloadState.DOWNLOADING_STATE,   # Downloading
        5: DownloadState.SEEDING_STATE,       # SeedWait (queued seeding)
        6: DownloadState.SEEDING_STATE        # Seeding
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
        params: Dict[str, Any]
    ) -> Response:
        """Make an API (RPC) request to a Transmission instance.

        Args:
            ssn (Session): The session to make the request with.
            base_url (str): Base URL of instance.
            method (str): The RPC method to execute.
            params (Dict[str, Any]): Any arguments to the method.

        Raises:
            ClientNotWorking: Can't connect to client or client returned
                unexpected result.

        Returns:
            Response: The server response to the request.
        """
        try:
            response = ssn.post(
                f"{base_url}/transmission/rpc",
                json={
                    "jsonrpc": "2.0",
                    "method": method,
                    "params": params,
                    "id": randint(1, 1_000_000)
                }
            )

        except RequestException:
            LOGGER.exception("Can't connect to Transmission instance: ")
            raise ClientNotWorking(BrokenClientReason.CONNECTION_ERROR)

        if response.status_code == 409:
            # We need to set the Session ID
            sid = response.headers.get('X-Transmission-Session-Id')
            if not sid:
                raise ClientNotWorking(
                    BrokenClientReason.FAILED_PROCESSING_RESPONSE
                )

            ssn.headers.update({'X-Transmission-Session-Id': sid})

            # Now that the Session ID is refreshed, try request again
            response = cls.__api_request(
                ssn, base_url,
                method, params
            )

        return response

    @classmethod
    def _login(
        cls,
        base_url: str,
        username: Union[str, None],
        password: Union[str, None]
    ) -> Session:
        """Login into Transmission client.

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

        if username and password:
            ssn.auth = (username, password)

        auth_request = cls.__api_request(
            ssn, base_url,
            method="session_get",
            params={
                "fields": ["rpc_version_semver"]
            }
        )

        if auth_request.status_code in (401, 403):
            LOGGER.error(
                f"Failed to authenticate for Transmission instance: {auth_request.text}"
            )
            raise CredentialInvalid

        elif not auth_request.ok:
            LOGGER.error(
                f"Not connected to Transmission instance: {auth_request.text}"
            )
            raise ClientNotWorking(BrokenClientReason.NOT_CLIENT_INSTANCE)

        rpc_version_semver = tuple(
            int(i)
            for i in auth_request.json()["result"][
                "rpc_version_semver"
            ].split(".")
        )
        if rpc_version_semver < (6, 0, 0):
            # Should be at least v4.1.0 (rpc_version_semver 6.0.0)
            raise ClientNotWorking(BrokenClientReason.VERSION_NOT_SUPPORTED)

        return ssn

    def _get_session(self) -> Session:
        if self._ssn is None:
            self._ssn = self._login(
                self._base_url, self._username, self._password
            )
        return self._ssn

    def __get_result(self, method: str, params: Dict[str, Any]) -> Any:
        """Make an API request and get the result from the response.

        Args:
            method (str): The RPC method to execute.
            params (Dict[str, Any]): Any arguments to the method.

        Raises:
            ClientNotWorking: Can't connect to client or client returned
                an error.
            CredentialInvalid: Credentials are invalid.

        Returns:
            Any: The result.
        """
        response = self.__api_request(
            self._get_session(), self._base_url,
            method, params
        )
        if response.status_code in (401, 403):
            raise CredentialInvalid

        try:
            result = response.json()["result"]
            if not isinstance(result, dict):
                raise ValueError
            return result

        except (KeyError, TypeError, ValueError):
            LOGGER.error(
                "Transmission instance returned an error for method %s",
                method
            )
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

    def _list_torrents(
        self,
        torrent_ids: Union[Collection[str], None]
    ) -> Dict[str, ClientTorrent]:
        params: Dict[str, Any] = {
            "fields": [
                "hash_string", "name", "total_size", "percent_done",
                "rate_download", "status", "error", "download_dir"
            ]
        }
        if torrent_ids is not None:
            params["ids"] = list(torrent_ids)

        result: Dict[str, ClientTorrent] = {}
        for torrent in self.__get_result(
            "torrent_get", params
        ).get("torrents", []):
            status = torrent.get("status", -1)
            speed = torrent.get("rate_download", 0)
            progress = torrent.get("percent_done", 0.0)

            state = self.state_mapping.get(status)
            if torrent.get("error", 0) == LOCAL_ERROR:
                # The other errors are about the trackers
                state = DownloadState.FAILED_STATE
            elif status == 0 and progress >= 1.0:
                # Stopped after finishing
                state = DownloadState.SEEDING_STATE

            storage = None
            if torrent.get("download_dir") and torrent.get("name"):
                storage = join_client_path(
                    torrent["download_dir"], torrent["name"]
                )

            result[torrent["hash_string"]] = {
                'state': state,
                'client_state': str(status),
                'is_stalled': (
                    # CheckWait, Checking, DownloadWait
                    status in (1, 2, 3)
                    # Downloading but zero rate
                    or (status == 4 and speed == 0)
                ),
                'size': int(torrent.get("total_size", 0)),
                'progress': round(progress * 100.0, 2),
                'speed': speed,
                'storage': storage,
                'folder': torrent.get("download_dir") or None
            }

        return result

    def list_files(
        self,
        torrent_ids: Sequence[str]
    ) -> Iterator[Tuple[str, Union[List[str], None]]]:
        for batch in batched(torrent_ids, FILES_BATCH_SIZE):
            for torrent in self.__get_result("torrent_get", {
                "fields": ["hash_string", "files"],
                "ids": batch
            }).get("torrents", []):
                files = None
                try:
                    files = [str(file["name"]) for file in torrent["files"]]
                except (KeyError, TypeError):
                    pass
                yield torrent["hash_string"], files
        return

    def add_download(
        self,
        download_link: str,
        target_folder: str,
        download_name: Union[str, None],
        torrent: Union[bytes, None] = None
    ) -> Tuple[str, bool]:
        params: Dict[str, Any] = {
            "paused": False,
            "download_dir": target_folder
        }
        if torrent is not None:
            params["metainfo"] = b64encode(torrent).decode("ascii")

        else:
            if download_name is not None:
                download_link = filename_magnet_link.sub(
                    lambda _: download_name, download_link
                )
            params["filename"] = download_link

        result = self.__get_result("torrent_add", params)
        is_duplicate = not result.get("torrent_added")
        added = result.get("torrent_added") or result.get("torrent_duplicate")
        if not added or not added.get("hash_string"):
            LOGGER.error("Transmission instance refused torrent")
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )

        t_hash = added["hash_string"]
        self._track(t_hash)
        return t_hash, is_duplicate

    def delete_download(self, download_id: str, delete_files: bool) -> None:
        self.__get_result(
            "torrent_remove",
            {
                "ids": [download_id],
                "delete_local_data": delete_files
            }
        )
        self.forget_download(download_id)
        return

    def on_shutdown(self) -> None:
        # Don't call the `session_close` method. That shuts down Transmission
        # itself, which stops all seeding.
        if self._ssn is not None:
            self._ssn.close()
            self._ssn = None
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
