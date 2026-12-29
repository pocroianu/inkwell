# -*- coding: utf-8 -*-

"""
The manager of external download clients and their base class
"""

from abc import abstractmethod
from importlib import import_module
from os.path import basename, dirname, splitext
from re import IGNORECASE, compile
from sqlite3 import IntegrityError
from time import time
from typing import (Any, Collection, Dict, Iterator, List, Mapping, Sequence,
                    Tuple, Type, TypedDict, TypeVar, Union, cast)

import backend.implementations.external_clients as ec
from backend.base.custom_exceptions import (ClientNotWorking,
                                            CredentialInvalid,
                                            ExternalClientDownloading,
                                            ExternalClientNotFound,
                                            InvalidKeyValue, KeyNotFound)
from backend.base.definitions import (ClientTestResult, Constants,
                                      DownloadState, DownloadType,
                                      ExternalClientField,
                                      ExternalDownloadClient,
                                      ExternalDownloadClientData,
                                      ExternalDownloadStatus)
from backend.base.files import list_files
from backend.base.helpers import normalize_base_url
from backend.base.logging import LOGGER
from backend.internals.db import get_db
from backend.internals.settings import Settings

ECF = ExternalClientField
filename_magnet_link = compile(r'(?<=&dn=).*?(?=&)', IGNORECASE)


FILES_BATCH_SIZE = 50
"The amount of torrents to ask the files of in one request"

SECRET_FIELDS = (ECF.PASSWORD.value, ECF.API_TOKEN.value)


def _mask_secrets(data: Mapping[str, Any]) -> Dict[str, Any]:
    """Replace the secrets in the data of a client, so that it can be shown.

    Args:
        data (Mapping[str, Any]): The data of the client.

    Returns:
        Dict[str, Any]: A copy of the data without the secrets.
    """
    return {
        k: Constants.CREDENTIAL_REPLACEMENT if v and k in SECRET_FIELDS else v
        for k, v in data.items()
    }


# region Base External Client
class BaseExternalClient(ExternalDownloadClient):
    @property
    def id(self) -> int:
        return self._id

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def title(self) -> str:
        return self._title

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def username(self) -> Union[str, None]:
        return self._username

    @property
    def password(self) -> Union[str, None]:
        return self._password

    @property
    def api_token(self) -> Union[str, None]:
        return self._api_token

    @property
    def category(self) -> Union[str, None]:
        return self._category

    def __init__(self, client_id: int) -> None:
        self._id = client_id
        data = get_db().execute("""
            SELECT
                enabled,
                download_type, client_type,
                title, base_url,
                username, password, api_token,
                category
            FROM external_download_clients
            WHERE id = ?
            LIMIT 1;
            """,
            (client_id,)
        ).fetchone()
        self._enabled = data['enabled']
        self._title = data['title']
        self._base_url = data['base_url']
        self._username = data['username']
        self._password = data['password']
        self._api_token = data['api_token']
        self._category = data['category']
        return

    def get_client_data(self) -> ExternalDownloadClientData:
        return cast(ExternalDownloadClientData, _mask_secrets({
            'id': self._id,
            'enabled': self._enabled,
            'download_type': self.download_type.value,
            'client_type': self.client_type,
            'required_tokens': [rt.value for rt in self.required_tokens],
            'title': self._title,
            'base_url': self._base_url,
            'username': self._username,
            'password': self._password,
            'api_token': self._api_token,
            'category': self._category
        }))

    def unmask_secrets(self, data: Mapping[str, Any]) -> Dict[str, Any]:
        """Undo the masking of secrets, for the ones that were not changed.

        Args:
            data (Mapping[str, Any]): The data, possibly with masked secrets.

        Returns:
            Dict[str, Any]: A copy of the data with the actual secrets.
        """
        stored = {
            ECF.PASSWORD.value: self._password,
            ECF.API_TOKEN.value: self._api_token
        }
        return {
            k: (
                stored[k]
                if k in stored and v == Constants.CREDENTIAL_REPLACEMENT else
                v
            )
            for k, v in data.items()
        }

    def update_client(self, data: Mapping[str, Any]) -> None:
        cursor = get_db()
        if cursor.execute(
            "SELECT 1 FROM download_queue WHERE external_client_id = ? LIMIT 1;",
            (self.id,)
        ).fetchone() is not None:
            raise ExternalClientDownloading(self.id)

        data = self.unmask_secrets(data)
        filtered_data: Dict[str, Any] = {}
        for key in ECF._member_map_.values():
            if key in self.required_tokens and key.value not in data:
                raise KeyNotFound(key.value)

            if (
                key in (ECF.TITLE, ECF.ENABLED, ECF.BASE_URL)
                and data[key.value] is None
            ):
                raise InvalidKeyValue(key.value, None)

            if key == ECF.BASE_URL:
                if not isinstance(data[key.value], str):
                    raise InvalidKeyValue(key.value, data[key.value])
                filtered_data[key.value] = normalize_base_url(data[key.value])

            elif key == ECF.ENABLED:
                if not isinstance(data[key.value], bool):
                    raise InvalidKeyValue(key.value, data[key.value])
                filtered_data[key.value] = data[key.value]

            elif key in self.required_tokens:
                if not isinstance(data[key.value], str):
                    raise InvalidKeyValue(key.value, data[key.value])
                filtered_data[key.value] = data[key.value]

            else:
                filtered_data[key.value] = None

        if (
            filtered_data[ECF.USERNAME.value] is not None
            and filtered_data[ECF.PASSWORD.value] is None
        ):
            # Username given but not password
            raise InvalidKeyValue(
                ECF.PASSWORD.value,
                filtered_data[ECF.PASSWORD.value]
            )

        # Raises exception on fail
        self.test(
            filtered_data[ECF.BASE_URL.value],
            filtered_data[ECF.USERNAME.value],
            filtered_data[ECF.PASSWORD.value],
            filtered_data[ECF.API_TOKEN.value]
        )

        cursor.execute("""
            UPDATE external_download_clients
            SET
                enabled = :enabled,
                title = :title,
                base_url = :base_url,
                username = :username,
                password = :password,
                api_token = :api_token,
                category = :category
            WHERE id = :id;
            """,
            {
                **filtered_data,
                "id": self._id
            }
        )
        self._enabled = filtered_data[ECF.ENABLED.value]
        self._title = filtered_data[ECF.TITLE.value]
        self._base_url = filtered_data[ECF.BASE_URL.value]
        self._username = filtered_data[ECF.USERNAME.value]
        self._password = filtered_data[ECF.PASSWORD.value]
        self._api_token = filtered_data[ECF.API_TOKEN.value]
        self._category = filtered_data[ECF.CATEGORY.value]

        return

    def delete_client(self) -> None:
        try:
            get_db().execute(
                "DELETE FROM external_download_clients WHERE id = ?;",
                (self.id,)
            )

        except IntegrityError:
            raise ExternalClientDownloading(self._id)

        return


# region Base Torrent Client
class ClientTorrent(TypedDict):
    "The status of a torrent, as reported by the client"

    state: Union[DownloadState, None]
    "The state of the torrent, or `None` if the state is not known to us"

    client_state: str
    "The state as named by the client"

    is_stalled: bool
    "Whether the torrent should be downloading, but is making no progress"

    size: int
    progress: float
    speed: float

    storage: Union[str, None]
    """
    The path to the file/folder of the torrent itself, so NOT the folder that
    it's in. `None` if the torrent doesn't have its own file/folder.
    """

    folder: Union[str, None]
    """
    The path to the folder that the files of the torrent are in, which could be
    shared with other torrents. What `list_files()` gives is relative to it.
    """


def join_client_path(folder: str, name: str) -> str:
    """Join two parts of a path on the system of an external client, which could
    be on a different OS.

    Args:
        folder (str): The folder.
        name (str): The name of the file or folder in it.

    Returns:
        str: The complete path.
    """
    separator = '\\' if '\\' in folder and '/' not in folder else '/'
    return folder.rstrip('/\\') + separator + name


class BaseTorrentClient(BaseExternalClient):
    "Keeps track of torrents in a client"

    MISSING_TIMEOUT = 600.0 # seconds
    """
    Clients could need some time before showing an added torrent, or all of them
    after a restart. A torrent is only seen as removed after it was missing for
    this long, not counting the time that the client wasn't working.
    """

    IS_STORAGE_CERTAIN = True
    """
    Whether everything of a torrent is always in the file/folder that the client
    reports. If not, files could be renamed to something outside of it.
    """

    MAX_LISTING_GAP = 120.0 # seconds
    "Maximum time between two listings that counts as missing"

    def __init__(self, client_id: int) -> None:
        super().__init__(client_id)

        self.last_update: float = 0.0
        self.last_listing: Union[float, None] = None
        self.statuses: Dict[str, Union[ExternalDownloadStatus, None]] = {}
        self.fail_timestamps: Dict[str, Union[float, None]] = {}
        self.missing_times: Dict[str, float] = {}
        self.settings = Settings()
        return

    @abstractmethod
    def _list_torrents(
        self,
        torrent_ids: Union[Collection[str], None]
    ) -> Dict[str, ClientTorrent]:
        """Get the torrents that are in the client.

        Args:
            torrent_ids (Union[Collection[str], None]): Only get the torrents
                with these IDs. Supply `None` to get all torrents.

        Raises:
            ClientNotWorking: Can't connect to client or got an unexpected
                response.
            CredentialInvalid: Credentials are invalid.

        Returns:
            Dict[str, ClientTorrent]: The torrent IDs mapped to their data.
        """
        ...

    @abstractmethod
    def list_files(
        self,
        torrent_ids: Sequence[str]
    ) -> Iterator[Tuple[str, Union[List[str], None]]]:
        """Get the files of torrents, including any renames that the user did in
        the client. Only makes a request when the next result is needed.

        Args:
            torrent_ids (Sequence[str]): The IDs of the torrents.

        Raises:
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Yields:
            Iterator[Tuple[str, Union[List[str], None]]]: The torrent ID with
                the paths relative to the folder of the torrent, or `None` if
                the client can't tell. Torrents that are gone are left out.
        """
        ...

    def _track(self, torrent_id: str) -> None:
        """Start keeping track of the status of a torrent.

        Args:
            torrent_id (str): The ID of the torrent.
        """
        self.missing_times.pop(torrent_id, None)
        self.fail_timestamps[torrent_id] = None
        # Force update on next request
        self.last_update = 0.0
        self.statuses[torrent_id] = {} # type: ignore
        return

    def _update_statuses(self) -> None:
        tracked_ids = list(self.statuses)
        if not tracked_ids:
            self.last_update = time()
            return

        previous_listing, self.last_listing = self.last_listing, None
        torrents = self._list_torrents(tracked_ids)
        self.last_listing = time()
        time_passed = 0.0
        if previous_listing is not None:
            time_passed = min(
                max(self.last_listing - previous_listing, 0.0),
                self.MAX_LISTING_GAP
            )

        for t_id in tracked_ids:
            torrent = torrents.get(t_id)
            if torrent is None:
                missing_time = self.missing_times.get(t_id)
                if missing_time is None:
                    LOGGER.warning(
                        "Torrent %s is not in client %s at the moment",
                        t_id, self.title
                    )
                    missing_time = 0.0
                else:
                    missing_time += time_passed
                self.missing_times[t_id] = missing_time

                if missing_time < self.MISSING_TIMEOUT:
                    self.statuses[t_id] = {} # type: ignore
                else:
                    self.statuses[t_id] = None
                continue

            self.missing_times.pop(t_id, None)

            state = torrent['state']
            if state is None:
                # Never import or remove based on something we don't understand
                LOGGER.warning(
                    "Torrent client %s reports unknown state '%s'",
                    self.title, torrent['client_state']
                )
                state = DownloadState.DOWNLOADING_STATE

            if torrent['is_stalled'] and state != DownloadState.FAILED_STATE:
                fail_timestamp = self.fail_timestamps.get(t_id)
                if fail_timestamp is None:
                    self.fail_timestamps[t_id] = time()
                    state = DownloadState.DOWNLOADING_STATE

                else:
                    timeout = self.settings.sv.failing_download_timeout
                    if timeout and time() - fail_timestamp > timeout:
                        state = DownloadState.FAILED_STATE
            else:
                self.fail_timestamps[t_id] = None

            self.statuses[t_id] = {
                'size': torrent['size'],
                'progress': torrent['progress'],
                'speed': torrent['speed'],
                'state': state,
                'storage': torrent['storage']
            }

        self.last_update = time()
        return

    def find_torrent(self, torrent_ids: Sequence[str]) -> Union[str, None]:
        """Check whether a torrent is already in the client. If so, start
        keeping track of it.

        Args:
            torrent_ids (Sequence[str]): The IDs that the client could be using
                for the torrent.

        Raises:
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Returns:
            Union[str, None]: The ID that the client uses for the torrent, or
                `None` if it's not in the client.
        """
        torrents = self._list_torrents(torrent_ids)
        for torrent_id in torrent_ids:
            if torrent_id in torrents:
                self._track(torrent_id)
                return torrent_id
        return None

    def get_all_torrents(self) -> Dict[str, ClientTorrent]:
        """Get all torrents in the client, also the ones that aren't ours.

        Raises:
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Returns:
            Dict[str, ClientTorrent]: The torrent IDs mapped to their data.
        """
        return self._list_torrents(None)

    def get_download(
        self,
        download_id: str
    ) -> Union[ExternalDownloadStatus, None]:
        if download_id not in self.statuses:
            self._track(download_id)

        if (
            self.last_update + Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL
            < time()
        ):
            self._update_statuses()

        return self.statuses.get(download_id, {}) # type: ignore

    def forget_download(self, download_id: str) -> None:
        """Stop keeping track of a torrent. The torrent itself is not touched.

        Args:
            download_id (str): The ID of the torrent.
        """
        self.statuses.pop(download_id, None)
        self.fail_timestamps.pop(download_id, None)
        self.missing_times.pop(download_id, None)
        return


# region Clients
ExternalDownloadClientType = TypeVar(
    "ExternalDownloadClientType",
    bound=ExternalDownloadClient
)


class ExternalClients:
    clients: Dict[DownloadType, Dict[str, Type[ExternalDownloadClient]]] = {
        dt: {}
        for dt in DownloadType
    }
    instances: Dict[int, ExternalDownloadClient] = {}

    @classmethod
    def register_client(
        cls,
        download_type: DownloadType,
        client_type: str,
        required_tokens: Tuple[ExternalClientField, ...]
    ):
        """Register an external download client.

        ```
        @ExternalClients.register_client(
            DownloadType.TORRENT, 'ProductName',
            (ECF.TITLE, ECF.BASE_URL, ECF.USERNAME, ECF.PASSWORD)
        )
        class ProductName(ExternalDownloadClient):
            ...
        ```

        Args:
            download_type (DownloadType): The protocol that the client handles.
            client_type (str): The product name of the client (e.g. 'qBittorrent').
            required_tokens (Tuple[ExternalClientField, ...]): The fields that
                the client needs.

        Raises:
            RuntimeError: An external client with the given client type is
                already registered for the download type.
        """
        def wrapper(
            client_class: Type[ExternalDownloadClientType]
        ) -> Type[ExternalDownloadClientType]:
            if client_type in cls.clients[download_type]:
                raise RuntimeError(
                    f"External client with client type {client_type} "
                    f"(download type {download_type.name}) "
                    "registered multiple times"
                )
            cls.clients[download_type][client_type] = client_class
            client_class.download_type = download_type
            client_class.client_type = client_type
            client_class.required_tokens = required_tokens
            return client_class
        return wrapper

    @staticmethod
    def trigger_client_registration() -> None:
        """Import the implementations of the external download clients in the
        sub-folders, automatically making them register themselves.
        """
        for file in sorted(
            list_files(
                dirname(ec.__file__ or ''),
                (".py",)
            ),
            key=lambda f: f.lower()
        ):
            if file.endswith("__init__.py"):
                continue

            foldername = basename(dirname(file))
            filename = splitext(basename(file))[0]
            module_path = f"{ec.__name__}.{foldername}.{filename}"
            import_module(module_path)
        return

    @classmethod
    def disconnect_clients(cls) -> None:
        """Run the shutdown handler of all connected clients.
        """
        LOGGER.debug("Disconnecting external clients")
        for client in cls.instances.values():
            try:
                client.on_shutdown()
            except ClientNotWorking:
                # It's okay if we can't communicate,
                # as we're shutting down anyway
                pass
        return

    @classmethod
    def test(
        cls,
        download_type: DownloadType,
        client_type: str,
        base_url: str,
        username: Union[str, None],
        password: Union[str, None],
        api_token: Union[str, None],
        client_id: Union[int, None] = None
    ) -> ClientTestResult:
        """Test whether an external client is supported, working and available.

        Args:
            download_type (DownloadType): The protocol that the client handles.

            client_type (str): The client type of the client, as supplied when
                they registered to this class.

            base_url (str): The base URL of the client.

            username (Union[str, None]): The username to use when authenticating
                to the client.
                Allowed to be `None` if not applicable.

            password (Union[str, None]): The password to use when authenticating
                to the client.
                Allowed to be `None` if not applicable.

            api_token (Union[str, None]): The api token to use when authenticating
                to the client.
                Allowed to be `None` if not applicable.

            client_id (Union[int, None], optional): The ID of the client that is
                being edited. Its stored secrets are used for the masked ones.
                Defaults to None.

        Raises:
            InvalidKeyValue: One of the parameters has an invalid argument.
            ExternalClientNotFound: The ID does not link to any client.

        Returns:
            ClientTestResult: Whether the test was successful.
        """
        if client_id is not None:
            secrets = cast(
                BaseExternalClient, cls.get_client(client_id)
            ).unmask_secrets({'password': password, 'api_token': api_token})
            password = secrets['password']
            api_token = secrets['api_token']

        try:
            type_clients = cls.clients[download_type]
        except KeyError:
            raise InvalidKeyValue('download_type', download_type)

        try:
            type_clients[client_type].test(
                normalize_base_url(base_url),
                username,
                password,
                api_token
            )

        except KeyError:
            raise InvalidKeyValue('client_type', client_type)

        except ClientNotWorking as e:
            return ClientTestResult({
                'success': False,
                'description': e.reason.value
            })

        except CredentialInvalid:
            return ClientTestResult({
                'success': False,
                'description': 'invalid_credentials'
            })

        else:
            return ClientTestResult({
                'success': True,
                'description': None
            })

    @classmethod
    def add(
        cls,
        download_type: DownloadType,
        client_type: str,
        enabled: bool,
        title: str,
        base_url: str,
        username: Union[str, None],
        password: Union[str, None],
        api_token: Union[str, None],
        category: Union[str, None]
    ) -> ExternalDownloadClient:
        """Add an external client.

        Args:
            download_type (DownloadType): The protocol that the client handles.

            client_type (str): The client type of the client, as supplied when
                they registered to this class.

            enabled (bool): Whether the client is enabled or not.

            title (str): The title to give the client.

            base_url (str): The base URL of the client.

            username (Union[str, None]): The username to use when authenticating
                to the client.
                Allowed to be `None` if not applicable.

            password (Union[str, None]): The password to use when authenticating
                to the client.
                Allowed to be `None` if not applicable.

            api_token (Union[str, None]): The api token to use when authenticating
                to the client.
                Allowed to be `None` if not applicable.

            category (Union[str, None]): The category to give the downloads.
                Allowed to be `None` if not applicable.

        Raises:
            InvalidKeyValue: One of the parameters has an invalid argument.
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Returns:
            ExternalDownloadClient: The new client.
        """
        if not isinstance(enabled, bool):
            raise InvalidKeyValue('enabled', enabled)

        if title is None:
            raise InvalidKeyValue('title', title)

        if base_url is None:
            raise InvalidKeyValue('base_url', base_url)

        if username is not None and password is None:
            raise InvalidKeyValue('password', password)

        try:
            type_clients = cls.clients[download_type]
        except KeyError:
            raise InvalidKeyValue('download_type', download_type)

        try:
            ClientClass = type_clients[client_type]
        except KeyError:
            raise InvalidKeyValue('client_type', client_type)

        ClientClass.test(
            normalize_base_url(base_url),
            username,
            password,
            api_token
        )

        allowed_keys = [
            rt.value
            for rt in ClientClass.required_tokens
        ]
        data = {
            'enabled': enabled,
            'title': title,
            'base_url': normalize_base_url(base_url),
            'username': username,
            'password': password,
            'api_token': api_token,
            'category': category
        }
        data = {
            k: v if k in allowed_keys else None
            for k, v in data.items()
        }
        data.update({
            'download_type': ClientClass.download_type.value,
            'client_type': client_type
        })

        client_id = get_db().execute(
            """
            INSERT INTO external_download_clients(
                enabled,
                download_type, client_type,
                title, base_url,
                username, password, api_token,
                category
            ) VALUES (
                :enabled,
                :download_type, :client_type,
                :title, :base_url,
                :username, :password, :api_token,
                :category
            );
            """,
            data
        ).lastrowid
        return cls.get_client(client_id)

    @classmethod
    def get_clients(cls) -> List[ExternalDownloadClientData]:
        """Get a list of all external clients.

        Returns:
            List[ExternalDownloadClientData]: The list with all external clients.
        """
        result = cast(List[ExternalDownloadClientData], [
            {
                **_mask_secrets(client),
                "required_tokens": [
                    rt.value
                    for rt in cls.clients
                    [DownloadType(client["download_type"])]
                    [client["client_type"]]
                    .required_tokens
                ]
            }
            for client in get_db().execute("""
                SELECT
                    id, enabled,
                    download_type, client_type,
                    title, base_url,
                    username, password, api_token,
                    category
                FROM external_download_clients
                ORDER BY title, id;
                """
            ).fetchalldict()
        ])
        return result

    @classmethod
    def get_client(cls, client_id: int) -> ExternalDownloadClient:
        """Get an external client based on its ID.

        Args:
            client_id (int): The ID of the external client.

        Raises:
            ExternalClientNotFound: The ID does not link to any client.

        Returns:
            ExternalDownloadClient: The client.
        """
        if client_id in cls.instances:
            return cls.instances[client_id]

        client_types = get_db().execute("""
            SELECT download_type, client_type
            FROM external_download_clients
            WHERE id = ?
            LIMIT 1;
            """,
            (client_id,)
        ).fetchone()

        if not client_types:
            raise ExternalClientNotFound(client_id)

        cls.instances[client_id] = (cls
            .clients
            [DownloadType(client_types[0])]
            [client_types[1]]
            (client_id)
        )
        return cls.instances[client_id]

    @classmethod
    def get_all_torrent_clients(cls) -> List[BaseTorrentClient]:
        """Get all torrent clients, including the ones that are disabled.

        Returns:
            List[BaseTorrentClient]: The clients.
        """
        client_ids = get_db().execute(
            "SELECT id FROM external_download_clients WHERE download_type = ?;",
            (DownloadType.TORRENT.value,)
        ).fetchall()
        return [
            cast(BaseTorrentClient, cls.get_client(client[0]))
            for client in client_ids
        ]

    @classmethod
    def get_least_used_client(
        cls,
        download_type: DownloadType
    ) -> ExternalDownloadClient:
        """Get the least used client of a specific download type that is enabled.

        Args:
            download_type (DownloadType): The download type to get the client
                for.

        Raises:
            ExternalClientNotFound: No client of the specified type was found
                or all of them are disabled.

        Returns:
            ExternalDownloadClient: The least used client.
        """
        least_used_id = get_db().execute("""
            SELECT clients.id
            FROM external_download_clients clients
            LEFT JOIN download_queue queue
            ON clients.id = queue.external_client_id
            WHERE clients.download_type = ?
                AND clients.enabled = 1
            GROUP BY clients.id
            ORDER BY COUNT(queue.id)
            LIMIT 1;
            """,
            (download_type.value,)
        ).exists()

        if least_used_id:
            return cls.get_client(least_used_id)

        raise ExternalClientNotFound(-1)

    @classmethod
    def delete_client(cls, client_id: int) -> None:
        """Delete a client.

        Args:
            client_id (int): The ID of the client.

        Raises:
            ExternalClientNotFound: The ID does not link to any client.
            ExternalClientDownloading: There is a download using the client.
        """
        cls.get_client(client_id).delete_client()

        if client_id in cls.instances:
            cls.instances[client_id].on_shutdown()
            del cls.instances[client_id]

        return
