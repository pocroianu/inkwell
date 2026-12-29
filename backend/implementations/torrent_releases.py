# -*- coding: utf-8 -*-

"""
Understanding the releases on torrent trackers, especially packs
"""

from re import IGNORECASE, compile
from typing import List, Tuple, Union

from backend.base.definitions import (FileConstants, IssueData,
                                      SearchResultData, SpecialVersion,
                                      VolumeData)
from backend.base.file_extraction import (extract_filename_data,
                                          refine_special_version)
from backend.base.helpers import (extract_year_from_date, force_range,
                                  strongly_normalize_string)
from backend.implementations.matching import (folder_extraction_filter,
                                              match_title, match_year)

# autopep8: off
vip_regex = compile(r'\s*[\[\(\{]\s*VIP\s*[\]\)\}]', IGNORECASE)
release_flags_regex = compile(r'\s*\[(?:[^\[\]/]+\s/\s[^\[\]]+|[A-Z]{2}[A-Z0-9 ,]*)\]\s*$')
release_author_regex = compile(r'(?<=\S)\s+by\s+(?:(?!\sby\s)[^\[\]\(\)#\d])+$')
year_regex = compile(r'(?<!\d)((?:18|19|20)\d{2})(?:\s*-\s*((?:18|19|20)\d{2}|\d{2}))?(?!\d)')
pack_keyword_regex = compile(r'\b(?:chronolog\w*|complete|packs?|collection|archives?|year)\b')
complete_run_regex = compile(r'\b(?:complete|packs?|full run|run|collection)\b')
publisher_generic_regex = compile(r'\b(?:comics?|publish\w*|publications?|entertainment|press|inc|llc|ltd|group|books?|magazines?|worldwide|studios?|productions?|company|co)\b')
pack_filler_regex = compile(r'\b(?:the|all|of|from|and|in|comics?|issues?|by|releases?|digital|scans?|cb[zr7t])\b|[^a-z0-9]')
# autopep8: on

PUBLISHER_ALIASES = {
    'timely': 'marvel',
    'atlas': 'marvel',
    'detective': 'dc',
    'national': 'dc',
    'national periodical': 'dc',
    'national allied': 'dc'
}
"Historical names of publishers to the name that packs use"

UNINSPECTABLE_EXTENSIONS = ('.zip', '.rar', '.7z', '.7zip', '.tar', '.tar.gz')
"The archives in which releasers put multiple comics"


# region Titles
def is_vip_release(title: str) -> bool:
    """Check whether the title of a release has a VIP marker, meaning that it
    can only be downloaded by some of the users of the tracker.

    Args:
        title (str): The title of the release.

    Returns:
        bool: Whether it has the marker.
    """
    return vip_regex.search(title) is not None


def clean_release_title(title: str) -> str:
    """Remove the parts from the title of a release that are not about the
    comic itself, as they get in the way of extracting data from it.

    ```
    >>> clean_release_title("Batman #1-50 by Some Writer [ENG / CBZ] [VIP]")
    'Batman #1-50'
    ```

    Args:
        title (str): The title of the release.

    Returns:
        str: The cleaned title.
    """
    result = vip_regex.sub('', title).strip()
    without_flags = release_flags_regex.sub('', result)
    if without_flags != result:
        # Only titles with flags have the author added
        result = release_author_regex.sub('', without_flags)
    return result.strip() or title


# region Packs
def get_publisher_name(publisher: Union[str, None]) -> str:
    """Get the name that's used for a publisher in the titles of packs.

    ```
    >>> get_publisher_name("DC Comics")
    'dc'
    ```

    Args:
        publisher (Union[str, None]): The publisher of the volume.

    Returns:
        str: The name in lowercase, or an empty string if there is none.
    """
    if not publisher:
        return ''

    name = strongly_normalize_string(publisher).lower()
    name = ' '.join(
        publisher_generic_regex.sub('', name.replace('.', '')).split()
    )
    return PUBLISHER_ALIASES.get(name, name)


def _get_year_ranges(title: str) -> List[Tuple[int, int]]:
    result = []
    for start, end in year_regex.findall(title):
        if len(end) == 2:
            end = start[:2] + end
        start_year, end_year = int(start), int(end or start)
        if start_year <= end_year:
            result.append((start_year, end_year))
    return result


def _get_end_year(
    volume_data: VolumeData,
    volume_issues: List[IssueData]
) -> Union[int, None]:
    years = (extract_year_from_date(i.date) for i in volume_issues)
    return max(filter(None, years), default=volume_data.year)


def get_publisher_pack_reason(
    title: str,
    volume_data: VolumeData,
    years: Tuple[Union[int, None], Union[int, None]]
) -> Union[str, None]:
    """Check whether a release is possibly a pack with everything that a
    publisher released in a certain period, like "Marvel Chronology 1939".

    Args:
        title (str): The title of the release.
        volume_data (VolumeData): The data of the volume.
        years (Tuple[Union[int, None], Union[int, None]]): The first and last
            year of what is wanted.

    Returns:
        Union[str, None]: Why it could be a pack, or `None` if it isn't one.
    """
    publisher = get_publisher_name(volume_data.publisher)
    first_year = years[0] or years[1]
    last_year = years[1] or years[0]
    if not publisher or first_year is None or last_year is None:
        return None

    clean_title = strongly_normalize_string(clean_release_title(title)).lower()
    without_publisher = compile(
        rf'\b{publisher.replace(" ", chr(92) + "s+")}\b'
        if publisher.replace(" ", "").isalnum() else
        r'(?!)'
    ).sub(' ', clean_title, count=1)
    if without_publisher == clean_title:
        return None

    if not any(
        start <= last_year and first_year <= end
        for start, end in _get_year_ranges(clean_title)
    ):
        return None

    # Something like "Marvel Zombies Complete Collection 2005" is about one
    # series, so nothing meaningful should be left in the title.
    leftover = pack_filler_regex.sub('', pack_keyword_regex.sub(
        '', year_regex.sub('', without_publisher)
    ))
    if leftover and 'chronolog' not in clean_title:
        return None

    return "Possibly a pack of everything from the publisher in that period"


def get_series_pack_reason(
    title: str,
    data: SearchResultData,
    volume_data: VolumeData,
    volume_issues: List[IssueData],
    calculated_issue_number: Union[float, None]
) -> Union[str, None]:
    """Check whether a release that isn't a match is possibly a pack of the
    series that contains what is wanted, like "Series (2003-2018) complete".

    Args:
        title (str): The title of the release.
        data (SearchResultData): The data extracted from the title.
        volume_data (VolumeData): The data of the volume.
        volume_issues (List[IssueData]): The issues of the volume.
        calculated_issue_number (Union[float, None]): The number of the wanted
            issue, or `None` if everything of the volume is wanted.

    Returns:
        Union[str, None]: Why it could be a pack, or `None` if it isn't one.
    """
    if volume_data.special_version not in (
        SpecialVersion.NORMAL, SpecialVersion.VOLUME_AS_ISSUE
    ):
        return None

    if data['annual'] != ('annual' in volume_data.title.lower()):
        return None

    if not (
        match_title(volume_data.title, data['series'])
        or match_title(volume_data.alt_title or '', data['series'])
    ):
        return None

    if (
        data['volume_number'] is not None
        and data['volume_number'] != volume_data.volume_number
    ):
        return None

    if not match_year(
        volume_data.year, data['year'],
        _get_end_year(volume_data, volume_issues),
        conservative=True
    ):
        return None

    if isinstance(data['issue_number'], tuple):
        start, end = data['issue_number']
        if any(
            start <= i.calculated_issue_number <= end
            and calculated_issue_number in (None, i.calculated_issue_number)
            for i in volume_issues
        ):
            return "Possibly a pack with a range of issues"
        return None

    if data['issue_number'] is not None:
        return None

    clean_title = strongly_normalize_string(clean_release_title(title)).lower()
    if (
        complete_run_regex.search(clean_title)
        or any(s != e for s, e in _get_year_ranges(clean_title))
    ):
        return "Possibly a pack with the complete series"

    return None


def pack_contains_wanted(
    files: List[str],
    volume_data: VolumeData,
    volume_issues: List[IssueData],
    issue_id: Union[int, None]
) -> bool:
    """Check if any file in a pack is for an issue that is wanted, in the same
    way that files are selected after downloading.

    Args:
        files (List[str]): The relative filepaths of the files in the pack.
        volume_data (VolumeData): The data of the volume.
        volume_issues (List[IssueData]): The issues of the volume.
        issue_id (Union[int, None]): The ID of the wanted issue, or `None` if
            all monitored issues are wanted.

    Returns:
        bool: Whether there is a file for a wanted issue.
    """
    wanted_numbers = [
        i.calculated_issue_number
        for i in volume_issues
        if (i.id == issue_id if issue_id is not None else i.monitored)
    ]
    end_year = _get_end_year(volume_data, volume_issues)

    for file in files:
        if not file.endswith(FileConstants.CONTENT_EXTENSIONS):
            continue

        data = extract_filename_data(file, assume_volume_number=False)
        if not folder_extraction_filter(
            data, volume_data, volume_issues, end_year
        ):
            continue

        data = refine_special_version(volume_data, data)
        if volume_data.special_version not in (
            SpecialVersion.NORMAL, SpecialVersion.VOLUME_AS_ISSUE
        ):
            if wanted_numbers:
                return True
            continue

        if data['issue_number'] is None:
            continue

        start, end = force_range(data['issue_number'])
        if any(start <= n <= end for n in wanted_numbers):
            return True

    return False


def pack_has_archives(files: List[str]) -> bool:
    """Check if a pack has archives that could contain multiple comics.

    Args:
        files (List[str]): The relative filepaths of the files in the pack.

    Returns:
        bool: Whether it has such archives.
    """
    return any(f.lower().endswith(UNINSPECTABLE_EXTENSIONS) for f in files)
