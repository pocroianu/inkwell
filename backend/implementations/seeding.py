# -*- coding: utf-8 -*-

"""
Finding out which files in the library belong to a torrent, so that they're not
changed while the torrent should keep seeding.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field, replace
from os import stat
from os.path import exists, isdir, join, realpath
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import (TYPE_CHECKING, Dict, FrozenSet, Iterable, List, Set,
                    Tuple)
from weakref import WeakKeyDictionary

from backend.base.atomic import TEMP_PREFIX
from backend.base.custom_exceptions import (ClientNotWorking,
                                            CredentialInvalid,
                                            FileUsedByTorrent)
from backend.base.definitions import BrokenClientReason
from backend.base.files import are_folders_colliding
from backend.base.helpers import force_suffix, quick_requests
from backend.base.logging import LOGGER
from backend.implementations.external_client_manager import (ExternalClients,
                                                             join_client_path)
from backend.implementations.remote_mapping import RemoteMappings
from backend.internals.settings import Settings

if TYPE_CHECKING:
    from backend.implementations.external_client_manager import \
        BaseTorrentClient

UPDATE_INTERVAL = 10.0 # seconds
"How long the answer of a client is reused"

RETRY_INTERVAL = 60.0 # seconds
"How long to wait before trying a client again that couldn't be reached"

MAX_ANSWER_AGE = 300.0 # seconds
"""
How old an answer may be to use it when another thread is asking the client.
Otherwise we wait for that thread.
"""

REQUEST_TIMEOUT = 5 # seconds
"The timeout for asking a client, because the user is waiting for it"

FILES_INTERVAL = 3600.0 # seconds
"""
How long the list of files of a torrent is remembered, if the files are where
the client said
"""

MAX_FILES_TIME = 10.0 # seconds
"How long asking for the files of torrents may take, before using what we have"

MAX_OWN_FILES = 10_000
"The maximum amount of files to remember that we made ourselves"


# region Own Files
_own_files: OrderedDict[Tuple[int, int, int, int], None] = OrderedDict()
_own_files_lock = Lock()


def _file_id(filepath: str) -> Tuple[int, int, int, int]:
    """Survives renaming the file. The inode isn't enough, as most filesystems
    give the one of a deleted file to the next file that is made."""
    file_stat = stat(filepath)
    return (
        file_stat.st_dev, file_stat.st_ino,
        file_stat.st_size, file_stat.st_mtime_ns
    )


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
@dataclass(frozen=True)
class ClientFiles:
    "What we know about the files of the torrents in a client"

    paths: FrozenSet[str] = frozenset()
    "The files and folders of the torrents"

    names: FrozenSet[Tuple[str, str]] = frozenset()
    """
    The last two parts of the paths that we can't find, most likely because a
    remote mapping is missing
    """

    unknown_folders: FrozenSet[str] = frozenset()
    """
    The folders that have files of a torrent directly in them, while the client
    failed to tell which ones
    """

    own_folders: FrozenSet[str] = frozenset()
    """
    The names in the paths that look like a folder that we made ourselves in the
    download folder
    """

    is_known: bool = False
    "Whether the client ever gave an answer"

    is_complete: bool = False
    "Whether the last attempt to ask the client succeeded"


@dataclass(frozen=True)
class TorrentFiles:
    "The files of one torrent, remembered because it takes a request to get them"

    folder: str
    size: int

    files: Tuple[str, ...]
    "Relative to the folder"

    found: FrozenSet[str]
    "The files that existed. When one is gone, it could've been renamed."

    update_after: float

    def is_valid(self, folder: str, size: int) -> bool:
        return (
            self.folder == folder
            and self.size == size
            and monotonic() < self.update_after
            and all(map(exists, self.found))
        )


@dataclass(eq=False)
class ClientState:
    "Everything that is remembered about a client"

    files: ClientFiles = field(default_factory=ClientFiles)
    torrents: Dict[str, TorrentFiles] = field(default_factory=dict)

    update_after: float = 0.0
    answered_at: float = 0.0

    lock: Lock = field(default_factory=Lock)
    "Held while asking the client"


_client_states: WeakKeyDictionary[BaseTorrentClient, ClientState] = \
    WeakKeyDictionary()
_client_states_lock = Lock()


def _split_path(path: str) -> List[str]:
    return [part for part in path.replace('\\', '/').split('/') if part]


def _get_watched_folders() -> List[str]:
    "The folders in which we could change files"
    from backend.implementations.root_folders import RootFolders
    return [
        realpath(folder)
        for folder in (
            Settings().sv.download_folder,
            *RootFolders().get_folder_list()
        )
    ]


def _update_torrent_files(
    client: BaseTorrentClient,
    state: ClientState,
    torrents: Dict[str, Tuple[str, int, str]]
) -> Set[str]:
    """Make sure that the files of the given torrents are remembered. Only asks
    the client about the ones for which that isn't the case yet.

    Args:
        client (BaseTorrentClient): The client.
        state (ClientState): What is remembered about the client.
        torrents (Dict[str, Tuple[str, int, str]]): The IDs of the torrents
            mapped to their folder and size, how the client sees it, and the
            folder how we see it. The most important ones first.

    Raises:
        ClientNotWorking: Can't connect to client.
        CredentialInvalid: Credentials are invalid.

    Returns:
        Set[str]: The IDs of the torrents of which the files aren't known.
    """
    state.torrents = {
        torrent_id: files
        for torrent_id, files in state.torrents.items()
        if torrent_id in torrents
        and files.is_valid(*torrents[torrent_id][:2])
    }
    missing = [t for t in torrents if t not in state.torrents]
    if not missing:
        return set()

    failed: Set[str] = set()
    not_asked = set(missing)
    deadline = monotonic() + MAX_FILES_TIME
    for torrent_id, files in client.list_files(missing):
        if torrent_id not in not_asked:
            continue
        not_asked.discard(torrent_id)

        if files is None:
            LOGGER.debug(
                "Torrent client %s can't tell the files of torrent %s",
                client.title, torrent_id
            )
            failed.add(torrent_id)

        else:
            folder, size, local_folder = torrents[torrent_id]
            state.torrents[torrent_id] = TorrentFiles(
                folder, size, tuple(files),
                frozenset(filter(exists, (
                    join(local_folder, file) for file in files
                ))),
                # No files means that the client doesn't have the metadata yet
                monotonic() + (FILES_INTERVAL if files else 0.0)
            )

        if monotonic() > deadline:
            # The other ones are asked the next time
            return failed | not_asked

    # The ones that weren't in the answer are gone
    return failed


def _ask_client(client: BaseTorrentClient, state: ClientState) -> ClientFiles:
    """Ask a client for the files of its torrents.

    Args:
        client (BaseTorrentClient): The client.
        state (ClientState): What is remembered about the client.

    Raises:
        ClientNotWorking: Can't connect to client.
        CredentialInvalid: Credentials are invalid.

    Returns:
        ClientFiles: The files.
    """
    paths: Set[str] = set()
    names: Set[Tuple[str, str]] = set()
    own_folders: Set[str] = set()
    watched_folders = _get_watched_folders()

    def add_path(client_path: str, local_path: str) -> bool:
        parts = _split_path(client_path)
        own_folders.update(p for p in parts if p.startswith(TEMP_PREFIX))
        if exists(local_path):
            paths.add(realpath(local_path))
            return True
        if len(parts) > 1:
            names.add((parts[-2], parts[-1]))
        return False

    # Torrents that share a folder with others, and are (possibly) in a folder
    # of ours. The ones of which that is certain come first.
    overlapping: Dict[str, Tuple[str, int, str]] = {}
    not_visible: Dict[str, Tuple[str, int, str]] = {}
    for torrent_id, torrent in client.get_all_torrents().items():
        storage, folder = torrent['storage'], torrent['folder']
        if storage is not None:
            add_path(
                storage, RemoteMappings.remote_to_local(client.id, storage)
            )
            if client.IS_STORAGE_CERTAIN:
                continue

        if folder is None:
            continue

        own_folders.update(
            p for p in _split_path(folder) if p.startswith(TEMP_PREFIX)
        )
        local_folder = RemoteMappings.remote_to_local(client.id, folder)
        entry = (folder, torrent['size'], local_folder)
        if are_folders_colliding(realpath(local_folder), watched_folders):
            overlapping[torrent_id] = entry
        elif (
            storage is None
            and local_folder == folder
            and not exists(local_folder)
        ):
            # Remote mapping could be missing
            not_visible[torrent_id] = entry

    torrents = {**overlapping, **not_visible}
    unknown = _update_torrent_files(client, state, torrents)
    for torrent_id, (folder, _, local_folder) in torrents.items():
        if torrent_id not in state.torrents:
            continue
        for file in state.torrents[torrent_id].files:
            local_path = join(local_folder, file)
            if torrent_id in not_visible or exists(local_path):
                add_path(join_client_path(folder, file), local_path)
            else:
                # Not downloaded (yet)
                own_folders.update(
                    p for p in _split_path(file) if p.startswith(TEMP_PREFIX)
                )

    return ClientFiles(
        paths=frozenset(paths),
        names=frozenset(names),
        unknown_folders=frozenset(
            realpath(overlapping[torrent_id][2])
            for torrent_id in unknown
            if torrent_id in overlapping
        ),
        own_folders=frozenset(own_folders),
        is_known=True,
        is_complete=True
    )


def _get_state(client: BaseTorrentClient) -> ClientState:
    with _client_states_lock:
        return _client_states.setdefault(client, ClientState())


def _update_state(client: BaseTorrentClient, state: ClientState) -> None:
    """Ask a client for its files and remember the answer. The lock of the state
    should be held.

    Args:
        client (BaseTorrentClient): The client.
        state (ClientState): What is remembered about the client.

    Raises:
        ClientNotWorking: Can't connect to client.
        CredentialInvalid: Credentials are invalid.
    """
    try:
        with quick_requests(REQUEST_TIMEOUT):
            state.files = _ask_client(client, state)

    except (ClientNotWorking, CredentialInvalid):
        state.files = replace(state.files, is_complete=False)
        state.update_after = monotonic() + RETRY_INTERVAL
        raise

    state.answered_at = monotonic()
    state.update_after = state.answered_at + UPDATE_INTERVAL
    return


def _get_client_files(client: BaseTorrentClient) -> ClientFiles:
    """Get the files of the torrents in a client. If it can't be reached, or
    another thread is already asking it, then the last known files are used.

    Args:
        client (BaseTorrentClient): The client.

    Returns:
        ClientFiles: The files.
    """
    state = _get_state(client)
    if monotonic() < state.update_after:
        return state.files

    has_answer = state.files.is_known and (
        # Client isn't working, so waiting for it is pointless
        not state.files.is_complete
        or monotonic() < state.answered_at + MAX_ANSWER_AGE
    )
    if not state.lock.acquire(blocking=not has_answer):
        return state.files

    try:
        # Another thread could've done it while we were waiting
        if monotonic() >= state.update_after:
            _update_state(client, state)

    except (ClientNotWorking, CredentialInvalid):
        LOGGER.warning(
            "Can't ask torrent client %s which files it's using", client.title
        )

    finally:
        state.lock.release()
    return state.files


def get_own_folders_in_torrents() -> Set[str]:
    """Get the names of folders in the torrents that look like they were made by
    us. Always asks the clients.

    Raises:
        ClientNotWorking: Can't find out what is in the torrents.
        CredentialInvalid: Credentials of a client are invalid.

    Returns:
        Set[str]: The names.
    """
    result: Set[str] = set()
    download_folder = realpath(Settings().sv.download_folder)
    for client in ExternalClients.get_all_torrent_clients():
        state = _get_state(client)
        with state.lock:
            _update_state(client, state)
            files = state.files

        if are_folders_colliding(download_folder, files.unknown_folders):
            LOGGER.error(
                "Client %s has a torrent in the download folder of which it "
                "doesn't tell the files",
                client.title
            )
            raise ClientNotWorking(
                BrokenClientReason.FAILED_PROCESSING_RESPONSE
            )
        result.update(files.own_folders)
    return result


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


def _is_possibly_used(
    filepath: str,
    client: BaseTorrentClient,
    files: ClientFiles
) -> bool:
    """Whether a file or folder could be of a torrent, while the client didn't
    tell. Should only be used if it isn't one of the known files."""
    if _is_own_file(filepath):
        return False

    if files.unknown_folders and are_folders_colliding(
        realpath(filepath), files.unknown_folders
    ):
        return True

    return not files.is_complete and (
        _is_hardlinked(filepath)
        or (not files.is_known and client.enabled)
    )


# region Checking
def get_protected_files(filepaths: Iterable[str]) -> Dict[str, str]:
    """Find the files that should not be renamed, moved, converted, deleted or
    changed because torrents should keep seeding.

    When a client can't be reached, what it told before is used. Files with
    hardlinks are refused then too, and if an enabled client hasn't told
    anything yet, then all files that we didn't just make are. When a client
    works but can't tell the files of a torrent, then only what is in the folder
    of that torrent is refused.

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

            elif _is_possibly_used(filepath, client, files):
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
