# -*- coding: utf-8 -*-

"""
Finding out which files in the library belong to a torrent, so that they're not
changed while the torrent should keep seeding.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from os import stat
from os.path import exists, isdir, realpath
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING, Dict, Iterable, List, Set, Tuple
from weakref import WeakKeyDictionary

from backend.base.custom_exceptions import (ClientNotWorking,
                                            CredentialInvalid,
                                            FileUsedByTorrent)
from backend.base.helpers import force_suffix
from backend.base.logging import LOGGER
from backend.implementations.external_client_manager import ExternalClients
from backend.implementations.remote_mapping import RemoteMappings
from backend.internals.settings import Settings

if TYPE_CHECKING:
    from backend.implementations.external_client_manager import \
        BaseTorrentClient

UPDATE_INTERVAL = 10.0 # seconds
"How long the answer of a client is reused"

RETRY_INTERVAL = 60.0 # seconds
"How long to wait before trying a client again that couldn't be reached"

MAX_OWN_FILES = 10_000
"The maximum amount of files to remember that we made ourselves"


# region Own Files
_own_files: OrderedDict[Tuple[int, int], None] = OrderedDict()
_own_files_lock = Lock()


def _file_id(filepath: str) -> Tuple[int, int]:
    file_stat = stat(filepath)
    return file_stat.st_dev, file_stat.st_ino


def register_own_files(filepaths: Iterable[str]) -> None:
    """Remember that files were just made by us, so they can't belong to a
    torrent. Only matters for when it's not possible to ask the client.

    Args:
        filepaths (Iterable[str]): The files.
    """
    with _own_files_lock:
        for filepath in filepaths:
            try:
                file_id = _file_id(filepath)
            except OSError:
                continue
            _own_files[file_id] = None
            _own_files.move_to_end(file_id)
        while len(_own_files) > MAX_OWN_FILES:
            _own_files.popitem(last=False)
    return


def _is_own_file(filepath: str) -> bool:
    try:
        return _file_id(filepath) in _own_files
    except OSError:
        return False


def _is_hardlinked(filepath: str) -> bool:
    try:
        file_stat = stat(filepath)
    except OSError:
        return False
    return not isdir(filepath) and file_stat.st_nlink > 1


# region Torrents
@dataclass
class ClientFiles:
    "What we know about the files of the torrents in a client"

    paths: Set[str] = field(default_factory=set)
    "The files and folders of the torrents"

    names: Set[Tuple[str, str]] = field(default_factory=set)
    """
    The last two parts of the paths that we can't find, most likely because a
    remote mapping is missing
    """

    is_known: bool = False
    "Whether the client ever gave an answer"

    is_complete: bool = False
    "Whether it's certain that all files of all torrents are known"

    update_after: float = 0.0


_client_files: WeakKeyDictionary[BaseTorrentClient, ClientFiles] = \
    WeakKeyDictionary()
_client_files_lock = Lock()


def _split_path(path: str) -> List[str]:
    return [part for part in path.replace('\\', '/').split('/') if part]


def _get_client_files(client: BaseTorrentClient) -> ClientFiles:
    """Get the files of the torrents in a client. If it can't be reached, then
    the last known files are used.

    Args:
        client (BaseTorrentClient): The client.

    Returns:
        ClientFiles: The files.
    """
    known = _client_files.setdefault(client, ClientFiles())
    if monotonic() < known.update_after:
        return known

    try:
        storage_paths = client.get_storage_paths()

    except (ClientNotWorking, CredentialInvalid):
        LOGGER.warning(
            "Can't ask torrent client %s which files it's using", client.title
        )
        known.is_complete = False
        known.update_after = monotonic() + RETRY_INTERVAL
        return known

    known.paths, known.names = set(), set()
    known.is_known, known.is_complete = True, True
    for storage_path in storage_paths:
        if storage_path is None:
            known.is_complete = False
            continue

        local_path = RemoteMappings.remote_to_local(client.id, storage_path)
        if exists(local_path):
            known.paths.add(realpath(local_path))
        else:
            parts = _split_path(storage_path)
            if len(parts) > 1:
                known.names.add((parts[-2], parts[-1]))

    known.update_after = monotonic() + UPDATE_INTERVAL
    return known


def _is_used(filepath: str, files: ClientFiles) -> bool:
    """Whether a file or folder is (in) a file or folder of a torrent, or has
    one in it."""
    real_path = realpath(filepath)
    parts = _split_path(real_path)
    return (
        real_path in files.paths
        or any(str(p) in files.paths for p in Path(real_path).parents)
        or any(pair in files.names for pair in zip(parts, parts[1:]))
        or isdir(real_path) and any(
            path.startswith(force_suffix(real_path))
            for path in files.paths
        )
    )


# region Checking
def get_protected_files(filepaths: Iterable[str]) -> Dict[str, str]:
    """Find the files that should not be renamed, moved, converted, deleted or
    changed because torrents should keep seeding.

    When a client can't be reached, what it told before is used. Files with
    hardlinks are refused then too, and if an enabled client hasn't told
    anything yet, then all files that we didn't just make are.

    Args:
        filepaths (Iterable[str]): The files (and folders) to check.

    Returns:
        Dict[str, str]: The files that should be left alone, mapped to the
            explanation for the user.
    """
    filepaths = list(filepaths)
    if not filepaths or not Settings().sv.keep_torrents_seeding:
        return {}

    result: Dict[str, str] = {}
    with _client_files_lock:
        for client in ExternalClients.get_all_torrent_clients():
            files = _get_client_files(client)
            for filepath in filepaths:
                if filepath in result:
                    continue

                if _is_used(filepath, files):
                    result[filepath] = (
                        f"The file belongs to a torrent in {client.title}. "
                        "It's not changed because 'Keep torrents seeding' is on"
                    )

                elif (
                    not files.is_complete
                    and not _is_own_file(filepath)
                    and (
                        _is_hardlinked(filepath)
                        or (not files.is_known and client.enabled)
                    )
                ):
                    result[filepath] = (
                        "Can't check whether the file belongs to a torrent, "
                        f"because {client.title} didn't tell all of its files. "
                        "Make sure that the torrent client works, or disable "
                        "it in the settings"
                    )
    return result


def refuse_protected_files(filepaths: Iterable[str]) -> None:
    """Make sure that files can be changed.

    Args:
        filepaths (Iterable[str]): The files (and folders).

    Raises:
        FileUsedByTorrent: At least one of the files should be left alone.
    """
    protected = get_protected_files(filepaths)
    if protected:
        raise FileUsedByTorrent(
            list(protected), next(iter(protected.values()))
        )
    return


def skip_protected_files(filepaths: Iterable[str], action: str) -> Set[str]:
    """Get the files that should be left alone, and log that they're skipped.

    Args:
        filepaths (Iterable[str]): The files (and folders).
        action (str): What is not done with the files, for in the log.

    Returns:
        Set[str]: The files that should be left alone.
    """
    protected = get_protected_files(filepaths)
    if protected:
        LOGGER.warning(
            'Skipping %s of %d file(s) such as %s: %s',
            action, len(protected), *next(iter(protected.items()))
        )
    return set(protected)
