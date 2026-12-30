# -*- coding: utf-8 -*-

from datetime import datetime
from json import JSONDecodeError, dumps, load, loads
from math import isfinite
from os import stat, utime
from os.path import basename, dirname, isdir, isfile, join, splitext
from re import match, sub
from shutil import copyfileobj, copystat
from typing import Dict, List, Union, cast
from xml.etree import ElementTree  # nosec B405 # only used to create XML
from zipfile import ZipFile, ZipInfo

from bs4 import BeautifulSoup
from defusedxml import ElementTree as DefusedElementTree

from backend.base.archives import (ArchiveError, list_archive,
                                   list_archive_files, open_from_archive,
                                   read_from_archive)
from backend.base.atomic import (commit_replace, copy_ownership, copy_to_temp,
                                 remove_quietly, temp_filepath, write_file)
from backend.base.definitions import (SV_TO_SHORT_TERM, Constants,
                                      ExtendedIssueFileMetadata,
                                      FileConstants, IssueData,
                                      IssueFileMetadata, VolumeData,
                                      VolumeFileMetadata)
from backend.base.files import (create_folder, extensionless_filepath,
                                get_archive_mimetype)
from backend.base.logging import LOGGER
from backend.implementations.comicvine import clean_description
from backend.internals.db_models import FilesDB

_FIELD_MAPPING = {
    "Series": ("series", str),
    "Volume": ("volume_number", str),
    "Format": ("format", str),
    "Publisher": ("publisher", str),
    "Number": ("issue_number", str),
    "Title": ("issue_title", str),
    "Summary": ("issue_description", str),
    "Notes": ("notes", str),
    "Year": ("issue_year", str),
    "Month": ("issue_month", str),
    "Day": ("issue_day", str),
    "Web": ("issue_site_url", str),
    "CoverArtist": ("cover_artist", list),
    "Writer": ("writer", list),
    "Penciller": ("penciller", list),
    "Inker": ("inker", list),
    "Colorist": ("colorist", list),
    "Letterer": ("letterer", list),
    "Editor": ("editor", list),
    "Characters": ("characters", list),
    "Teams": ("teams", list),
    "Locations": ("locations", list),
    "StoryArc": ("storyarc", list)
}


_ARCHIVE_EXTENSIONS = (".cbz", ".zip", ".cbr", ".rar")


def _is_writable_archive(filepath: str) -> bool:
    """Whether metadata can be put inside the file. That's only possible for ZIP
    files. The contents are checked because the extension is often wrong.

    Args:
        filepath (str): The path to the file.

    Returns:
        bool: Whether it's possible.
    """
    try:
        return (
            splitext(filepath)[1].lower() in _ARCHIVE_EXTENSIONS
            and get_archive_mimetype(filepath) == "zip"
        )
    except OSError:
        return False


# region Get Content
def get_volume_metadata_contents(
    filepath: str
) -> Union[VolumeFileMetadata, None]:
    """Get the metadata from a volume's folder.

    Args:
        filepath (str): The path to a volume folder or its metadata file.

    Returns:
        Union[VolumeFileMetadata, None]: The metadata, or `None` if the file is
            missing or invalid.
    """
    if isdir(filepath):
        filepath = join(filepath, "series.json")
    elif basename(filepath).lower() != "series.json":
        return None

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            contents = load(f)
    except (OSError, UnicodeDecodeError, JSONDecodeError):
        return None

    if not (
        isinstance(contents, dict)
        and isinstance(contents.get("metadata"), dict)
    ):
        return None

    return cast(VolumeFileMetadata, contents["metadata"])


def get_issue_metadata_contents(
    filepath: str
) -> Union[IssueFileMetadata, None]:
    """Get the metadata of an issue file.

    Args:
        filepath (str): The filepath to an issue file (that the metadata file
            is in), metadata file directly or folder that it is in.

    Returns:
        Union[IssueFileMetadata, None]: The metadata found in the file, or `None`
            if no metadata file could be found.
    """
    if isdir(filepath):
        if isfile(join(filepath, "ComicInfo.xml")):
            filepath = join(filepath, "ComicInfo.xml")
        else:
            return None

    if basename(filepath).lower() == "comicinfo.xml":
        with open(filepath, "rb") as f:
            contents = f.read(Constants.METADATA_MAX_SIZE)

    else:
        # Files that we can't write to have a sidecar file,
        # which is then newer than what's inside the archive.
        sidecar_filepath = extensionless_filepath(filepath) + ".xml"
        if not _is_writable_archive(filepath) and isfile(sidecar_filepath):
            with open(sidecar_filepath, "rb") as f:
                contents = f.read(Constants.METADATA_MAX_SIZE)

        elif splitext(filepath)[1].lower() in _ARCHIVE_EXTENSIONS:
            try:
                matching_files = [
                    file
                    for file in list_archive(filepath)
                    if file.lower() == "comicinfo.xml"
                ]
                if not matching_files:
                    # File doesn't exist in archive
                    return None
                contents = read_from_archive(filepath, matching_files[0])

            except ArchiveError as e:
                LOGGER.debug("No metadata from %s: %s", filepath, e)
                return None

        else:
            return None

    try:
        xml = DefusedElementTree.XML(contents)
    except (DefusedElementTree.ParseError, ValueError):
        # Invalid or malicious content
        return None

    def extract_list(key: str) -> Union[List[str], None]:
        raw_value = xml.findtext(key)
        if raw_value is None:
            # Not present
            return None
        if not raw_value:
            # Empty value
            return []
        # Filled value
        return raw_value.split(", ")

    result = cast(IssueFileMetadata, {
        data_key: (
            xml.findtext(file_key)
            if type_key is str else
            extract_list(file_key)
        )
        for file_key, (data_key, type_key) in _FIELD_MAPPING.items()
    })

    return result


# region Build Content
def _clean_summary(description: str) -> str:
    """Clean a volume/issue description and turn it from html into text.

    Args:
        description (str): The full issue description in HTML.

    Returns:
        str: The cleaned description.
    """
    soup = BeautifulSoup(clean_description(description), 'html.parser')
    text = soup.get_text(" ").replace('\xa0', ' ')
    text = sub(r'\n+', ' ', text)
    return " ".join(text.split())


def _build_series_json(
    volume_data: VolumeData,
    issue_data: List[IssueData]
) -> str:
    """Build the metadata dictionary for a volume.

    Args:
        volume_data (VolumeData): The data of the volume.
        issue_data (List[IssueData]): The data of the issues in the volume.

    Returns:
        str: The resulting series json.
    """
    series_json = {"metadata": {
        "type": "comicSeries",
        "publisher": volume_data.publisher,
        "imprint": None,
        "name": volume_data.title,
        "comicid": volume_data.comicvine_id,
        "year": volume_data.year,
        "description_text": _clean_summary(volume_data.description),
        "description_formatted": volume_data.description,
        "volume": volume_data.volume_number,
        "booktype": SV_TO_SHORT_TERM.get(volume_data.special_version, ""),
        "age_rating": None,
        "collects": None,
        "comic_image": None,
        "total_issues": len(issue_data),
        "publication_run": "",
        "status": ""
    }}

    return dumps(series_json, indent=4, ensure_ascii=False)


def _build_comicinfo(
    volume_data: VolumeData,
    issue_datas: List[IssueData],
    extended_issue_datas: Dict[int, ExtendedIssueFileMetadata]
) -> str:
    """Build the ComicInfo xml data structure.

    Args:
        volume_data (VolumeData): The data of the volume that the file is for.
        issue_datas (List[IssueData]): The data of the issues that the file
            covers.
        extended_issue_datas (Dict[int, ExtendedIssueFileMetadata]): The map
            from the issue IDs to their extended metadata.

    Returns:
        str: The resulting ComicInfo xml.
    """
    if len(issue_datas) == 1:
        number = issue_datas[0].issue_number
    else:
        number = f"{issue_datas[0].issue_number}-{issue_datas[-1].issue_number}"

    if extended_issue_datas:
        extended_fields = {
            file_key: []
            for file_key, (data_key, _) in _FIELD_MAPPING.items()
            if data_key in ExtendedIssueFileMetadata.__annotations__
        }
        for issue in issue_datas:
            if issue.comicvine_id not in extended_issue_datas:
                continue

            extended_data = extended_issue_datas[issue.comicvine_id]
            for extended_key, extended_list in extended_fields.items():
                for entry in extended_data[_FIELD_MAPPING[extended_key][0]]:
                    if entry not in extended_list:
                        extended_list.append(entry)

    else:
        extended_fields = {}

    fields: Dict[str, str] = {
        "Series": volume_data.title,
        "Volume": str(volume_data.volume_number),
        "Publisher": str(volume_data.publisher),
        "Format": SV_TO_SHORT_TERM.get(volume_data.special_version, ""),
        "Web": issue_datas[0].site_url or volume_data.site_url,
        "Number": number,
        "Title": "; ".join((i.title for i in issue_datas if i.title)),
        "Summary": "\n\n".join((
            _clean_summary(i.description)
            for i in issue_datas
            if i.description
        )),
        "Notes": "Exported by Inkwell. [CVID 4000-%s]" % (
            ',4000-'.join((str(i.comicvine_id) for i in issue_datas))
        )
    }

    try:
        date = datetime.strptime(issue_datas[0].date or '', '%Y-%m-%d')
        fields.update({
            'Year': str(date.year),
            'Month': str(date.month),
            'Day': str(date.day)
        })
    except ValueError:
        fields['Year'] = str(volume_data.year or "")

    fields.update({
        file_key: ", ".join(value_set)
        for file_key, value_set in extended_fields.items()
    })

    xml_root = ElementTree.Element("ComicInfo")
    for key in _FIELD_MAPPING:
        if key not in fields:
            continue
        ElementTree.SubElement(xml_root, key).text = fields[key]

    if hasattr(ElementTree, 'indent'): # >= 3.9
        ElementTree.indent(xml_root, space='  ')

    return ElementTree.tostring(
        xml_root,
        encoding='utf-8',
        xml_declaration=True
    ).decode("utf-8")


def get_sidecar_issue_number(issue_data: IssueData) -> Union[int, float, None]:
    """Get the issue number as an actual number.

    Args:
        issue_data (IssueData): The data of the issue.

    Returns:
        Union[int, float, None]: The number, or `None` if the issue isn't
            numbered with a number (e.g. 'Annual 1').
    """
    raw_number = issue_data.issue_number.strip()
    if raw_number in ('1/2', '1-2'):
        # '1/2' is stored as '1-2'
        number = 0.5
    else:
        try:
            number = float(raw_number)
        except ValueError:
            if not match(r'-?[\d½¼]', raw_number):
                return None
            number = issue_data.calculated_issue_number

    if not isfinite(number):
        return None
    return int(number) if number == int(number) else number


def build_reader_sidecar(
    volume_data: VolumeData,
    issue_datas: List[IssueData],
    title: str,
    series_name: str,
    series_total: int,
    writers: List[str],
    published_date: Union[str, None]
) -> str:
    """Build the contents of the JSON metadata file that Grimmory reads when it
    is next to a comic file.

    Args:
        volume_data (VolumeData): The data of the volume that the file is for.
        issue_datas (List[IssueData]): The data of the issues that the file
            covers.
        title (str): The title of the file.
        series_name (str): The name of the series, which should be unique.
        series_total (int): The amount of issues in the series.
        writers (List[str]): The writers of the issues.
        published_date (Union[str, None]): The date, in `YYYY-MM-DD` format.

    Returns:
        str: The resulting JSON.
    """
    if not match(r'\d{4}-\d{2}-\d{2}$', published_date or ''):
        published_date = None

    # Key is left out if there is no value for it
    metadata = {
        "title": title,
        "subtitle": "; ".join(i.title for i in issue_datas if i.title),
        "authors": writers,
        "publisher": volume_data.publisher,
        "publishedDate": published_date,
        "description": "\n\n".join(
            _clean_summary(i.description)
            for i in issue_datas
            if i.description
        ),
        "series": {
            k: v
            for k, v in {
                "name": series_name,
                "number": get_sidecar_issue_number(issue_datas[0]),
                "total": series_total or None
            }.items()
            if v is not None
        },
        "identifiers": {
            "comicvineId": f"4000-{issue_datas[0].comicvine_id}"
        }
    }

    return dumps(
        {
            "version": "1.0",
            "metadata": {k: v for k, v in metadata.items() if v}
        },
        indent=2,
        ensure_ascii=False
    )


# region Export Content
def export_volume_metadata_file(
    volume_data: VolumeData,
    issue_data: List[IssueData]
) -> None:
    """Export a volume's metadata to a file in its volume folder.

    Args:
        volume_data (VolumeData): The data of the volume to export.
        issue_data (List[IssueData]): The data of the issues in the volume.
    """
    create_folder(volume_data.folder)
    write_file(
        join(volume_data.folder, "series.json"),
        _build_series_json(volume_data, issue_data).encode(),
        overwrite=True
    )
    return


def export_volume_cover_file(cover: bytes, volume_folder: str) -> None:
    """Export a volume cover image to an image file in its volume folder.

    Args:
        cover (bytes): The image data of the volume cover.
        volume_folder (str): The folder to export the image to.
    """
    create_folder(volume_folder)
    write_file(join(volume_folder, "cover.jpg"), cover, overwrite=True)
    return


def build_reader_comicinfo(sidecar: bytes) -> str:
    """Build the ComicInfo xml with the same metadata as the JSON metadata file
    next to a published comic file. Grimmory only reads that file when it's
    asked to, but reads this one when the comic is added.

    Args:
        sidecar (bytes): The JSON, as built by `build_reader_sidecar()`.

    Returns:
        str: The resulting ComicInfo xml.
    """
    metadata = loads(sidecar)["metadata"]
    series = metadata["series"]
    comicvine_id = metadata["identifiers"]["comicvineId"]
    year, month, day = (
        str(int(part)) if part else None
        for part in (metadata.get("publishedDate") or "--").split("-")
    )

    # The order is defined by the schema
    fields = {
        "Title": metadata["title"],
        "Series": series["name"],
        "Number": series.get("number"),
        "Count": series.get("total"),
        "Summary": metadata.get("description"),
        "Notes": f"Exported by Inkwell. [CVID {comicvine_id}]",
        "Year": year,
        "Month": month,
        "Day": day,
        "Writer": ", ".join(metadata.get("authors", [])),
        "Publisher": metadata.get("publisher"),
        "Web": f"https://comicvine.gamespot.com/issue/{comicvine_id}/"
    }

    xml_root = ElementTree.Element("ComicInfo")
    for key, value in fields.items():
        if value is None or value == "":
            continue
        ElementTree.SubElement(xml_root, key).text = sub(
            # Not allowed in XML, not even when escaped
            r'[^\t\n\r\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]', '',
            str(value)
        )
    ElementTree.indent(xml_root, space='  ')

    return ElementTree.tostring(
        xml_root,
        encoding='utf-8',
        xml_declaration=True
    ).decode("utf-8")


def _is_comicinfo(name: str) -> bool:
    return basename(name.replace('\\', '/')).lower() == "comicinfo.xml"


def add_comicinfo_to_zip(xml: str, filepath: str) -> None:
    """Put the metadata into a zip file, instead of any metadata that is
    already in there.

    Args:
        xml (str): The ComicInfo xml.
        filepath (str): The path to the zip file.
    """
    _export_to_zip(xml, filepath, any_folder=True)
    return


def convert_rar_to_temp_zip(xml: str, filepath: str, folder: str) -> str:
    """Make a zip file with the contents of a rar file and the metadata. The
    rar file is only ever read.

    Args:
        xml (str): The ComicInfo xml.
        filepath (str): The path to the rar file.
        folder (str): The folder to put the resulting hidden file in.

    Raises:
        ArchiveError: Not everything in the rar file can be read.

    Returns:
        str: The path to the hidden file.
    """
    files = list_archive_files(filepath)
    if any(
        name not in files
        and name.lower().endswith(FileConstants.IMAGE_EXTENSIONS)
        for name in list_archive(filepath)
    ):
        raise ArchiveError(f"RAR file contains links: {filepath}")

    source_stat = stat(filepath)
    temp_file = temp_filepath(folder)
    try:
        with ZipFile(temp_file, "x") as target_zip:
            for name in files:
                if _is_comicinfo(name):
                    continue
                with open_from_archive(filepath, name, folder) as source, \
                    target_zip.open(ZipInfo(name), "w", force_zip64=True) \
                    as target:
                    copyfileobj(source, target, 2 ** 20) # type: ignore
            target_zip.writestr(ZipInfo("ComicInfo.xml"), xml)

        utime(temp_file, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
    except BaseException:
        remove_quietly(temp_file)
        raise
    return temp_file


def _export_to_zip(
    xml: str,
    filepath: str,
    any_folder: bool = False
) -> None:
    """Put the metadata into a ComicInfo.xml file inside the zip. Handles both
    when the file doesn't contain one yet and when it does. The file is replaced
    instead of changed, because there could be hardlinks to it that shouldn't
    change, like the file of a torrent.

    Args:
        xml (str): The ComicInfo xml.
        filepath (str): The path to the zip file.
        any_folder (bool, optional): Also replace the metadata files that are
            in a folder inside the zip.
            Defaults to False.
    """
    def is_metadata_file(name: str) -> bool:
        return name.lower() == "comicinfo.xml" or (
            any_folder and _is_comicinfo(name)
        )

    with ZipFile(filepath, "r") as source_zip:
        has_metadata_file = any(
            is_metadata_file(existing_file)
            for existing_file in source_zip.namelist()
        )

    temp_file = temp_filepath(dirname(filepath))
    try:
        if not has_metadata_file:
            temp_file = copy_to_temp(filepath, dirname(filepath))
            with ZipFile(temp_file, "a") as zip:
                zip.writestr(ZipInfo("ComicInfo.xml"), xml)

        else:
            with ZipFile(filepath, "r") as source_zip, \
                ZipFile(temp_file, "x") as target_zip:

                target_zip.comment = source_zip.comment
                for item in source_zip.infolist():
                    if is_metadata_file(item.filename):
                        continue
                    if item.is_dir():
                        target_zip.writestr(item, b"")
                        continue
                    with source_zip.open(item) as source, target_zip.open(
                        item, "w", force_zip64=item.file_size > 2 ** 30
                    ) as target:
                        copyfileobj(source, target, 2 ** 20)
                target_zip.writestr(ZipInfo("ComicInfo.xml"), xml)

        copystat(filepath, temp_file)
        copy_ownership(filepath, temp_file)
        commit_replace(temp_file, filepath)

    except BaseException:
        remove_quietly(temp_file)
        raise
    return


def export_issue_metadata(
    filepath: str,
    volume_data: VolumeData,
    issue_datas: List[IssueData],
    extended_issue_datas: Dict[int, ExtendedIssueFileMetadata]
) -> None:
    """Export the metadata to the file of the issue.

    Args:
        filepath (str): The path to the issue file.
        volume_data (VolumeData): The data of the volume that the file is for.
        issue_datas (List[IssueData]): The data of the issues that the file
            covers.
        extended_issue_datas (Dict[int, ExtendedIssueFileMetadata]): The map
            from the issue IDs to their extended metadata.
    """
    xml = _build_comicinfo(volume_data, issue_datas, extended_issue_datas)

    if isdir(filepath):
        filepath = join(filepath, "ComicInfo.xml")

    if basename(filepath).lower() == "comicinfo.xml":
        write_file(filepath, xml.encode(), overwrite=True)

    elif _is_writable_archive(filepath):
        _export_to_zip(xml, filepath)

    else:
        # Including RAR files, because we can't write to those
        sidecar_filepath = extensionless_filepath(filepath) + ".xml"
        write_file(sidecar_filepath, xml.encode(), overwrite=True)

    FilesDB.update_size(filepath)
    return
