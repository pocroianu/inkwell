# -*- coding: utf-8 -*-

"""
Fetching and safely reading .torrent files
"""

from base64 import b32decode
from binascii import Error as BinasciiError, unhexlify
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from hashlib import sha1, sha256
from re import compile
from threading import Lock
from time import monotonic, time
from typing import Any, Dict, List, Tuple, Union
from urllib.parse import parse_qs, urljoin, urlsplit

from requests import RequestException, Response, Session as RSession

from backend.base.custom_exceptions import EnqueuingDownloadFailure
from backend.base.definitions import Constants, EnqueuingDownloadFailureReason
from backend.base.helpers import redact_url, sanitize_filename
from backend.base.logging import LOGGER

EDFR = EnqueuingDownloadFailureReason

MAX_TORRENT_SIZE = 32 * 1024 * 1024
"The maximum size in bytes that a .torrent file is allowed to be"

MAX_TORRENT_REDIRECTS = 5
"The maximum amount of redirects followed when fetching a .torrent file"

MAX_TORRENT_FETCH_TIME = 120.0 # seconds
"The maximum time that receiving the body of a .torrent file can take"

MAX_BENCODE_DEPTH = 64
"The maximum nesting of lists and dictionaries in a .torrent file"

ACCESS_DENIED_COOLDOWN = 86400.0 # seconds
"How long a release isn't requested again after the indexer refused it"

FETCH_FAILED_COOLDOWN = 900.0 # seconds
"How long a release isn't requested again after its download failed"

DEFAULT_RATE_LIMIT_PAUSE = 300.0 # seconds
"How long to leave an indexer alone if it doesn't tell how long it wants"

MAX_RATE_LIMIT_PAUSE = 86400.0 # seconds
"The maximum time that an indexer can request to be left alone"

bencode_int_regex = compile(rb'-?\d+')


class InvalidTorrent(ValueError):
    "The data is not a (supported) torrent file"


# region Parsing
class _BencodeReader:
    """
    A strict bencode decoder. Used instead of the `bencoding` library because
    that one can't tell which exact bytes a value was decoded from (needed for
    the infohash) and has no protection against malicious input.
    """

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.info_span: Union[Tuple[int, int], None] = None
        return

    def read(self) -> Any:
        """Decode the data.

        Raises:
            InvalidTorrent: Data is malformed.

        Returns:
            Any: The decoded data.
        """
        value, end = self.__read_value(0, 0)
        if self.data[end:].strip():
            raise InvalidTorrent("Trailing data")
        return value

    def __read_int(self, start: int, terminator: bytes) -> Tuple[int, int]:
        # Limit range such that huge numbers aren't converted
        end = self.data.find(terminator, start, start + 24)
        if end == -1 or not bencode_int_regex.fullmatch(self.data[start:end]):
            raise InvalidTorrent("Invalid integer")
        return int(self.data[start:end]), end + 1

    def __read_bytes(self, start: int) -> Tuple[bytes, int]:
        length, start = self.__read_int(start, b':')
        end = start + length
        if length < 0 or end > len(self.data):
            raise InvalidTorrent("Invalid string length")
        return self.data[start:end], end

    def __read_value(self, start: int, depth: int) -> Tuple[Any, int]:
        if depth > MAX_BENCODE_DEPTH:
            raise InvalidTorrent("Nested too deep")

        token = self.data[start:start + 1]
        if token == b'i':
            return self.__read_int(start + 1, b'e')

        if token.isdigit():
            return self.__read_bytes(start)

        pos = start + 1
        if token == b'l':
            result_list: List[Any] = []
            while self.data[pos:pos + 1] != b'e':
                value, pos = self.__read_value(pos, depth + 1)
                result_list.append(value)
            return result_list, pos + 1

        if token == b'd':
            result: Dict[bytes, Any] = {}
            while self.data[pos:pos + 1] != b'e':
                key, value_start = self.__read_bytes(pos)
                value, pos = self.__read_value(value_start, depth + 1)
                if key in result:
                    # Clients could disagree on which one counts
                    raise InvalidTorrent("Duplicate key")
                result[key] = value
                if depth == 0 and key == b'info':
                    self.info_span = (value_start, pos)
            return result, pos + 1

        raise InvalidTorrent("Invalid token or unexpected end")


@dataclass(frozen=True)
class TorrentFile:
    content: bytes
    "The exact contents of the .torrent file"

    infohash: str
    "The v1 infohash, as lowercase hex"

    infohash_v2: Union[str, None]
    """
    The v2 infohash truncated to the length of a v1 one, for hybrid torrents.
    Some clients use this as the ID of the torrent.
    """

    name: str
    "The name of the file/folder, safe to use as a filename"

    private: bool
    "Whether the torrent is only allowed to use its own trackers"

    files: List[str]
    "Relative filepaths, safe to use, starting with the root folder if any"

    size: int
    "Total size of the files in bytes"

    @property
    def client_ids(self) -> List[str]:
        "The IDs that a torrent client could be using for this torrent"
        return [self.infohash] + (
            [self.infohash_v2] if self.infohash_v2 else []
        )


def _safe_name(name: Any) -> str:
    """Turn the name of a file or folder in a torrent into a name that never
    refers to something outside of the folder that it's in.

    Args:
        name (Any): The raw value.

    Raises:
        InvalidTorrent: Value isn't a string.

    Returns:
        str: The name, or an empty string if nothing usable is left.
    """
    if not isinstance(name, bytes):
        raise InvalidTorrent("Invalid name")

    text = ''.join(
        c
        for c in name.decode('utf-8', 'replace')
        if c.isprintable()
    ).replace('/', '_').replace('\\', '_').strip()
    return '' if text in ('.', '..') else text


def parse_torrent(content: bytes) -> TorrentFile:
    """Read a .torrent file.

    Args:
        content (bytes): The contents of the .torrent file.

    Raises:
        InvalidTorrent: The data is malformed, not a torrent file or a torrent
            file that's only usable with the v2 protocol.

    Returns:
        TorrentFile: The information about the torrent.
    """
    reader = _BencodeReader(content)
    data = reader.read()

    if not isinstance(data, dict) or not isinstance(data.get(b'info'), dict):
        raise InvalidTorrent("No info in torrent")
    assert reader.info_span is not None
    info: Dict[bytes, Any] = data[b'info']

    if not isinstance(info.get(b'pieces'), bytes):
        raise InvalidTorrent("Not a v1 or hybrid torrent")

    raw_info = content[slice(*reader.info_span)]
    infohash = sha1(raw_info, usedforsecurity=False).hexdigest()
    infohash_v2 = None
    if info.get(b'meta version') == 2:
        infohash_v2 = sha256(raw_info).hexdigest()[:40]

    root = _safe_name(info.get(b'name.utf-8', info.get(b'name')))
    size = 0
    files: List[str] = []
    entries = info.get(b'files')
    if entries is None:
        # Single file torrent
        entries = [{b'path': None, b'length': info.get(b'length')}]
    if not isinstance(entries, list) or not entries:
        raise InvalidTorrent("Invalid file list")

    for entry in entries:
        if not isinstance(entry, dict):
            raise InvalidTorrent("Invalid file entry")

        length = entry.get(b'length')
        if not isinstance(length, int) or length < 0:
            raise InvalidTorrent("Invalid file length")

        path = entry.get(b'path.utf-8', entry.get(b'path')) or []
        if not isinstance(path, list):
            raise InvalidTorrent("Invalid file path")

        attributes = entry.get(b'attr')
        if isinstance(attributes, bytes) and b'p' in attributes:
            # Padding file
            continue

        size += length
        files.append('/'.join(filter(bool, (
            root or infohash, *(_safe_name(part) for part in path)
        ))))

    return TorrentFile(
        content=content,
        infohash=infohash,
        infohash_v2=infohash_v2,
        name=sanitize_filename(root, True) or infohash,
        private=info.get(b'private') == 1,
        files=files,
        size=size
    )


# region Fetching
class _FetchCooldowns:
    """
    Remembers what releases an indexer refused, so that it isn't asked for the
    same release over and over (which private trackers punish).
    """

    def __init__(self) -> None:
        self.__lock = Lock()
        self.__entries: Dict[
            str, Tuple[float, EnqueuingDownloadFailureReason]
        ] = {}
        return

    def set(
        self,
        key: str,
        reason: EnqueuingDownloadFailureReason,
        duration: float
    ) -> None:
        now = monotonic()
        with self.__lock:
            self.__entries = {
                k: v
                for k, v in self.__entries.items()
                if v[0] > now
            }
            self.__entries[key] = (now + duration, reason)
        return

    def get(self, key: str) -> Union[EnqueuingDownloadFailureReason, None]:
        with self.__lock:
            entry = self.__entries.get(key)
        if entry is None or entry[0] <= monotonic():
            return None
        return entry[1]

    def clear(self) -> None:
        with self.__lock:
            self.__entries.clear()
        return


fetch_cooldowns = _FetchCooldowns()


class TorrentFetchFailure(EnqueuingDownloadFailure):
    "Failed to fetch the torrent file"

    def __init__(
        self,
        reason: EnqueuingDownloadFailureReason,
        status_code: Union[int, None] = None,
        retry_after: Union[float, None] = None
    ) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.retry_after = retry_after
        return


def parse_retry_after(value: Union[str, None]) -> float:
    """Get the amount of seconds to wait from a Retry-After header.

    Args:
        value (Union[str, None]): The value of the header, if given.

    Returns:
        float: The amount of seconds. A default if the header isn't usable.
    """
    seconds = DEFAULT_RATE_LIMIT_PAUSE
    value = (value or '').strip()
    if value.isascii() and value.isdigit():
        seconds = float(value[:9])

    elif value:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time()
        except (TypeError, ValueError, OverflowError):
            pass

    return min(max(seconds, 1.0), MAX_RATE_LIMIT_PAUSE)


def _read_body(response: Response) -> bytes:
    """Read the response body, without reading more than allowed.

    Args:
        response (Response): The (streaming) response.

    Raises:
        InvalidTorrent: The body is too large or too slow.
        RequestException: Connection failed.

    Returns:
        bytes: The body.
    """
    body = bytearray()
    deadline = monotonic() + MAX_TORRENT_FETCH_TIME
    for chunk in response.iter_content(64 * 1024):
        body += chunk
        if len(body) > MAX_TORRENT_SIZE:
            raise InvalidTorrent("Torrent file too large")
        if monotonic() > deadline:
            raise InvalidTorrent("Receiving torrent file takes too long")
    return bytes(body)


def fetch_torrent(url: str) -> Union[TorrentFile, str]:
    """Fetch a .torrent file. Makes exactly one attempt, because repeating a
    failed request can hurt the account on a private tracker.

    Args:
        url (str): The HTTP(S) URL to the torrent file, or to something that
            redirects to one or to a magnet link.

    Raises:
        TorrentFetchFailure: The torrent couldn't be fetched, or the response
            isn't a torrent.

    Returns:
        Union[TorrentFile, str]: The torrent, or the magnet link that the URL
            redirected to.
    """
    # Not the Session from helpers as that one retries, logs the full URL on
    # failure and reads the complete body of error responses.
    with RSession() as session:
        session.headers.update({"User-Agent": Constants.DEFAULT_USERAGENT})

        for _ in range(MAX_TORRENT_REDIRECTS + 1):
            if urlsplit(url).scheme.lower() not in ('http', 'https'):
                LOGGER.warning("Torrent link has unsupported protocol")
                raise TorrentFetchFailure(EDFR.LINK_BROKEN)

            try:
                with session.get(
                    url,
                    stream=True,
                    allow_redirects=False,
                    timeout=Constants.REQUEST_TIMEOUT
                ) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers['Location'])
                        if url.lower().startswith('magnet:?'):
                            return url
                        continue

                    status = response.status_code
                    if status != 200:
                        LOGGER.warning(
                            "Fetching torrent from %s returned with code %d",
                            redact_url(url), status
                        )

                    if status == 429:
                        raise TorrentFetchFailure(
                            EDFR.LINK_RATE_LIMITED, status,
                            parse_retry_after(
                                response.headers.get('Retry-After')
                            )
                        )

                    if status in (401, 403, 406):
                        raise TorrentFetchFailure(
                            EDFR.LINK_ACCESS_DENIED, status
                        )

                    if status != 200:
                        raise TorrentFetchFailure(EDFR.LINK_BROKEN, status)

                    body = _read_body(response)
                    if body.startswith(b'magnet:?'):
                        return body.decode('utf-8', 'replace').strip()
                    return parse_torrent(body)

            except InvalidTorrent as e:
                LOGGER.warning(
                    "Response from %s is not a usable torrent: %s",
                    redact_url(url), e
                )
                raise TorrentFetchFailure(EDFR.LINK_BROKEN) from None

            except (RequestException, ValueError) as e:
                # Message of exception contains the URL, so only log the type
                LOGGER.warning(
                    "Fetching torrent from %s failed: %s",
                    redact_url(url), e.__class__.__name__
                )
                raise TorrentFetchFailure(EDFR.LINK_BROKEN) from None

    LOGGER.warning("Too many redirects when fetching torrent")
    raise TorrentFetchFailure(EDFR.LINK_BROKEN)


# region Magnet Links
def get_magnet_infohash(magnet_link: str) -> Union[str, None]:
    """Get the v1 infohash from a magnet link.

    Args:
        magnet_link (str): The magnet link.

    Returns:
        Union[str, None]: The infohash as lowercase hex, or `None` if there
            isn't a valid one.
    """
    for topic in parse_qs(urlsplit(magnet_link).query).get('xt', []):
        if not topic.lower().startswith('urn:btih:'):
            continue

        infohash = topic[9:]
        try:
            if len(infohash) == 40:
                return unhexlify(infohash).hex()
            if len(infohash) == 32:
                return b32decode(infohash.upper()).hex()
        except (BinasciiError, ValueError):
            pass

    return None
