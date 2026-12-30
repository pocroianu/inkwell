# -*- coding: utf-8 -*-

"""
Importing files out of a completed download, where the download can be a single
file, a folder or an archive with (a lot of) complete issues inside: a pack. The
source is only ever read. Whether it can be removed afterwards is up to the
caller.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from os import stat
from os.path import (basename, dirname, exists, getsize, isdir, isfile,
                     islink, join, realpath, relpath)
from re import IGNORECASE, compile
from sqlite3 import OperationalError
from tempfile import TemporaryDirectory
from time import sleep
from typing import (TYPE_CHECKING, Collection, Dict, List, Sequence, Set,
                    Tuple, Union)
from zipfile import BadZipFile, ZipFile
from zlib import error as zlib_error

from backend.base.archives import (ArchiveError, is_archive_tool_installed,
                                   is_rar_intact, list_archive_files,
                                   open_from_archive)
from backend.base.atomic import (TEMP_PREFIX, commit_new, commit_replace,
                                 copy_to_temp, has_free_space,
                                 link_or_copy_to_temp, remove_quietly,
                                 stream_to_temp)
from backend.base.custom_exceptions import IssueNotFound
from backend.base.definitions import (Constants, FileConstants,
                                      SpecialVersion)
from backend.base.file_extraction import (cover_regex, extract_filename_data,
                                          refine_special_version)
from backend.base.files import (create_folder, delete_empty_parent_folders,
                                extensionless_filepath,
                                folder_is_inside_folder, get_archive_mimetype,
                                is_link_inside, list_files, recognize_extension)
from backend.base.helpers import (extract_year_from_date, force_range,
                                  sanitize_filename)
from backend.base.logging import LOGGER
from backend.implementations.file_matching import scan_files
from backend.implementations.matching import folder_extraction_filter
from backend.implementations.naming import generate_issue_name
from backend.implementations.seeding import (get_protected_files,
                                             register_own_files)
from backend.implementations.volumes import Volume
from backend.internals.db import commit, get_db
from backend.internals.db_models import FilesDB
from backend.internals.settings import Settings

if TYPE_CHECKING:
    from backend.base.definitions import FilenameData, IssueData, VolumeData

# autopep8: off
chronology_regex = compile(r'^\d{1,4}(?:\s*[\-\._]+\s*|(?<=^0\d)\s+|(?<=^0\d\d)\s+|(?<=^0\d\d\d)\s+)(?=\D*[a-z].*\d)', IGNORECASE)
date_prefix_regex = compile(r'^(?:\d{1,4}\s*[\-\._]+\s*)?[\(\[]?((?:18|19|20)\d{2})[\-\._]?(0[1-9]|1[0-2])(?:[\-\._]\d{2})?[\)\]]?[\s\-\._]+(?=\D*[a-z].*\d)', IGNORECASE)
variant_regex = compile(r'\b(?:variants?|virgin|textless|(?<!\d\s)covers|covers?[\s\-_]only)\b', IGNORECASE)
collection_folder_regex = compile(r'\b(?:tpbs?|trades?|trade[\s\-_]?paper[\s\-_]?backs?|omnibus(?:es)?|compendi(?:um|ums|a)|hard[\s\-_]?covers|collected[\s\-_]editions?|spin[\s\-_]?offs?)\b', IGNORECASE)
# autopep8: on

MIN_ISSUE_PAGES = 8
"A thing with fewer pages than this is not a complete issue"

ARCHIVE_EXTENSIONS = ('cbz', 'zip', 'cbr', 'rar', 'cb7', '7z', '7zip')
"Extensions for which the magic bytes say what the extension should be"

ONE_ISSUE_VERSIONS = (
    SpecialVersion.TPB,
    SpecialVersion.ONE_SHOT,
    SpecialVersion.HARD_COVER,
    SpecialVersion.OMNIBUS
)


class ImportFailure(Exception):
    "Nothing was imported. The message is the reason, fit to show to the user."


# region Archives
def _is_junk(name: str) -> bool:
    return (
        basename(name).startswith('.')
        or '__MACOSX' in name.split('/')
    )


def _is_container(name: str) -> bool:
    return bool(recognize_extension(
        name.lower(), FileConstants.CONTAINER_EXTENSIONS
    ))


def _is_image(name: str) -> bool:
    return name.lower().endswith(FileConstants.IMAGE_EXTENSIONS)


def list_archive(filepath: str) -> Union[Dict[str, int], None]:
    """List the files inside a zip or rar file.

    Args:
        filepath (str): The path to the archive. The type is determined using
            the content, not the extension.

    Returns:
        Union[Dict[str, int], None]: The names of the files inside, mapped to
            their size. `None` if it's not a readable zip or rar file.
    """
    if get_archive_mimetype(filepath) not in ('zip', 'rar'):
        return None

    try:
        return list_archive_files(filepath)
    except ArchiveError as e:
        LOGGER.warning('Could not look inside of an archive: %s', e)
        return None


def _comics_in_archive(filepath: str) -> Dict[str, int]:
    """Get the comic files inside an archive.

    Args:
        filepath (str): The path to the archive.

    Returns:
        Dict[str, int]: The names of the comic files mapped to their size.
            Empty if it's not an archive or if it's one issue: an archive of
            page images.
    """
    if recognize_extension(filepath).lower().lstrip('.') not in ARCHIVE_EXTENSIONS:
        # E.g. an epub is a zip file too
        return {}

    names = {
        name: size
        for name, size in (list_archive(filepath) or {}).items()
        if not _is_junk(name)
    }
    comics = {n: s for n, s in names.items() if _is_container(n)}
    image_count = sum(1 for n in names if _is_image(n))

    if image_count > MIN_ISSUE_PAGES * len(comics):
        return {}
    return comics


def _count_pages(
    filepath: str,
    member: Union[str, None] = None
) -> Union[int, None]:
    """Count the page images in a comic file.

    Args:
        filepath (str): The comic file, or the archive that it's in.
        member (Union[str, None], optional): The name of the comic file inside
            the archive.
            Defaults to None.

    Returns:
        Union[int, None]: The amount of pages, or `None` if it's not known.
    """
    names: Union[Collection[str], None]
    if member is not None:
        if get_archive_mimetype(filepath) != 'zip':
            return None
        try:
            with ZipFile(filepath, 'r') as zip, \
                    zip.open(member) as file, ZipFile(file, 'r') as comic:
                names = comic.namelist()
        except (BadZipFile, OSError, RuntimeError, ValueError):
            return None

    elif (
        recognize_extension(filepath).lower().lstrip('.')
        not in ARCHIVE_EXTENSIONS
    ):
        return None

    else:
        names = list_archive(filepath)
        if names is None:
            return None

    return sum(1 for n in names if _is_image(n) and not _is_junk(n))


# region Units
@dataclass(frozen=True)
class ComicUnit:
    """
    A thing in the download that can be imported on it's own: a comic file, a
    comic file inside an archive or a folder of page images.
    """
    name: str
    "Path relative to the parent of the download, used for matching"

    inner_name: str
    "Path relative to the root of the download"

    size: int
    "Size in bytes"

    files: Tuple[str, ...]
    "The file, the archive that the file is in, or the pages"

    member: Union[str, None] = None
    "Name of the file inside the archive"

    is_page_folder: bool = False
    "Whether it is a folder of page images"

    efd: Union[FilenameData, None] = None
    "What could be extracted from the name"

    is_variant: bool = False
    "Whether it is marked as being a variant (cover) of an issue"


def _extract_member(archive: str, member: str, folder: str) -> str:
    """Extract one file from an archive to a hidden file. The name in the
    archive isn't used for the path, so it can't point to somewhere else.

    Args:
        archive (str): The path to the zip or rar file.
        member (str): The name of the file inside the archive.
        folder (str): The folder to put the file in.

    Raises:
        ImportFailure: The file could not be extracted.

    Returns:
        str: The path to the hidden file.
    """
    temp_file = None
    try:
        with open_from_archive(archive, member, folder) as source:
            temp_file = stream_to_temp(source, folder) # type: ignore
        return temp_file

    except ArchiveError as e:
        if temp_file is not None:
            remove_quietly(temp_file)
        raise ImportFailure(
            f'Could not extract a file from the archive: {e}'
        ) from e


def collect_units(
    source: str,
    staging: str,
    open_archives: bool = True
) -> List[ComicUnit]:
    """Find everything in the download that could be a comic.

    Args:
        source (str): The file or folder that was downloaded.

        staging (str): An existing folder to temporarily extract nested archives
            to.

        open_archives (bool, optional): Look for comic files in archives,
            nested one level at most.
            Defaults to True.

    Returns:
        List[ComicUnit]: The comics, in a fixed order.
    """
    def needs_inspection(name: str) -> bool:
        # A pack often has hundreds of files. Don't open the ones that clearly
        # are one issue.
        if recognize_extension(name).lower() in ('.zip', '.rar'):
            return True
        efd = extract_filename_data(name, assume_volume_number=False)
        return not isinstance(efd['issue_number'], float)

    def from_archive(
        archive: str, name: str, inner_name: str, nesting_left: int
    ) -> List[ComicUnit]:
        result: List[ComicUnit] = []
        folder_name = extensionless_filepath(name)
        for member, size in _comics_in_archive(archive).items():
            unit = ComicUnit(
                name=join(folder_name, member.lstrip('/')),
                inner_name=join(inner_name, member.lstrip('/')),
                size=size,
                files=(archive,),
                member=member
            )
            if (
                nesting_left
                and recognize_extension(member).lower() in ('.zip', '.rar')
                and has_free_space(staging, size)
            ):
                nested_file = _extract_member(archive, member, staging)
                nested_archive = nested_file + recognize_extension(member)
                commit_new(nested_file, nested_archive)
                nested = from_archive(
                    nested_archive, unit.name, unit.inner_name, 0
                )
                if nested:
                    result.extend(nested)
                    continue
                remove_quietly(nested_archive)

            result.append(unit)
        return result

    if isfile(source):
        units = []
        if open_archives:
            units = from_archive(source, basename(source), '', 1)
        if not units:
            units = [ComicUnit(
                name=basename(source),
                inner_name=basename(source),
                size=getsize(source),
                files=(source,)
            )]

    else:
        units = []
        page_folders: Dict[str, List[str]] = {}
        parent = dirname(source.rstrip('/\\'))
        for file in sorted(list_files(
            source, FileConstants.CONTENT_EXTENSIONS, is_untrusted=True
        )):
            inner_name = relpath(file, source)
            if _is_junk(inner_name):
                continue

            if _is_image(file):
                page_folders.setdefault(dirname(file), []).append(file)
                continue

            name = relpath(file, parent)
            if open_archives and needs_inspection(name):
                nested = from_archive(
                    file, name, extensionless_filepath(inner_name), 0
                )
                if nested:
                    units.extend(nested)
                    continue

            units.append(ComicUnit(
                name=name,
                inner_name=inner_name,
                size=getsize(file),
                files=(file,)
            ))

        for folder, pages in page_folders.items():
            if units and len(pages) < MIN_ISSUE_PAGES:
                # Loose covers, scans of ads, etc.
                continue

            units.append(ComicUnit(
                name=relpath(folder, parent),
                inner_name=relpath(folder, source),
                size=sum(map(getsize, pages)),
                files=tuple(pages),
                is_page_folder=True
            ))

    return sorted(units, key=lambda u: u.name)


# region Selecting
@dataclass(frozen=True)
class SelectedUnit:
    unit: ComicUnit
    issues: Tuple[IssueData, ...]
    "The issues that it's for, if known"


def _remove_order_prefix(name: str) -> str:
    """Remove the place in the reading order from the start of a name. If that
    is a date, then it's moved to the end, as it tells what volume it is.

    ```
    >>> _remove_order_prefix("001 - Example Comics 001 (1939)")
    'Example Comics 001 (1939)'
    >>> _remove_order_prefix("1939-10 - Example Comics 001")
    'Example Comics 001 (1939-10)'
    >>> _remove_order_prefix("193910 Example Comics v1 001")
    'Example Comics v1 001 (1939-10)'
    ```

    Args:
        name (str): The name, without extension.

    Returns:
        str: The name without the prefix.
    """
    name = chronology_regex.sub('', name, count=1)
    date = date_prefix_regex.match(name)
    if date is None:
        return name
    return f'{name[date.end():]} ({date.group(1)}-{date.group(2)})'


def _filename_data_options(unit: ComicUnit) -> List[FilenameData]:
    """Extract the data from the name. Files in packs often have their place in
    the reading order in front, e.g. '001 - Marvel Comics #1 (1939-10)'. So also
    get the data from the name without it."""
    # The data of an image comes from its folder
    suffix = '/001.jpg' if unit.is_page_folder else ''
    result = [extract_filename_data(
        unit.name + suffix, assume_volume_number=False
    )]

    folder, file = dirname(unit.name), basename(unit.name)
    extension = '' if unit.is_page_folder else recognize_extension(file)
    clean_file = _remove_order_prefix(
        file[:len(file) - len(extension)]
    ) + extension
    if clean_file != file:
        result.append(extract_filename_data(
            join(folder, clean_file) + suffix, assume_volume_number=False
        ))
    return result


def _find_issues(
    efd: FilenameData,
    volume_data: VolumeData,
    volume_issues: Sequence[IssueData]
) -> Tuple[IssueData, ...]:
    if volume_data.special_version in ONE_ISSUE_VERSIONS:
        return tuple(volume_issues[:1])

    if efd['issue_number'] is None:
        return ()

    start, end = force_range(efd['issue_number'])
    return tuple(
        i for i in volume_issues
        if start <= i.calculated_issue_number <= end
    )


def _is_downloaded(issue: IssueData) -> bool:
    return any(
        (_is_container(f['filepath']) or _is_image(f['filepath']))
        and not cover_regex.search(extensionless_filepath(
            basename(f['filepath'])
        ))
        and exists(f['filepath'])
        for f in issue.files
    )


def _match_unit(
    unit: ComicUnit,
    volume_data: VolumeData,
    volume_issues: List[IssueData],
    end_year: Union[int, None]
) -> Union[SelectedUnit, None]:
    """Match a comic to the issues of the volume, based on its name.

    Returns:
        Union[SelectedUnit, None]: The match, or `None` if it isn't for this
            volume.
    """
    for efd in _filename_data_options(unit):
        if not folder_extraction_filter(
            efd, volume_data, volume_issues, end_year
        ):
            continue

        efd = refine_special_version(volume_data, efd)
        issues = _find_issues(efd, volume_data, volume_issues)
        if issues:
            return SelectedUnit(replace(unit, efd=efd), issues)
    return None


def _match_units(
    units: Sequence[ComicUnit],
    volume_data: VolumeData,
    volume_issues: List[IssueData]
) -> List[SelectedUnit]:
    """Get all comics of a pack that are for the volume.

    Args:
        units (Sequence[ComicUnit]): Everything that is in the pack.
        volume_data (VolumeData): The data of the volume.
        volume_issues (List[IssueData]): The issues of the volume.

    Returns:
        List[SelectedUnit]: The comics and the issues that they're for.
    """
    end_year = max(
        (extract_year_from_date(i.date, 0) for i in volume_issues),
        default=None
    ) or volume_data.year

    return [
        match
        for match in (
            _match_unit(unit, volume_data, volume_issues, end_year)
            for unit in units
            if not (
                volume_data.special_version == SpecialVersion.NORMAL
                and collection_folder_regex.search(dirname(unit.inner_name))
            )
        )
        if match is not None
    ]


def _get_wanted_issues(
    volume_issues: List[IssueData],
    explicit_issues: Collection[int]
) -> Set[int]:
    return {
        i.id for i in volume_issues
        if i.id in explicit_issues or i.monitored and not _is_downloaded(i)
    }


def pack_contains_wanted(
    files: List[str],
    volume_data: VolumeData,
    volume_issues: List[IssueData],
    issue_id: Union[int, None],
    only_monitored: bool = True
) -> bool:
    """Check, before downloading a pack, whether it has a file for an issue that
    is wanted. Files are matched in the same way as after downloading.

    Args:
        files (List[str]): The relative filepaths of the files in the pack.

        volume_data (VolumeData): The data of the volume.

        volume_issues (List[IssueData]): The issues of the volume, including
            their files.

        issue_id (Union[int, None]): The ID of the wanted issue, or `None` if
            everything that would be imported is wanted.

        only_monitored (bool, optional): Whether only monitored issues will be
            imported.
            Defaults to True.

    Returns:
        bool: Whether there is a file for a wanted issue.
    """
    units: Dict[str, ComicUnit] = {}
    for file in files:
        if (
            not file.lower().endswith(FileConstants.CONTENT_EXTENSIONS)
            or _is_junk(file)
        ):
            continue

        is_page = _is_image(file)
        name = dirname(file) if is_page else file
        units.setdefault(name, ComicUnit(
            name=name,
            inner_name=name.partition('/')[2] or name,
            size=0,
            files=(),
            is_page_folder=is_page
        ))

    if issue_id is not None:
        wanted = {issue_id}
    elif (
        not only_monitored
        or volume_data.special_version in ONE_ISSUE_VERSIONS
    ):
        wanted = {i.id for i in volume_issues}
    else:
        wanted = _get_wanted_issues(volume_issues, ())

    return any(
        issue.id in wanted
        for match in _match_units(
            list(units.values()), volume_data, volume_issues
        )
        for issue in match.issues
    )


def select_units(
    units: Sequence[ComicUnit],
    volume_data: VolumeData,
    volume_issues: List[IssueData],
    explicit_issues: Collection[int],
    format_preference: Sequence[str] = ()
) -> List[SelectedUnit]:
    """Decide which comics of a pack should be imported.

    Args:
        units (Sequence[ComicUnit]): Everything that is in the pack.

        volume_data (VolumeData): The data of the volume.

        volume_issues (List[IssueData]): The issues of the volume, including
            their files.

        explicit_issues (Collection[int]): The IDs of the issues that the user
            asked for. They're imported even if they're not monitored or
            already downloaded.

        format_preference (Sequence[str], optional): Extensions, without
            dot-prefix, in order of preference.
            Defaults to ().

    Raises:
        ImportFailure: There is nothing to import.

    Returns:
        List[SelectedUnit]: What to import, at most one for each issue.
    """
    monitored = {
        i.id for i in volume_issues if i.monitored
    }.union(explicit_issues)
    wanted = _get_wanted_issues(volume_issues, explicit_issues)

    matches: List[SelectedUnit] = []
    for match in _match_units(units, volume_data, volume_issues):
        unit = match.unit
        if not any(i.id in wanted for i in match.issues):
            matches.append(match)
            continue

        if (
            cover_regex.search(extensionless_filepath(basename(unit.name)))
            or variant_regex.search(unit.inner_name)
        ):
            # Either a complete issue with a different cover, or only the cover
            pages = (
                len(unit.files)
                if unit.is_page_folder else
                _count_pages(unit.files[0], unit.member)
            )
            if pages is None or pages < MIN_ISSUE_PAGES:
                LOGGER.debug('Skipping cover in pack: %s', unit.name)
                continue
            match = replace(match, unit=replace(match.unit, is_variant=True))

        matches.append(match)

    if not matches:
        raise ImportFailure('No file in the download matches the volume')

    def rank(match: SelectedUnit):
        unit = match.unit
        extension = recognize_extension(unit.name).lower().lstrip('.')
        file_year = unit.efd['year'] if unit.efd else None
        issue_date = match.issues[0].date
        return (
            len(match.issues),
            unit.is_variant,
            (
                file_year is not None and issue_date is not None
                and abs(file_year - extract_year_from_date(issue_date, 0)) > 1
            ),
            (
                format_preference.index(extension)
                if extension in format_preference else
                len(format_preference)
            ),
            -unit.size,
            unit.name
        )

    selection: List[SelectedUnit] = []
    covered: Set[int] = set()
    for match in sorted(matches, key=rank):
        issue_ids = {i.id for i in match.issues}
        if (
            issue_ids.intersection(wanted).difference(covered)
            # A file with multiple issues shouldn't bring along unwanted issues
            and issue_ids.issubset(monitored)
        ):
            selection.append(match)
            covered.update(issue_ids)

    if not selection:
        raise ImportFailure(
            'The download only has issues that are not monitored or are '
            'already downloaded'
        )

    return sorted(
        selection,
        key=lambda s: (s.issues[0].calculated_issue_number, s.unit.name)
    )


def _select_only_unit(
    unit: ComicUnit,
    volume_data: VolumeData,
    volume_issues: List[IssueData],
    end_year: Union[int, None],
    explicit_issues: Collection[int]
) -> SelectedUnit:
    """There is only one comic in the download, so it's what was asked for,
    unless the name says otherwise.

    Raises:
        ImportFailure: The name says it's something else.
    """
    asked_for = tuple(i for i in volume_issues if i.id in explicit_issues)
    match = _match_unit(unit, volume_data, volume_issues, end_year)
    if match is not None and (
        not asked_for
        or {i.id for i in match.issues}.intersection(explicit_issues)
    ):
        return match

    if match is None and asked_for:
        efd = _filename_data_options(unit)[-1]
        if (
            efd['issue_number'] is None
            or volume_data.special_version in ONE_ISSUE_VERSIONS
            or any(
                i.id in explicit_issues
                for i in _find_issues(efd, volume_data, volume_issues)
            )
        ):
            return SelectedUnit(unit, asked_for)

    raise ImportFailure(
        'The file in the download does not match '
        + ('the issue' if asked_for else 'the volume')
    )


# region Placing
def _detect_extension(extension: str, content_file: str) -> str:
    """Get the extension that fits the content of the file.

    Args:
        extension (str): The current extension, with dot-prefix.
        content_file (str): The file. Its name is not used.

    Returns:
        str: The extension, with dot-prefix.
    """
    current = extension.lower().lstrip('.')
    detected = get_archive_mimetype(content_file)
    if current not in ARCHIVE_EXTENSIONS or detected is None:
        return extension.lower()

    if current in FileConstants.CB_TO_ARCHIVE_EXTENSIONS:
        for cb_ext, normal_ext in FileConstants.CB_TO_ARCHIVE_EXTENSIONS.items():
            if normal_ext == detected:
                return '.' + cb_ext

    return '.' + detected


def _is_intact_comic(content_file: str, extension: str) -> Union[bool, None]:
    """Check the content of a file before it replaces another one.

    Args:
        content_file (str): The file. Its name is not used.
        extension (str): The extension that it's supposed to have, with
            dot-prefix.

    Returns:
        Union[bool, None]: Whether it's an intact comic with pages, or `None` if
            we can't check that for this type of file, or if it's a rar file
            that is damaged or that isn't supported completely.
    """
    archive_type = get_archive_mimetype(content_file)
    if archive_type is None:
        if extension.lower().lstrip('.') in ('cbz', 'zip', 'cbr', 'rar'):
            return False
        if extension.lower() == '.pdf':
            with open(content_file, 'rb') as f:
                return b'%PDF-' in f.read(1024)
        return None

    if archive_type == 'rar' and not is_archive_tool_installed():
        return None

    try:
        if archive_type == 'zip':
            with ZipFile(content_file, 'r') as zip:
                if zip.testzip() is not None:
                    return False

        has_pages = any(
            _is_image(name) and not _is_junk(name)
            for name in list_archive(content_file) or ()
        )
        if (
            has_pages
            and archive_type == 'rar'
            and not is_rar_intact(content_file)
        ):
            return None
        return has_pages

    except (BadZipFile, OSError, RuntimeError, ValueError,
            NotImplementedError, EOFError, zlib_error):
        return False


def _issues_of_file(filepath: str) -> Set[int]:
    return {
        row[0] for row in get_db().execute("""
            SELECT if.issue_id
            FROM issues_files if
            INNER JOIN files f
            ON if.file_id = f.id
            WHERE f.filepath = ?;
            """,
            (filepath,)
        )
    }


def _bind_file(filepath: str, issue_ids: Set[int], strict: bool) -> None:
    """Make sure that the file is matched to the issues that it was imported
    for, in case the scan understands the name differently.

    Args:
        filepath (str): The file.
        issue_ids (Set[int]): The IDs of the issues that it's for.
        strict (bool): Also correct a match to other issues.
    """
    current = _issues_of_file(filepath)
    if current == issue_ids or (current and not strict):
        return

    file_id = FilesDB.add_file(filepath)
    cursor = get_db()
    cursor.execute("DELETE FROM volume_files WHERE file_id = ?;", (file_id,))
    cursor.execute("DELETE FROM issues_files WHERE file_id = ?;", (file_id,))
    cursor.executemany(
        "INSERT INTO issues_files(file_id, issue_id, forced) VALUES (?, ?, 1);",
        ((file_id, issue_id) for issue_id in issue_ids)
    )
    return


def _remove_new_files(files: Collection[str], volume_folder: str) -> None:
    for file in files:
        remove_quietly(file)
        delete_empty_parent_folders(dirname(file), volume_folder)
    return


def _place_units(
    selection: Sequence[SelectedUnit],
    volume_data: VolumeData,
    default_name: Union[str, None],
    protect_source: bool
) -> Tuple[Dict[str, Tuple[IssueData, ...]], List[str]]:
    """Put the selected comics in the volume folder. First everything is copied
    to hidden files, and only when that succeeded they get their final name. If
    even that fails, everything is put back. So on a failure, nothing is left
    behind and nothing is lost.

    Args:
        selection (Sequence[SelectedUnit]): What to import.

        volume_data (VolumeData): The data of the volume.

        default_name (Union[str, None]): The name, without extension, to give
            to the file. Only for when there is only one.

        protect_source (bool): Whether the source has to stay completely
            independent of the library, so no hardlinks.

    Raises:
        ImportFailure: Not enough space, copying failed, or a file would replace
            a good one while it isn't a readable comic.

    Returns:
        Tuple[Dict[str, Tuple[IssueData, ...]], List[str]]: The resulting files,
            mapped to the issues that they're for, and the ones of those that
            didn't replace an existing file.
    """
    settings = Settings().sv
    volume_folder = volume_data.folder
    create_folder(volume_folder)

    needed = sum(s.unit.size for s in selection)
    if not has_free_space(volume_folder, needed):
        raise ImportFailure(
            'Not enough free space in the root folder to import the download'
        )

    def get_name(selected: SelectedUnit) -> str:
        if default_name is not None:
            return default_name

        if settings.rename_downloaded_files and selected.issues:
            numbers = [i.calculated_issue_number for i in selected.issues]
            try:
                return generate_issue_name(
                    volume_data,
                    (numbers[0], numbers[-1]) if len(numbers) > 1 else numbers[0]
                )
            except IssueNotFound:
                pass

        name = basename(selected.unit.name.replace('\\', '/'))
        if not selected.unit.is_page_folder:
            name = extensionless_filepath(name)
        name = _remove_order_prefix(name)
        return sanitize_filename(
            name, settings.replace_illegal_characters
        ).replace('/', '').lstrip('.') or 'Unknown'

    take_file = copy_to_temp if protect_source else link_or_copy_to_temp
    planned: List[Tuple[str, str, bool, Tuple[IssueData, ...]]] = []
    planned_targets: Set[str] = set()
    placed: List[str] = []
    replaced: Dict[str, str] = {}

    try:
        for selected in selection:
            unit = selected.unit
            body = join(volume_folder, get_name(selected))
            issue_ids = {i.id for i in selected.issues}

            if unit.is_page_folder:
                target_folder, index = body, 1
                while exists(target_folder) or target_folder in planned_targets:
                    target_folder = f'{body} ({index})'
                    index += 1
                planned_targets.add(target_folder)
                create_folder(dirname(target_folder))
                for page in unit.files:
                    planned.append((
                        take_file(page, volume_folder),
                        join(target_folder, basename(page)),
                        False,
                        selected.issues
                    ))
                continue

            create_folder(dirname(body))
            if unit.member is None:
                temp_file = take_file(unit.files[0], dirname(body))
            else:
                temp_file = _extract_member(
                    unit.files[0], unit.member, dirname(body)
                )
            planned.append((temp_file, '', False, selected.issues))

            if stat(temp_file).st_size != unit.size:
                raise ImportFailure(
                    f'File is not complete: {basename(unit.name)}'
                )

            extension = _detect_extension(
                recognize_extension(unit.name), temp_file
            )
            target, index, replaces = body + extension, 1, False
            while True:
                if target not in planned_targets:
                    if not exists(target):
                        break
                    if (
                        issue_ids and _issues_of_file(target) == issue_ids
                        and not get_protected_files((target,))
                    ):
                        # File is for exactly the same issue(s)
                        is_intact = _is_intact_comic(temp_file, extension)
                        if is_intact is False:
                            raise ImportFailure(
                                'File is not a readable comic, so not '
                                'replacing the current file with it: '
                                + basename(unit.name)
                            )
                        if is_intact:
                            replaces = True
                            break
                target = f'{body} ({index}){extension}'
                index += 1

            planned_targets.add(target)
            planned[-1] = (temp_file, target, replaces, selected.issues)

        result: Dict[str, Tuple[IssueData, ...]] = {}
        for temp_file, target, replaces, issues in planned:
            create_folder(dirname(target))
            if replaces:
                LOGGER.info('Replacing file of the same issue: %s', target)
                replaced[target] = link_or_copy_to_temp(target, dirname(target))
                commit_replace(temp_file, target)
            else:
                commit_new(temp_file, target)
                placed.append(target)
            result[target] = issues

    except BaseException as e:
        _remove_new_files(placed, volume_folder)
        for target, backup in replaced.items():
            try:
                commit_replace(backup, target)
            except OSError:
                LOGGER.exception('Failed to put back %s: ', target)

        if not isinstance(e, OSError):
            raise
        raise ImportFailure(
            f'Could not copy the download to the library: {e.strerror or e}'
        ) from e

    finally:
        # Files that got their final name are not affected
        for temp_file, *_ in planned:
            remove_quietly(temp_file)
        for backup in replaced.values():
            remove_quietly(backup)

    return result, placed


# region Importing
def _register_files(
    volume_id: int,
    files: Dict[str, Tuple[IssueData, ...]],
    strict: bool
) -> None:
    """Match the files in the volume folder to the issues that they were imported
    for. Tried multiple times when the database is locked.

    Args:
        volume_id (int): The ID of the volume.
        files (Dict[str, Tuple[IssueData, ...]]): The files, mapped to the issues
            that they're for.
        strict (bool): Also correct a match to other issues.

    Raises:
        OperationalError: The database keeps failing.
    """
    for tries_left in reversed(range(Constants.DB_FAILURE_RETRIES)):
        try:
            scan_files(
                volume_id,
                filepath_filter=list(files),
                update_websocket=True
            )
            for file, issues in files.items():
                if _is_image(file) or not issues:
                    continue
                _bind_file(file, {i.id for i in issues}, strict)
                FilesDB.update_size(file)
            commit()
            return

        except OperationalError:
            get_db().connection.rollback()
            if not tries_left:
                raise
            LOGGER.warning('Database failed while importing, trying again')
            sleep(Constants.DB_FAILURE_DELAY)


def import_files(
    source: str,
    volume_id: int,
    explicit_issues: Collection[int],
    default_name: str,
    protect_source: bool
) -> List[str]:
    """Import a completed download in to the volume folder and match the files
    to the issues. The source is left as it is.

    Args:
        source (str): The file or folder that was downloaded.

        volume_id (int): The ID of the volume that it's for.

        explicit_issues (Collection[int]): The IDs of the issues that the user
            asked for specifically.

        default_name (str): The name, without extension, for the file when the
            download is only one comic.

        protect_source (bool): Whether the source has to stay completely
            independent of the library, because it's still used.

    Raises:
        ImportFailure: Nothing was imported.

    Returns:
        List[str]: The files that are now in the library.
    """
    if not exists(source):
        raise ImportFailure('The downloaded files could not be found')

    source = source.rstrip('/\\') or source
    if islink(source) and not is_link_inside(
        source, realpath(dirname(source))
    ):
        raise ImportFailure('The download is a link to somewhere else')

    settings = Settings().sv
    volume = Volume(volume_id)
    volume_data = volume.get_data()
    volume_issues = volume.get_issues()
    volume_issues.sort(key=lambda i: (i.calculated_issue_number, i.id))
    end_year = volume.get_ending_year() or volume_data.year

    if volume_data.special_version in ONE_ISSUE_VERSIONS:
        # There's nothing else that could have been asked for
        explicit_issues = {i.id for i in volume_issues[:1]}

    create_folder(settings.download_folder)
    with TemporaryDirectory(
        dir=settings.download_folder, prefix=TEMP_PREFIX
    ) as staging:
        units = collect_units(
            source, staging,
            open_archives=settings.import_only_monitored
        )
        if not units:
            raise ImportFailure('There are no comics in the download')

        strict = len(units) > 1
        single_name = None
        if not strict and isfile(source) and units[0].member is None:
            # Download is a plain file, for which it was already checked that
            # it matches when the download was added
            single_name = default_name
            selection = [SelectedUnit(units[0], tuple(
                i for i in volume_issues if i.id in explicit_issues
            ))]

        elif not strict:
            selection = [_select_only_unit(
                units[0], volume_data, volume_issues, end_year, explicit_issues
            )]

        elif settings.import_only_monitored:
            selection = select_units(
                units, volume_data, volume_issues, explicit_issues,
                settings.format_preference
            )

        else:
            selection = [
                match
                for match in (
                    _match_unit(u, volume_data, volume_issues, end_year)
                    for u in units
                )
                if match is not None
            ]
            if not selection:
                raise ImportFailure(
                    'No file in the download matches the volume'
                )

        LOGGER.info(
            'Importing %d of the %d comics in the download',
            len(selection), len(units)
        )
        files, new_files = _place_units(
            selection, volume_data, single_name, protect_source
        )

    register_own_files(files)
    try:
        _register_files(volume_id, files, strict)
    except BaseException:
        # Otherwise they'd be there twice when it's imported again
        LOGGER.error(
            'Removing the %d new files again, as registering them failed',
            len(new_files)
        )
        _remove_new_files(new_files, volume_data.folder)
        raise

    return list(files)


def is_safe_to_delete(source: str, keep: Collection[str]) -> bool:
    """Check whether deleting the source doesn't also delete a folder that
    is still needed, in case the location of the download is incorrect.

    Args:
        source (str): The file or folder that was downloaded.
        keep (Collection[str]): Folders that should not be deleted.

    Returns:
        bool: Whether it's safe.
    """
    return not isdir(source) or not any(
        folder_is_inside_folder(source, folder)
        for folder in keep
        if folder
    )
