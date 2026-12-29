# -*- coding: utf-8 -*-

"""
The manager of indexer clients and their base class
"""

from datetime import datetime
from email.utils import parsedate_to_datetime
from importlib import import_module
from os.path import basename, dirname, splitext
from typing import (Any, Callable, Dict, List, Mapping, Tuple, Type, TypeVar,
                    Union, cast)
from xml.etree.ElementTree import Element  # nosec B405 # only for typing

from typing_extensions import assert_never

import backend.implementations.indexer_clients as ic
from backend.base.custom_exceptions import (AddingIndexerForbidden,
                                            ClientNotWorking,
                                            CredentialInvalid, IndexerNotFound,
                                            InvalidKeyValue, KeyNotFound)
from backend.base.definitions import (ClientTestResult, Constants,
                                      DownloadType,
                                      GCDownloadService, IndexerClient,
                                      IndexerClientData, IndexerClientField,
                                      SearchResultData)
from backend.base.files import list_files
from backend.base.helpers import CommaList, force_prefix, normalize_base_url
from backend.base.logging import LOGGER
from backend.internals.db import get_db

ICF = IndexerClientField

OPTIONAL_FIELDS: Dict[IndexerClientField, Any] = {
    ICF.SKIP_VIP: False,
    ICF.MIN_SEARCH_INTERVAL: 0
}
"Fields that don't have to be given, and the value that is then used"

MAX_FEED_DIGITS = 18
"The maximum length of a number in a feed, such that it fits in the database"

MAX_SEARCH_INTERVAL = 3600 # seconds
"The maximum value of the minimum search interval"

MAX_TITLE_LENGTH = 500
"The maximum length of the title of a release. The rest is cut off."


def _validate_indexer_data(
    data: Mapping[str, Any],
    required_tokens: Tuple[IndexerClientField, ...]
) -> Dict[str, Any]:
    filtered_data: Dict[str, Any] = {}
    for key in ICF._member_map_.values():
        key = cast(ICF, key)

        if key not in required_tokens:
            filtered_data[key.value] = None
            continue

        if key in OPTIONAL_FIELDS and data.get(key.value) is None:
            filtered_data[key.value] = OPTIONAL_FIELDS[key]
            continue

        if key.value not in data:
            raise KeyNotFound(key.value)

        # Key is required and given, but value could still by anything.
        # Check value below.
        value = data[key.value]

        if key == ICF.TITLE:
            if not isinstance(value, str) and value:
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = value

        elif key == ICF.URL:
            if not isinstance(value, str) and value:
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = normalize_base_url(value)

        elif key == ICF.ENABLED:
            if not isinstance(value, bool):
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = value

        elif key == ICF.GC_SERVICE_PREFERENCE:
            if not isinstance(value, list):
                raise InvalidKeyValue(key.value, value)

            value = CommaList(value)

            available = [
                s.value
                for s in GCDownloadService._member_map_.values()
            ]

            for entry in value:
                if entry not in available:
                    raise InvalidKeyValue(key.value, value)

            for entry in available:
                if entry not in value:
                    raise InvalidKeyValue(key.value, value)

            filtered_data[key.value] = str(value)

        elif key == ICF.GC_AVOID_LARGE_DOWNLOADS:
            if not isinstance(value, bool):
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = value

        elif key == ICF.API_PATH:
            if not isinstance(value, str):
                raise InvalidKeyValue(key.value, value)
            value = value.rstrip('/')
            if value:
                filtered_data[key.value] = force_prefix(value, '/')
            else:
                filtered_data[key.value] = value

        elif key == ICF.API_KEY:
            if not isinstance(value, str):
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = value

        elif key == ICF.CATEGORIES:
            if not isinstance(value, list):
                raise InvalidKeyValue(key.value, value)

            value = CommaList(value)
            for entry in value:
                if not (
                    isinstance(entry, str) and entry.isdigit()
                    or isinstance(entry, int)
                ):
                    raise InvalidKeyValue(key.value, value)

            filtered_data[key.value] = str(value)

        elif key == ICF.SKIP_VIP:
            if not isinstance(value, bool):
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = value

        elif key == ICF.MIN_SEARCH_INTERVAL:
            if (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not 0 <= value <= MAX_SEARCH_INTERVAL
            ):
                raise InvalidKeyValue(key.value, value)
            filtered_data[key.value] = value

        else:
            assert_never(key)

    return filtered_data


# region Reading Feeds
def clean_feed_title(title: Union[str, None]) -> str:
    """Limit the title of an item in a feed to what a title could reasonably be.
    Extracting data from very long ones, or from ones with a lot of whitespace,
    takes extremely long.

    Args:
        title (Union[str, None]): The title, if there is one.

    Returns:
        str: The title, without repeated whitespace.
    """
    return ' '.join((title or '').split())[:MAX_TITLE_LENGTH].strip()


def parse_feed_number(value: Union[str, None]) -> Union[int, None]:
    """Get a number from the feed of an indexer.

    Args:
        value (Union[str, None]): The value in the feed.

    Returns:
        Union[int, None]: The number, or `None` if it's not a sensible one.
    """
    value = (value or '').strip()
    if value.isascii() and value.isdigit() and len(value) <= MAX_FEED_DIGITS:
        return int(value)
    return None


def parse_feed_date(value: Union[str, None]) -> Union[datetime, None]:
    """Get a date from the feed of an indexer.

    Args:
        value (Union[str, None]): The value in the feed.

    Returns:
        Union[datetime, None]: The date without timezone, or `None` if the
            format isn't recognised.
    """
    value = (value or '').strip()
    for parser in (parsedate_to_datetime, datetime.fromisoformat):
        try:
            return parser(value).replace(tzinfo=None)
        except (IndexError, OverflowError, TypeError, ValueError):
            continue
    return None


def process_quietly(
    processor: Callable[[Element], Union[SearchResultData, None]],
    item: Element
) -> Union[SearchResultData, None]:
    """Process an item from the feed of an indexer. An item that can't be
    processed is skipped, so that the others can still be used.

    Args:
        processor (Callable[[Element], Union[SearchResultData, None]]): The
            function that processes the item.
        item (Element): The item.

    Returns:
        Union[SearchResultData, None]: The result, if there is one.
    """
    try:
        return processor(item)
    except Exception:
        LOGGER.exception("Skipping item of indexer that can't be processed: ")
        return None


# region Base Indexer Client
class BaseIndexerClient(IndexerClient):
    @property
    def id(self) -> int:
        return self._id

    @property
    def title(self) -> str:
        return self._title

    def __load_instance_variables(self, data: Dict[str, Any]) -> None:
        self._enabled: bool = data['enabled']
        self._title: str = data['title']
        self._url: str = data['url']

        self._gc_service_preference: Union[CommaList, None] = None
        if data["gc_service_preference"] is not None:
            self._gc_service_preference = CommaList(
                data["gc_service_preference"]
            )
        self._gc_avoid_large_downloads: Union[bool, None] = data[
            "gc_avoid_large_downloads"
        ]

        self._api_path: Union[str, None] = data["api_path"]
        self._api_key: Union[str, None] = data["api_key"]
        self._categories: Union[CommaList, None] = None
        if data["categories"] is not None:
            self._categories = CommaList(data["categories"])

        self._skip_vip: Union[bool, None] = data["skip_vip"]
        self._min_search_interval: Union[int, None] = data[
            "min_search_interval"
        ]

        return

    def __init__(self, indexer_id: int) -> None:
        self._id = indexer_id
        data = get_db().execute("""
            SELECT
                enabled,
                title, url,
                gc_service_preference, gc_avoid_large_downloads,
                api_path, api_key, categories,
                skip_vip, min_search_interval
            FROM indexer_clients
            WHERE id = ?
            LIMIT 1;
            """,
            (indexer_id,)
        ).fetchone()

        self.__load_instance_variables(data)
        return

    def get_indexer_data(self) -> IndexerClientData:
        return {
            'id': self._id,
            'enabled': self._enabled,
            'download_type': self.download_type.value,
            'client_type': self.client_type,
            'required_tokens': [rt.value for rt in self.required_tokens],
            'title': self._title,
            'url': self._url,
            'gc_service_preference': self._gc_service_preference,
            'gc_avoid_large_downloads': self._gc_avoid_large_downloads,
            'api_path': self._api_path,
            'api_key': (
                Constants.CREDENTIAL_REPLACEMENT
                if self._api_key else
                self._api_key
            ),
            'categories': self._categories,
            'skip_vip': self._skip_vip,
            'min_search_interval': self._min_search_interval
        }

    def unmask_secrets(self, data: Mapping[str, Any]) -> Dict[str, Any]:
        """Undo the masking of the API key, if it was not changed.

        Args:
            data (Mapping[str, Any]): The data, possibly with a masked API key.

        Returns:
            Dict[str, Any]: A copy of the data with the actual API key.
        """
        result = dict(data)
        if result.get(ICF.API_KEY.value) == Constants.CREDENTIAL_REPLACEMENT:
            result[ICF.API_KEY.value] = self._api_key
        return result

    def update_indexer(self, data: Mapping[str, Any]) -> None:
        LOGGER.info(f"Updating indexer {self._id}")
        data = self.unmask_secrets(data)
        filtered_data = _validate_indexer_data(data, self.required_tokens)

        # Raises exception on fail
        self.test(**filtered_data)

        get_db().execute("""
            UPDATE indexer_clients
            SET
                enabled = :enabled,
                title = :title,
                url = :url,
                gc_service_preference = :gc_service_preference,
                gc_avoid_large_downloads = :gc_avoid_large_downloads,
                api_path = :api_path,
                api_key = :api_key,
                categories = :categories,
                skip_vip = :skip_vip,
                min_search_interval = :min_search_interval
            WHERE id = :id;
            """,
            {
                **filtered_data,
                "id": self._id
            }
        )

        self.__load_instance_variables(filtered_data)

        return

    def delete_indexer(self) -> None:
        LOGGER.info(f'Deleting indexer {self.id}')
        get_db().execute(
            "DELETE FROM indexer_clients WHERE id = ?;",
            (self.id,)
        )
        return


# region Clients
IndexerClientType = TypeVar(
    "IndexerClientType",
    bound=IndexerClient
)


class IndexerClients:
    clients: Dict[DownloadType, Dict[str, Type[IndexerClient]]] = {
        dt: {}
        for dt in DownloadType
    }

    @classmethod
    def register_client(
        cls,
        download_type: DownloadType,
        client_type: str,
        required_tokens: Tuple[IndexerClientField, ...],
        allow_multiple_instances: bool
    ):
        """Register an indexer client.

        ```
        @IndexerClients.register_client(
            DownloadType.TORRENT, 'ProductName',
            (ICF.TITLE, ICF.ENABLED, ICF.URL),
            allow_multiple_instances=True
        )
        class ProductName(IndexerClient):
            ...
        ```

        Args:
            download_type (DownloadType): The protocol that the client supplies
                downloads for.
            client_type (str): The name of the indexer client (e.g. 'Torznab').
            required_tokens (Tuple[IndexerClientField, ...]): The fields that
                the client needs.
            allow_multiple_instances (bool): Allow this client to be added
                multiple times. For something like Torznab, you want that. For
                something like GC, you don't want to allow that.

        Raises:
            RuntimeError: An indexer client with the given client type is
                already registered for the download type.
        """
        def wrapper(
            client_class: Type[IndexerClientType]
        ) -> Type[IndexerClientType]:
            if client_type in cls.clients[download_type]:
                raise RuntimeError(
                    f"Indexer client with client type {client_type} "
                    f"(download type {download_type.name}) "
                    "registered multiple times"
                )
            cls.clients[download_type][client_type] = client_class
            client_class.download_type = download_type
            client_class.client_type = client_type
            client_class.required_tokens = required_tokens
            client_class.allow_multiple_instances = allow_multiple_instances
            return client_class
        return wrapper

    @staticmethod
    def trigger_client_registration() -> None:
        """
        Import the implementations of the indexer clients in the sub-folders,
        automatically making them register themselves.
        """
        for file in sorted(
            list_files(
                dirname(ic.__file__ or ''),
                (".py",)
            ),
            key=lambda f: f.lower()
        ):
            if file.endswith("__init__.py"):
                continue

            foldername = basename(dirname(file))
            filename = splitext(basename(file))[0]
            module_path = f"{ic.__name__}.{foldername}.{filename}"
            import_module(module_path)
        return

    @classmethod
    def test(
        cls,
        download_type: DownloadType,
        client_type: str,
        url: str,
        indexer_id: Union[int, None] = None,
        **extra_fields: Any
    ) -> ClientTestResult:
        """Test whether an indexer client is supported, working and available.

        Args:
            download_type (DownloadType): The protocol that the client supplies
                downloads for.

            client_type (str): The client type of the client, as supplied when
                they registered to this class.

            url (str): The url on which the indexer is available.

            indexer_id (Union[int, None], optional): The ID of the indexer that
                is being edited. Its stored API key is used for a masked one.
                Defaults to None.

            extra_fields (kwargs, optional): Extra fields and their values,
                possibly used by the indexer during testing.

        Raises:
            KeyNotFound: One of the required keys was not found.
            InvalidKeyValue: One of the parameters has an invalid argument.
            IndexerNotFound: The ID does not link to any indexer.

        Returns:
            ClientTestResult: Whether the test was successful.
        """
        try:
            type_clients = cls.clients[download_type]
        except KeyError:
            raise InvalidKeyValue('download_type', download_type)

        try:
            ClientClass = type_clients[client_type]
        except KeyError:
            raise InvalidKeyValue('client_type', client_type)

        if indexer_id is not None:
            extra_fields = cast(
                BaseIndexerClient, cls.get_client(indexer_id)
            ).unmask_secrets(extra_fields)

        filtered_data = _validate_indexer_data(
            {'url': url, **extra_fields},
            ClientClass.required_tokens
        )

        try:
            ClientClass.test(**filtered_data)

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
        url: str,
        **extra_fields: Any
    ) -> IndexerClient:
        """Add an indexer client.

        Args:
            download_type (DownloadType): The protocol that the client supplies
                downloads for.

            client_type (str): The client type of the client, as supplied when
                they registered to this class.

            enabled (bool): Whether the indexer is enabled or not.

            title (str): The title to give the indexer.

            url (str): The url on which the indexer is available.

            extra_fields (kwargs, optional): Extra fields and their values,
                possibly used by the indexer.

        Raises:
            KeyNotFound: One of the required keys was not found.
            InvalidKeyValue: One of the parameters has an invalid argument.
            AddingIndexerForbidden: Not allowed to add another instance of this
                indexer client.
            ClientNotWorking: Can't connect to client.
            CredentialInvalid: Credentials are invalid.

        Returns:
            IndexerClient: The new client.
        """
        try:
            type_clients = cls.clients[download_type]
        except KeyError:
            raise InvalidKeyValue('download_type', download_type)

        try:
            ClientClass = type_clients[client_type]
        except KeyError:
            raise InvalidKeyValue('client_type', client_type)

        cursor = get_db()
        if not ClientClass.allow_multiple_instances:
            cursor.execute("""
                SELECT 1
                FROM indexer_clients
                WHERE download_type = ?
                    AND client_type = ?
                LIMIT 1;
                """,
                (download_type, client_type)
            )
            if cursor.exists():
                raise AddingIndexerForbidden(download_type, client_type)

        data = {
            'enabled': enabled,
            'title': title,
            'url': url,
            **extra_fields
        }
        LOGGER.info(
            f"Adding indexer: {download_type=}, {client_type=}, {title=}"
        )
        filtered_data = _validate_indexer_data(
            data,
            ClientClass.required_tokens
        )

        # Raises exception on fail
        ClientClass.test(**filtered_data)

        filtered_data.update({
            'download_type': ClientClass.download_type.value,
            'client_type': client_type
        })

        indexer_id = cursor.execute(
            """
            INSERT INTO indexer_clients(
                enabled,
                download_type, client_type,
                title, url,
                gc_service_preference, gc_avoid_large_downloads,
                api_path, api_key, categories,
                skip_vip, min_search_interval
            ) VALUES (
                :enabled,
                :download_type, :client_type,
                :title, :url,
                :gc_service_preference, :gc_avoid_large_downloads,
                :api_path, :api_key, :categories,
                :skip_vip, :min_search_interval
            );
            """,
            filtered_data
        ).lastrowid
        return cls.get_client(indexer_id)

    @classmethod
    def get_all_data(cls) -> List[IndexerClientData]:
        """Get a list of all data of the indexer clients.

        Returns:
            List[IndexerClientData]: The list of all data of the indexer clients.
        """
        clients = get_db().execute("""
            SELECT id, download_type, client_type
            FROM indexer_clients
            ORDER BY title, id;
        """).fetchall()

        result: List[IndexerClientData] = []
        for client in clients:
            ClientClass = (cls
                .clients[DownloadType(client["download_type"])]
                [client["client_type"]]
            )
            result.append(
                ClientClass(client["id"]).get_indexer_data()
            )

        return result

    @classmethod
    def get_all_clients(cls) -> List[IndexerClient]:
        """Get a list of all indexer clients.

        Returns:
            List[IndexerClient]: The list of all indexer clients.
        """
        clients = get_db().execute("""
            SELECT download_type, client_type, id
            FROM indexer_clients
            ORDER BY title, id;
        """).fetchall()

        return [
            cls.clients[DownloadType(client[0])][client[1]](client[2])
            for client in clients
        ]

    @classmethod
    def get_client(cls, indexer_id: int) -> IndexerClient:
        """Get an indexer client based on its ID.

        Args:
            indexer_id (int): The ID of the indexer client.

        Raises:
            IndexerNotFound: The ID does not link to any client.

        Returns:
            IndexerClient: The client.
        """
        client = get_db().execute("""
            SELECT download_type, client_type
            FROM indexer_clients
            WHERE id = ?
            LIMIT 1;
            """,
            (indexer_id,)
        ).fetchone()

        if not client:
            raise IndexerNotFound(indexer_id)

        return cls.clients[DownloadType(client[0])][client[1]](indexer_id)
