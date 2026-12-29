# -*- coding: utf-8 -*-

"""
Reading archives. The archives come from the internet, so nothing about them is
trusted: not the names, not the type of the entries and not the sizes.

ZIP files are read by Python. RAR files are read by bsdtar (libarchive), because
it's free software that supports both RAR4 and RAR5. It doesn't support creating
RAR files, nor reading solid RAR4, encrypted and multi-volume archives.
"""

from __future__ import annotations

from contextlib import contextmanager
from os import environ, sep, stat, utime
from os.path import abspath, dirname, getsize, isfile, join
from shutil import disk_usage, which
from stat import S_ISLNK
from subprocess import DEVNULL, PIPE, Popen, SubprocessError, run
from tarfile import TarError, TarInfo, open as tar_open
from tempfile import TemporaryFile
from threading import Timer
from time import time
from typing import IO, Dict, Iterator, List, Union
from zipfile import BadZipFile, ZipFile
from zlib import error as ZlibError

from backend.base.definitions import Constants
from backend.base.files import (create_folder, folder_is_inside_folder,
                                get_archive_mimetype)
from backend.base.logging import LOGGER

CHUNK_SIZE = 1024 ** 2
DISK_CHECK_INTERVAL = 64 * 1024 ** 2

ZIP_ERRORS = (
    BadZipFile, ZlibError, OSError, EOFError,
    # Encrypted, unsupported compression method and invalid header values
    RuntimeError, NotImplementedError, ValueError
)


class ArchiveError(Exception):
    "The archive can't be read, or it isn't safe to extract it"


class ArchiveToolMissing(ArchiveError):
    "The external tool that reads the archive isn't installed"

    def __init__(self) -> None:
        super().__init__(
            f"'{Constants.ARCHIVE_TOOL}' is not installed, which is required "
            "for RAR files. On Debian and Ubuntu, install the package "
            f"'{Constants.ARCHIVE_TOOL_PACKAGE}'."
        )
        return


# region Helpers
class _ExtractionLimits:
    "Keeps track of how much is extracted and raises when it's too much"

    def __init__(self, archive_file: str, folder: str) -> None:
        self.folder = folder
        self.max_size = min(
            Constants.ARCHIVE_MAX_SIZE,
            max(
                Constants.ARCHIVE_RATIO_FREE_SIZE,
                getsize(archive_file) * Constants.ARCHIVE_MAX_RATIO
            )
        )
        self.entries = 0
        self.size = 0
        self.unchecked_size = 0
        self.check_disk_space(0)
        return

    def check_size(self, size: int) -> None:
        if size > self.max_size:
            raise ArchiveError(
                f"Archive is larger than {self.max_size} bytes when extracted"
            )
        return

    def check_disk_space(self, size: int) -> None:
        free = disk_usage(self.folder).free
        if free - size < Constants.ARCHIVE_DISK_RESERVE:
            raise ArchiveError("Not enough free disk space to extract archive")
        return

    def add_entry(self) -> None:
        self.entries += 1
        if self.entries > Constants.ARCHIVE_MAX_ENTRIES:
            raise ArchiveError("Archive contains too many files")
        return

    def add_size(self, size: int) -> None:
        self.size += size
        self.check_size(self.size)
        self.unchecked_size += size
        if self.unchecked_size >= DISK_CHECK_INTERVAL:
            self.unchecked_size = 0
            self.check_disk_space(0)
        return


def _get_destination(folder: str, name: str) -> Union[str, None]:
    """Get the path to extract an entry to. It's always inside the folder.

    Args:
        folder (str): The folder that the archive is extracted to.
        name (str): The name of the entry.

    Returns:
        Union[str, None]: The path, or `None` if there is no usable name.
    """
    parts = [
        ''.join(c for c in part if c.isprintable() and c != sep)
        for part in name.replace('\\', '/').split('/')
    ]
    parts = [p for p in parts if p.strip() not in ('', '.', '..')]
    if not parts:
        return None

    destination = join(folder, *parts)
    if not folder_is_inside_folder(folder, destination):
        return None
    return destination


def _extract_file(
    source: IO[bytes],
    destination: str,
    limits: _ExtractionLimits
) -> None:
    create_folder(dirname(destination))
    with open(destination, 'wb') as f:
        while chunk := source.read(CHUNK_SIZE):
            # Count what we actually get instead of the size in the header
            limits.add_size(len(chunk))
            f.write(chunk)
    return


def _copy_extracted_file(
    member: TarInfo,
    folder: str,
    limits: _ExtractionLimits
) -> None:
    original = _get_destination(folder, member.linkname)
    destination = _get_destination(folder, member.name)
    if original is None or destination is None or not isfile(original):
        raise ArchiveError(
            f"Archive refers to a file that isn't in it: {member.linkname}"
        )
    if original != destination:
        with open(original, 'rb') as f:
            _extract_file(f, destination, limits)
    return


def _get_type(archive_file: str) -> str:
    """Get the type of archive based on the contents. The extension is often
    wrong. It's also important to only give actual RAR files to the external
    tool, because it supports formats that can refer to other files.

    Args:
        archive_file (str): The path to the archive.

    Raises:
        ArchiveError: The file isn't a ZIP or RAR file.

    Returns:
        str: `zip` or `rar`.
    """
    try:
        archive_type = get_archive_mimetype(archive_file)
    except OSError as e:
        raise ArchiveError(f"Failed to open archive: {e}") from e

    if archive_type not in ('zip', 'rar'):
        raise ArchiveError("File is not a ZIP or RAR file")
    return archive_type


# region RAR
def is_archive_tool_installed() -> bool:
    """Whether the tool that is needed for RAR files is installed.

    Returns:
        bool: Whether it's installed.
    """
    return which(Constants.ARCHIVE_TOOL) is not None


def _get_command(*args: str) -> List[str]:
    executable = which(Constants.ARCHIVE_TOOL)
    if executable is None:
        raise ArchiveToolMissing()
    return [executable, *args]


def _get_env() -> Dict[str, str]:
    # Otherwise characters that aren't ASCII are escaped or replaced
    return {**environ, "LC_ALL": "C.UTF-8"}


def _list_rar(archive_file: str, verbose: bool = False) -> List[str]:
    command = _get_command(
        '-tv' if verbose else '-t', '-f', abspath(archive_file)
    )
    try:
        result = run(
            command,
            stdin=DEVNULL, capture_output=True,
            env=_get_env(),
            timeout=Constants.ARCHIVE_LIST_TIMEOUT
        )
    except (SubprocessError, OSError) as e:
        raise ArchiveError(f"Failed to list RAR file: {e}") from e

    if result.returncode != 0:
        raise ArchiveError(
            "Failed to list RAR file: "
            + result.stderr[-500:].decode(errors='replace').strip()
        )

    return result.stdout.decode(errors='replace').splitlines()


def _list_rar_sizes(archive_file: str) -> Dict[str, int]:
    # The verbose listing has the size and the normal one the exact name
    names = _list_rar(archive_file)
    details = _list_rar(archive_file, verbose=True)
    if len(names) != len(details):
        raise ArchiveError("Failed to list RAR file: listings don't match")

    result: Dict[str, int] = {}
    for name, line in zip(names, details):
        # Permissions, link count, user, group, size, date and name
        columns = line.split(None, 5)
        if (
            len(columns) != 6
            or not columns[4].isdigit()
            or not line.endswith(name)
        ):
            # Hard links have a suffix. They can't be read on their own.
            continue
        if line.startswith('-'):
            result[name] = int(columns[4])
    return result


def _get_read_command(archive_file: str, name: str) -> List[str]:
    pattern = ''.join('\\' + c if c in '\\*?[]' else c for c in name)
    return _get_command(
        '-x', '-O', '-f', abspath(archive_file), '--fast-read', '--', pattern
    )


def _read_from_rar(archive_file: str, name: str, max_size: int) -> bytes:
    command = _get_read_command(archive_file, name)
    try:
        process = Popen(
            command,
            stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL,
            env=_get_env()
        )
    except OSError as e:
        raise ArchiveError(f"Failed to read RAR file: {e}") from e

    timer = Timer(Constants.ARCHIVE_LIST_TIMEOUT, process.kill)
    timer.daemon = True
    timer.start()
    try:
        with process:
            content = process.stdout.read(max_size + 1) # type: ignore
            if len(content) > max_size:
                process.kill()
    finally:
        timer.cancel()

    if len(content) > max_size:
        raise ArchiveError(f"File in archive is too large: {name}")
    if process.returncode != 0:
        raise ArchiveError(f"Failed to read file in RAR file: {name}")
    return content


def _extract_rar(archive_file: str, folder: str) -> None:
    # Don't let the tool write to the disk. Instead, let it convert the RAR to
    # a TAR stream, such that we decide what gets written where.
    limits = _ExtractionLimits(archive_file, folder)
    command = _get_command(
        '-c', '-f', '-', '--format', 'pax', '@' + abspath(archive_file)
    )
    timeout = Constants.ARCHIVE_LIST_TIMEOUT + (
        getsize(archive_file) / Constants.ARCHIVE_MIN_SPEED
    )

    with TemporaryFile() as stderr:
        process = Popen(
            command,
            stdin=DEVNULL, stdout=PIPE, stderr=stderr,
            env=_get_env()
        )
        timer = Timer(timeout, process.kill)
        timer.daemon = True
        timer.start()

        error: Union[Exception, None] = None
        try:
            with tar_open(fileobj=process.stdout, mode='r|') as tar:
                for member in tar:
                    limits.add_entry()
                    if member.islnk():
                        # Identical files can be stored only once
                        _copy_extracted_file(member, folder, limits)
                        continue

                    if not (member.isfile() or member.isdir()):
                        LOGGER.warning(
                            "Skipping link or special file in archive: %s",
                            member.name
                        )
                        continue

                    destination = _get_destination(folder, member.name)
                    if destination is None:
                        continue

                    if member.isdir():
                        create_folder(destination)
                        continue

                    source = tar.extractfile(member)
                    if source is None:
                        continue
                    _extract_file(source, destination, limits)
                    mtime = min(
                        max(member.mtime, Constants.ZIP_MIN_MOD_TIME + 1),
                        time()
                    )
                    utime(destination, (mtime, mtime))

            # Let the tool finish
            while process.stdout.read(CHUNK_SIZE): # type: ignore
                pass
            process.wait()

        except (TarError, OSError) as e:
            error = e

        finally:
            timer.cancel()
            # If the tool failed, then it's already exiting by itself and the
            # return code will tell. Otherwise, we're the one that stopped.
            process.stdout.close() # type: ignore
            if error is None:
                process.kill()
            else:
                try:
                    process.wait(5)
                except SubprocessError:
                    process.kill()
            process.wait()

        if error is not None or process.returncode != 0:
            stderr.seek(max(0, stat(stderr.fileno()).st_size - 500))
            message = stderr.read().decode(errors='replace').strip()
            raise ArchiveError(
                f"Failed to extract RAR file: {message or error}"
            ) from error

    return


# region ZIP
def _is_zip_link(external_attr: int) -> bool:
    return S_ISLNK(external_attr >> 16)


def _extract_zip(archive_file: str, folder: str) -> None:
    limits = _ExtractionLimits(archive_file, folder)
    with ZipFile(archive_file, 'r') as zip:
        entries = zip.infolist()
        # Nice to know early, but the sizes could be a lie
        size = sum(e.file_size for e in entries)
        limits.check_size(size)
        limits.check_disk_space(size)

        for entry in entries:
            limits.add_entry()
            if _is_zip_link(entry.external_attr):
                LOGGER.warning(
                    "Skipping link in archive: %s", entry.filename
                )
                continue

            destination = _get_destination(folder, entry.filename)
            if destination is None:
                continue

            if entry.is_dir():
                create_folder(destination)
                continue

            with zip.open(entry, 'r') as source:
                _extract_file(source, destination, limits)
    return


# region Public
def list_archive(archive_file: str) -> List[str]:
    """Get the names of all entries in a ZIP or RAR file.

    Args:
        archive_file (str): The path to the archive.

    Raises:
        ArchiveError: Failed to read the archive.

    Returns:
        List[str]: The names.
    """
    if _get_type(archive_file) == 'rar':
        return _list_rar(archive_file)

    try:
        with ZipFile(archive_file, 'r') as zip:
            return zip.namelist()
    except ZIP_ERRORS as e:
        raise ArchiveError(f"Failed to list ZIP file: {e}") from e


def read_from_archive(
    archive_file: str,
    name: str,
    max_size: int = Constants.METADATA_MAX_SIZE
) -> bytes:
    """Get the content of one small file inside a ZIP or RAR file.

    Args:
        archive_file (str): The path to the archive.
        name (str): The name of the file, as given by `list_archive()`.
        max_size (int, optional): The maximum size of the file.
            Defaults to Constants.METADATA_MAX_SIZE.

    Raises:
        ArchiveError: Failed to read the file, or it's too large.

    Returns:
        bytes: The content.
    """
    if _get_type(archive_file) == 'rar':
        return _read_from_rar(archive_file, name, max_size)

    try:
        with ZipFile(archive_file, 'r') as zip, zip.open(name) as f:
            content = f.read(max_size + 1)
    except (*ZIP_ERRORS, KeyError) as e:
        raise ArchiveError(f"Failed to read file in ZIP file: {e}") from e

    if len(content) > max_size:
        raise ArchiveError(f"File in archive is too large: {name}")
    return content


def list_archive_files(archive_file: str) -> Dict[str, int]:
    """Get the names and sizes of the files in a ZIP or RAR file. Folders and
    links are left out.

    Args:
        archive_file (str): The path to the archive.

    Raises:
        ArchiveError: Failed to read the archive.

    Returns:
        Dict[str, int]: The names mapped to the size that the archive claims.
    """
    if _get_type(archive_file) == 'rar':
        return _list_rar_sizes(archive_file)

    try:
        with ZipFile(archive_file, 'r') as zip:
            return {
                e.filename: e.file_size
                for e in zip.infolist()
                if not (e.is_dir() or _is_zip_link(e.external_attr))
            }
    except ZIP_ERRORS as e:
        raise ArchiveError(f"Failed to list ZIP file: {e}") from e


class _LimitedReader:
    "Reads a file in an archive, and raises when it's larger than reasonable"

    def __init__(self, source: IO[bytes], limits: _ExtractionLimits) -> None:
        self.source = source
        self.limits = limits
        return

    def read(self, size: int = CHUNK_SIZE) -> bytes:
        chunk = self.source.read(size)
        self.limits.add_size(len(chunk))
        return chunk


@contextmanager
def open_from_archive(
    archive_file: str,
    name: str,
    folder: str
) -> Iterator[_LimitedReader]:
    """Read one, possibly large, file inside a ZIP or RAR file. Whether all of
    it could be read is only known after leaving the context, so don't use what
    was read before that.

    Args:
        archive_file (str): The path to the archive.
        name (str): The name of the file, as given by `list_archive_files()`.
        folder (str): The existing folder that the content will be written to.
            Used to check the free disk space.

    Raises:
        ArchiveError: Failed to read the file, or it's unreasonably large.

    Yields:
        Iterator[_LimitedReader]: The object to read from.
    """
    limits = _ExtractionLimits(archive_file, folder)
    if _get_type(archive_file) == 'zip':
        try:
            with ZipFile(archive_file, 'r') as zip, zip.open(name) as f:
                yield _LimitedReader(f, limits)
        except (*ZIP_ERRORS, KeyError) as e:
            raise ArchiveError(f"Failed to read file in ZIP file: {e}") from e
        return

    process = Popen(
        _get_read_command(archive_file, name),
        stdin=DEVNULL, stdout=PIPE, stderr=DEVNULL,
        env=_get_env()
    )
    timer = Timer(
        Constants.ARCHIVE_LIST_TIMEOUT
        + getsize(archive_file) / Constants.ARCHIVE_MIN_SPEED,
        process.kill
    )
    timer.daemon = True
    timer.start()
    try:
        yield _LimitedReader(process.stdout, limits) # type: ignore
        # All of it was read, so the tool is about to exit by itself
        if process.stdout.read(1) or process.wait() != 0: # type: ignore
            raise ArchiveError(f"Failed to read file in RAR file: {name}")
    finally:
        timer.cancel()
        process.stdout.close() # type: ignore
        process.kill()
        process.wait()
    return


def extract_archive(archive_file: str, folder: str) -> None:
    """Extract all files of a ZIP or RAR file. Links are skipped, and everything
    is put inside the folder regardless of the names in the archive.

    Args:
        archive_file (str): The path to the archive.
        folder (str): An existing empty folder to extract to. If extracting
            fails, it could contain a part of the files.

    Raises:
        ArchiveError: Failed to extract the complete archive, or the archive is
            unreasonably large.
    """
    if _get_type(archive_file) == 'rar':
        _extract_rar(archive_file, folder)
        return

    try:
        _extract_zip(archive_file, folder)
    except ZIP_ERRORS as e:
        raise ArchiveError(f"Failed to extract ZIP file: {e}") from e
    return
