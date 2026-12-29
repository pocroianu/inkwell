# -*- coding: utf-8 -*-

"""
Writing files such that a half-written file is never visible under its final
name, and such that an existing file is never replaced by accident.
"""

from errno import ENOSPC
from os import chmod, link, makedirs, remove, replace, stat
from os.path import dirname, exists, islink, join, lexists, realpath
from shutil import chown, copyfileobj, copystat, disk_usage
from stat import S_IMODE
from typing import IO, Union
from uuid import uuid4

TEMP_PREFIX = '.inkwell-'
FREE_SPACE_MARGIN = 64 * 1024 * 1024 # 64MB


def temp_filepath(folder: str) -> str:
    """Generate the path to a not yet existing hidden file.

    Args:
        folder (str): The folder that the file should be in.

    Returns:
        str: The filepath. The file is not created.
    """
    return join(folder, f'{TEMP_PREFIX}{uuid4().hex}.part')


def remove_quietly(filepath: str) -> None:
    """Remove a file, if it exists and we're allowed to.

    Args:
        filepath (str): The path to the file.
    """
    try:
        remove(filepath)
    except OSError:
        pass
    return


def has_free_space(folder: str, needed: int) -> bool:
    """Check whether the filesystem of a folder has enough space left.

    Args:
        folder (str): An existing folder.
        needed (int): The amount of bytes that will be written.

    Returns:
        bool: Whether the bytes fit, with some margin.
    """
    try:
        return disk_usage(folder).free >= needed + FREE_SPACE_MARGIN
    except OSError:
        # Filesystem doesn't report it. The write itself will fail if needed.
        return True


def stream_to_temp(source: IO[bytes], folder: str) -> str:
    """Write the contents of a file object to a hidden file.

    Args:
        source (IO[bytes]): The file object to read from.
        folder (str): The folder to put the hidden file in.

    Returns:
        str: The path to the hidden file.
    """
    temp_file = temp_filepath(folder)
    try:
        with open(temp_file, 'xb') as target:
            copyfileobj(source, target, 1024 * 1024)
    except BaseException:
        remove_quietly(temp_file)
        raise
    return temp_file


def copy_to_temp(source: str, folder: str) -> str:
    """Copy a file to a hidden file. The source is only ever read.

    Args:
        source (str): The file to copy.
        folder (str): The folder to put the hidden file in.

    Raises:
        OSError: Copying failed, or the copy is not complete.

    Returns:
        str: The path to the hidden file.
    """
    with open(source, 'rb') as source_file:
        temp_file = stream_to_temp(source_file, folder)

    if stat(temp_file).st_size != stat(source).st_size:
        remove_quietly(temp_file)
        raise OSError(f'Copy is not complete: {source}')

    try:
        copystat(source, temp_file)
    except OSError:
        # Not all (network) filesystems support this
        pass
    return temp_file


def link_to_temp(source: str, folder: str) -> str:
    """Hardlink a file to a hidden file.

    Args:
        source (str): The file to link to.
        folder (str): The folder to put the hidden file in.

    Raises:
        OSError: Hardlinking isn't possible, e.g. because the source is on a
            different filesystem.

    Returns:
        str: The path to the hidden file.
    """
    temp_file = temp_filepath(folder)
    link(realpath(source), temp_file)
    return temp_file


def link_or_copy_to_temp(source: str, folder: str) -> str:
    """Hardlink a file to a hidden file, or copy it if that isn't possible.

    Args:
        source (str): The file to link to or copy.
        folder (str): The folder to put the hidden file in.

    Returns:
        str: The path to the hidden file.
    """
    if not islink(source):
        try:
            return link_to_temp(source, folder)
        except OSError:
            pass
    return copy_to_temp(source, folder)


def commit_new(temp_file: str, target: str) -> None:
    """Give a hidden file its final name, but never replace an existing file.

    Args:
        temp_file (str): The hidden file. Is gone afterwards.
        target (str): The final path, in the same folder.

    Raises:
        FileExistsError: There already is something with that name.
    """
    try:
        # Unlike a rename, this fails when the target exists
        link(temp_file, target)

    except FileExistsError:
        raise

    except OSError as e:
        # Filesystem doesn't support hardlinks
        if lexists(target):
            raise FileExistsError(target) from e
        replace(temp_file, target)
        return

    remove(temp_file)
    return


def commit_replace(temp_file: str, target: str) -> None:
    """Give a hidden file its final name, replacing the file that has it now.

    Args:
        temp_file (str): The hidden file. Is gone afterwards.
        target (str): The final path, in the same folder.
    """
    replace(temp_file, target)
    if exists(temp_file):
        # Both are hardlinks to the same file, in which case nothing happens
        remove(temp_file)
    return


def commit_indexed(temp_file: str, target: str, extension: str) -> str:
    """Give a hidden file its final name, but never replace an existing file.
    If the name is in use, then a number is added to it.

    Args:
        temp_file (str): The hidden file. Is gone afterwards.
        target (str): The desired final path, in the same folder.
        extension (str): The extension that the target ends with, before which
            the number is added.

    Returns:
        str: The final path that was used.
    """
    result, index = target, 1
    while True:
        try:
            commit_new(temp_file, result)
            return result
        except FileExistsError:
            result = f'{target[:len(target) - len(extension)]} ({index}){extension}'
            index += 1


def copy_ownership(source: str, target: str) -> None:
    """Give a file the same owner and group as another one, if we're allowed to.

    Args:
        source (str): The file to get the owner and group from.
        target (str): The file to change.
    """
    try:
        source_stat = stat(source)
        chown(target, source_stat.st_uid, source_stat.st_gid)
    except (AttributeError, OSError):
        # Not supported on Windows
        pass
    return


def is_hardlinked(filepath: str) -> bool:
    """Whether the content of the file is also available under another name, like
    in the folder of a torrent.

    Args:
        filepath (str): The file.

    Returns:
        bool: Whether that is the case.
    """
    return stat(filepath).st_nlink > 1


def detach_file(filepath: str) -> None:
    """Make sure that a file can be changed without changing any hardlinks to
    it, by replacing it with a copy if there are any.

    Args:
        filepath (str): The file.

    Raises:
        OSError: Copying failed. The file is unchanged.
    """
    if not is_hardlinked(filepath):
        return

    folder = dirname(filepath)
    if not has_free_space(folder, stat(filepath).st_size):
        raise OSError(ENOSPC, 'Not enough free space to copy hardlinked file')

    temp_file = copy_to_temp(filepath, folder)
    try:
        copy_ownership(filepath, temp_file)
        commit_replace(temp_file, filepath)
    except BaseException:
        remove_quietly(temp_file)
        raise
    return


def write_file(
    target: str,
    content: bytes,
    mode: Union[int, None] = None,
    overwrite: bool = False
) -> None:
    """Write a complete file in one go.

    Args:
        target (str): The path to the file.
        content (bytes): The content of the file.
        mode (Union[int, None], optional): The permissions to give the file. By
            default, those of the file that is replaced are kept.
            Defaults to None.
        overwrite (bool, optional): Whether an existing file may be replaced.
            Defaults to False.

    Raises:
        FileExistsError: The file exists and `overwrite` is `False`.
    """
    folder = dirname(target)
    if mode is None and overwrite and exists(target):
        mode = S_IMODE(stat(target).st_mode)
    makedirs(folder, exist_ok=True)

    temp_file = temp_filepath(folder)
    try:
        with open(temp_file, 'xb') as f:
            f.write(content)
        if mode is not None:
            try:
                chmod(temp_file, mode)
            except OSError:
                pass

        if overwrite:
            commit_replace(temp_file, target)
        else:
            commit_new(temp_file, target)

    except BaseException:
        remove_quietly(temp_file)
        raise
    return
