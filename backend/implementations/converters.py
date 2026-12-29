# -*- coding: utf-8 -*-

"""
Contains all the converters for converting from one format to another.
"""

from __future__ import annotations

from functools import lru_cache
from itertools import chain
from os.path import basename, dirname, join, splitext
from tempfile import TemporaryDirectory
from typing import Dict, List, Set, Tuple, Union

from backend.base.archives import ArchiveError, extract_archive
from backend.base.atomic import (commit_indexed, remove_quietly,
                                 temp_filepath)
from backend.base.definitions import FileConstants, FileConverter
from backend.base.file_extraction import extract_filename_data
from backend.base.files import (archive_contains_issues, create_folder,
                                create_zip_archive,
                                delete_empty_parent_folders,
                                delete_file_folder, extensionless_filepath,
                                list_files, recognize_extension, rename_file,
                                set_detected_extension)
from backend.base.logging import LOGGER
from backend.implementations.file_matching import scan_files
from backend.implementations.matching import folder_extraction_filter
from backend.implementations.naming import mass_rename, same_name_indexing
from backend.implementations.seeding import register_own_files
from backend.implementations.volumes import Volume
from backend.internals.db import commit
from backend.internals.db_models import FilesDB
from backend.internals.settings import Settings, System


# region Helpers
def extract_files_from_folder(
    source_folder: str,
    volume_id: int
) -> List[str]:
    """Move files out of the source folder in to the volume folder, but only if
    they match to the volume. Otherwise they are deleted. The source folder
    is deleted afterwards, unless no file matches to the volume: then nothing is
    changed.

    Args:
        source_folder (str): The folder to extract files out of.
        volume_id (int): The ID of the volume for which the files should be.

    Returns:
        List[str]: The filepaths of the files that were extracted. Empty if no
            file matches to the volume.
    """
    folder_contents = list_files(
        source_folder,
        FileConstants.SCANNABLE_EXTENSIONS
    )

    volume = Volume(volume_id)
    volume_data = volume.get_data()
    volume_issues = volume.get_issues()
    end_year = volume.get_ending_year() or volume_data.year

    relevant_files: List[str] = []
    for file in folder_contents:
        efd = extract_filename_data(file, assume_volume_number=False)

        if folder_extraction_filter(efd, volume_data, volume_issues, end_year):
            relevant_files.append(file)

    if not relevant_files:
        LOGGER.warning(
            "No relevant files found in folder, so nothing is extracted"
        )
        return []

    LOGGER.debug(f'Relevant files: {relevant_files}')

    # Move matching files to main folder and delete source folder
    # (including non-matching files).
    renamings = {}
    for file in relevant_files:
        if file.endswith(FileConstants.IMAGE_EXTENSIONS):
            dest = join(
                volume_data.folder,
                basename(dirname(file)),
                basename(file)
            )

        else:
            dest = join(
                volume_data.folder,
                basename(file)
            )

        dest = extensionless_filepath(dest) + recognize_extension(
            set_detected_extension(file)
        )
        renamings[file] = dest

    indexed_renamings = same_name_indexing(volume_data.folder, renamings)
    for before, after in indexed_renamings.items():
        rename_file(before, after)

    delete_file_folder(source_folder)
    return list(indexed_renamings.values())


def _extract_archive(file: str, folder: str) -> bool:
    """Extract an archive, before the archive itself gets deleted.

    Args:
        file (str): The path to the archive.
        folder (str): The folder to extract the files to.

    Returns:
        bool: Whether everything was extracted. If not, then the archive should
            be kept.
    """
    try:
        extract_archive(file, folder)
    except ArchiveError as e:
        LOGGER.error("Keeping %s because extracting failed: %s", file, e)
        return False

    if not list_files(folder):
        LOGGER.error("Keeping %s because it doesn't contain files", file)
        return False

    return True


def _change_extension(file: str, extension: str) -> List[str]:
    """Give a file a different extension, without replacing another file.

    Args:
        file (str): The path to the file.
        extension (str): The new extension, with dot-prefix.

    Returns:
        List[str]: The new path to the file.
    """
    return [commit_indexed(file, splitext(file)[0] + extension, extension)]


def _convert_to_zip(file: str, extension: str) -> List[str]:
    """Convert an archive to a zip file, without replacing another file.

    Args:
        file (str): The path to the archive.
        extension (str): The extension for the zip file, with dot-prefix.

    Returns:
        List[str]: The path to the zip file, or to the original file if it could
            not be converted.
    """
    volume_id = FilesDB.volume_of_file(file)
    if not volume_id:
        # File not matched to volume
        return [file]

    volume_folder = Volume(volume_id).vd.folder
    temp_file = temp_filepath(dirname(file))
    try:
        with TemporaryDirectory(
            dir=volume_folder, prefix=".inkwell-"
        ) as temp_dir:
            if not _extract_archive(file, temp_dir):
                return [file]
            create_zip_archive(temp_dir, temp_file)

        target = commit_indexed(
            temp_file, splitext(file)[0] + extension, extension
        )

    finally:
        remove_quietly(temp_file)

    delete_file_folder(file)
    return [target]


def _convert_to_folder(file: str) -> List[str]:
    """Extract the issues out of an archive into the volume folder.

    Args:
        file (str): The path to the archive.

    Returns:
        List[str]: The paths to the resulting files, or to the original file if
            it could not be converted.
    """
    volume_id = FilesDB.volume_of_file(file)
    if not volume_id:
        # File not matched to volume
        return [file]

    volume_folder = Volume(volume_id).vd.folder
    with TemporaryDirectory(dir=volume_folder, prefix=".inkwell-") as temp_dir:
        temp_dir = join(temp_dir, splitext(basename(file))[0])
        create_folder(temp_dir)

        if not _extract_archive(file, temp_dir):
            return [file]

        resulting_files = extract_files_from_folder(
            temp_dir,
            volume_id
        )

    if resulting_files:
        register_own_files(resulting_files)
        scan_files(volume_id, filepath_filter=resulting_files)
        resulting_files = mass_rename(
            volume_id,
            filepath_filter=resulting_files
        )
        commit()

    else:
        # Nothing matched so keep the archive
        return [file]

    delete_file_folder(file)
    delete_empty_parent_folders(dirname(file), volume_folder)

    return resulting_files


# region Manager
class ProposedConversion:
    def __init__(
        self,
        filepath: str,
        converter: FileConverter,
        target_format: str
    ) -> None:
        """Create a proposal for a conversion of a file.

        Args:
            filepath (str): The file to convert.
            converter (FileConverter): The converter that will convert the file.
            target_format (str): The format that the file will end up being in.
        """
        self.filepath = filepath
        self.source_format = recognize_extension(filepath).lower().lstrip('.')
        self.target_format = target_format
        self.converter = converter

        if target_format == 'folder':
            self.new_filepath = None
        else:
            self.new_filepath = (
                filepath[:-len(self.source_format) - 1] + '.' + target_format
            )

        return

    def perform_conversion(self) -> List[str]:
        """Actually do the conversion that is proposed.

        Returns:
            List[str]: The resulting files or directories, in target_format.
        """
        LOGGER.info(
            "Converting file from %s to %s: %s",
            self.source_format, self.target_format, self.filepath
        )
        return self.converter(self.filepath)


class ConvertersManager:
    converters: Dict[str, Dict[str, Tuple[FileConverter, bool]]] = {}

    @classmethod
    def register_converter(
        cls,
        source_format: str,
        target_format: str,
        supports_32bit: bool = True
    ):
        """Register a file converter.

        Args:
            source_format (str): The file type that it converts _from_. The
                value is the extension in lowercase without the dot-prefix
                (e.g. 'zip').

            target_format (str): The file type that it converts _to_. The value
                is the extension in lowercase without the dot-prefix
                (e.g. 'cbz').

            supports_32bit (bool, optional): Whether the converter works on
                32bit systems.

        Raises:
            RuntimeError: The file format is not recognised by Inkwell, so it
                can't be converted from or to either.
            RuntimeError: A converter from the given source format to the given
                target format is already registered.
        """
        def wrapper(converter: FileConverter):
            if not (
                source_format == 'folder'
                or '.' + source_format in FileConstants.SCANNABLE_EXTENSIONS
            ):
                raise RuntimeError(
                    f"The source format {source_format} is invalid"
                )

            if not (
                target_format == 'folder'
                or '.' + target_format in FileConstants.SCANNABLE_EXTENSIONS
            ):
                raise RuntimeError(
                    f"The target format {target_format} is invalid"
                )

            if (
                source_format in cls.converters
                and target_format in cls.converters[source_format]
            ):
                raise RuntimeError(
                    f"File converter with source format {source_format} "
                    f"and target format {target_format} "
                    "registered multiple times"
                )

            cls.converters.setdefault(
                source_format, {}
            )[target_format] = (converter, supports_32bit)

            return converter

        return wrapper

    @classmethod
    @lru_cache(1)
    def formats_convertible_to_folder(cls) -> List[str]:
        """Get all source formats that can be converted into a folder.

        Returns:
            List[str]: The source formats.
        """
        runs_64bit = System.runs_64bit

        return [
            source_format
            for source_format, target_format in cls.converters.items()
            if (
                'folder' in target_format
                and (runs_64bit or target_format['folder'][1])
            )
        ]

    @classmethod
    @lru_cache(1)
    def get_available_formats(cls) -> Set[str]:
        """Get all available formats that can be converted to.

        Returns:
            Set[str]: The list with all formats.
        """
        return set(chain.from_iterable(cls.converters.values()))

    @classmethod
    def select_converter(cls, filepath: str) -> Union[ProposedConversion, None]:
        """Get a proposed conversion for the file, based on the current format
        and the format preference.

        Args:
            filepath (str): The filepath to convert for.

        Returns:
            Union[ProposedConversion, None]: The selected conversion that should
                happen, or `None` if the file should be kept in the current
                format.
        """
        settings = Settings().get_settings()
        runs_64bit = System.runs_64bit
        source_format = recognize_extension(filepath).lower().lstrip('.')

        if source_format not in cls.converters:
            # Can't convert from this source format
            return None

        if (
            settings.extract_issue_ranges
            and source_format in cls.formats_convertible_to_folder()
            and archive_contains_issues(filepath)
        ):
            # Extract issue files from archive
            return ProposedConversion(
                filepath, cls.converters[source_format]['folder'][0], 'folder'
            )

        for potential_format in settings.format_preference:
            if source_format == potential_format:
                # File already is most desired, possible, format
                return None

            if (
                potential_format in cls.converters[source_format]
                and (
                    runs_64bit
                    or cls.converters[source_format][potential_format][1]
                )
            ):
                # Found format to convert to
                return ProposedConversion(
                    filepath,
                    cls.converters[source_format][potential_format][0],
                    potential_format
                )

        # Can't convert file to anything that is desired
        return None


# region ZIP
@ConvertersManager.register_converter("zip", "cbz")
def zip_to_cbz(file: str) -> List[str]:
    return _change_extension(file, '.cbz')


@ConvertersManager.register_converter("zip", "folder")
def zip_to_folder(file: str) -> List[str]:
    return _convert_to_folder(file)


# region CBZ
@ConvertersManager.register_converter("cbz", "zip")
def cbz_to_zip(file: str) -> List[str]:
    return _change_extension(file, '.zip')


@ConvertersManager.register_converter("cbz", "folder")
def cbz_to_folder(file: str) -> List[str]:
    return _convert_to_folder(file)


# region RAR
@ConvertersManager.register_converter("rar", "zip")
def rar_to_zip(file: str) -> List[str]:
    return _convert_to_zip(file, '.zip')


@ConvertersManager.register_converter("rar", "cbz")
def rar_to_cbz(file: str) -> List[str]:
    return _convert_to_zip(file, '.cbz')


@ConvertersManager.register_converter("rar", "folder")
def rar_to_folder(file: str) -> List[str]:
    return _convert_to_folder(file)


# region CBR
@ConvertersManager.register_converter("cbr", "zip")
def cbr_to_zip(file: str) -> List[str]:
    return _convert_to_zip(file, '.zip')


@ConvertersManager.register_converter("cbr", "cbz")
def cbr_to_cbz(file: str) -> List[str]:
    return _convert_to_zip(file, '.cbz')


@ConvertersManager.register_converter("cbr", "folder")
def cbr_to_folder(file: str) -> List[str]:
    return _convert_to_folder(file)
