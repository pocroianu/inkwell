# -*- coding: utf-8 -*-

"""
Publishing the issue files of the library in a separate folder, in a clean
structure and with a metadata file next to each file, for a reader application.

Everything that is put in the reader folder is noted down in the database,
including what it looked like at that time. A file that isn't in there, or that
doesn't look like that anymore, is never changed or deleted.
"""

from asyncio import run
from dataclasses import dataclass, field, replace
from hashlib import sha256
from json import dumps, loads
from os import W_OK, access, chmod, rename, rmdir, stat, stat_result
from os.path import (abspath, basename, dirname, isdir, isfile, join, lexists,
                     realpath)
from re import compile
from sqlite3 import DatabaseError
from threading import Lock, RLock, Timer
from time import sleep, time
from typing import Any, Dict, Iterable, List, Sequence, Set, Tuple, Union
from zipfile import BadZipFile
from zlib import error as ZlibError

from requests import RequestException, post

from backend.base.archives import ArchiveError, list_archive_files
from backend.base.atomic import (commit_new, commit_replace, copy_to_temp,
                                 has_free_space, link_to_temp, remove_quietly,
                                 write_file)
from backend.base.custom_exceptions import (CredentialInvalid,
                                            MetadataSourceDataEntryNotFound)
from backend.base.definitions import (Constants, IssueData,
                                      ReaderLinkMode, SpecialVersion,
                                      StatusType, VolumeData)
from backend.base.file_extraction import cover_regex
from backend.base.files import (archive_contains_issues, create_folder,
                                extensionless_filepath,
                                folder_is_inside_folder, get_archive_mimetype,
                                recognize_extension)
from backend.base.helpers import (batched, extract_year_from_date,
                                  first_of_subarrays, sanitize_filename)
from backend.base.logging import LOGGER
from backend.implementations.comicvine import ComicVine
from backend.implementations.metadata_formats import (add_comicinfo_to_zip,
                                                      build_reader_comicinfo,
                                                      build_reader_sidecar,
                                                      convert_rar_to_temp_zip)
from backend.implementations.root_folders import RootFolders
from backend.implementations.volumes import Volume
from backend.internals.db import commit, get_db
from backend.internals.settings import Settings
from backend.internals.status import StatusHandlers

SIDECAR_SUFFIX = '.metadata.json'
MAX_TITLE_BYTES = 120

METADATA_FETCH_LIMIT = 100
"""
Max amount of issues to fetch the metadata of per hour. It costs one request for
each, and ComicVine only allows 200 per hour. The rest is done the next time.
"""
METADATA_FETCH_BATCH = 20
METADATA_RETRY_TIME = 7 * 86400
"After how long to try again if ComicVine didn't know the writers yet"

WEBHOOK_DEBOUNCE = 3.0
WEBHOOK_TIMEOUT = (3.05, 5)

ONE_ISSUE_LABELS = {
    SpecialVersion.TPB: 'Trade Paperback',
    SpecialVersion.ONE_SHOT: 'One-Shot',
    SpecialVersion.HARD_COVER: 'Hardcover',
    SpecialVersion.OMNIBUS: 'Omnibus'
}
FORMAT_SUFFIXES = {
    SpecialVersion.TPB: 'Trade Paperbacks',
    SpecialVersion.VOLUME_AS_ISSUE: 'Trade Paperbacks',
    SpecialVersion.ONE_SHOT: 'One-Shots',
    SpecialVersion.HARD_COVER: 'Hardcovers',
    SpecialVersion.OMNIBUS: 'Omnibuses'
}
"Keeps these apart from the volume with the numbered issues"

READER_EXTENSIONS = {
    '.cbz': '.cbz', '.zip': '.cbz',
    '.cbr': '.cbr', '.rar': '.cbr',
    '.pdf': '.pdf', '.epub': '.epub'
}
"The extensions that can be published, mapped to the extension it'll get"

METADATA_COOLDOWN = 600
"How long to leave ComicVine alone after a failure"

UNREADABLE_ERRORS = (
    ArchiveError, BadZipFile, ZlibError, EOFError,
    # Encrypted, unsupported compression method and invalid header values
    RuntimeError, ValueError
)
"Something is wrong with the archive, instead of with the disk"

number_regex = compile(r'^(-?)(\d+)(.*)$')
export_lock = RLock()


# region Naming
@dataclass(frozen=True)
class SeriesNames:
    folder: str
    "Name of the folder in the reader folder"

    file_title: str
    "What the filenames start with"

    series: str
    "Name of the series in the metadata"


def _clean_part(name: str) -> str:
    """Make text safe to be (part of) the name of a single file or folder"""
    result = (
        sanitize_filename(name, Settings().sv.replace_illegal_characters)
        # Leading slashes could remain after sanitizing
        .replace('/', '').replace('\\', '')
        # Reader would see it as hidden, or it's a relative path
        .strip(' .')
    )
    while len(result.encode('utf-8')) > MAX_TITLE_BYTES:
        result = result[:-1]
    return result.strip(' .')


def get_series_names() -> Dict[int, SeriesNames]:
    """Generate the names to use for each volume in the library, such that all
    are unique. If multiple volumes would get the same name, then the one that
    was added first keeps it.

    Returns:
        Dict[int, SeriesNames]: The volume IDs mapped to their names.
    """
    result: Dict[int, SeriesNames] = {}
    used_folders: Set[str] = set()
    used_series: Set[str] = set()

    for volume_id, comicvine_id, title, year, special_version in get_db().execute(
        """
        SELECT id, comicvine_id, title, year, special_version
        FROM volumes
        ORDER BY id;
        """
    ).fetchall():
        suffix = FORMAT_SUFFIXES.get(SpecialVersion(special_version))
        suffix = f' ({suffix})' if suffix else ''
        year_label = f' ({year})' if year else ''
        cv_label = f' [cv-{comicvine_id}]'

        file_title = _clean_part(title) or f'Volume {comicvine_id}'
        folder = f'{file_title}{year_label}{suffix}'
        if folder.casefold() in used_folders:
            folder += cv_label
        used_folders.add(folder.casefold())

        clean_title = ' '.join(title.split()) or file_title
        for series in (
            f'{clean_title}{suffix}',
            f'{clean_title}{year_label}{suffix}',
            f'{clean_title}{year_label}{suffix}{cv_label}'
        ):
            if series.casefold() not in used_series:
                break
        used_series.add(series.casefold())

        result[volume_id] = SeriesNames(folder, file_title, series)

    return result


def _get_number_label(issue_number: str) -> str:
    """Format an issue number for in a filename, with the padding applied to
    the part before the decimal point."""
    if issue_number in ('1/2', '1-2', '½'):
        # '1/2' is stored as '1-2'
        issue_number = '0.5'
    elif issue_number.endswith('½'):
        issue_number = issue_number[:-1].strip() + '.5'

    match = number_regex.match(issue_number)
    if match:
        sign, number, rest = match.groups()
        issue_number = (
            sign + number.zfill(Settings().sv.issue_padding) + rest
        )
    return _clean_part(issue_number) or 'Unknown'


def _get_filename_body(
    volume_data: VolumeData,
    issues: Sequence[IssueData],
    names: SeriesNames
) -> str:
    year = extract_year_from_date(issues[0].date) or volume_data.year
    year_label = f' ({year})' if year else ''

    if volume_data.special_version in ONE_ISSUE_LABELS:
        label = ONE_ISSUE_LABELS[volume_data.special_version]
        return f'{names.file_title} ({label}){year_label}'

    number = _get_number_label(issues[0].issue_number)
    if len(issues) > 1:
        number += '-' + _get_number_label(issues[-1].issue_number)

    if volume_data.special_version == SpecialVersion.VOLUME_AS_ISSUE:
        return f'{names.file_title} Vol. {number}{year_label}'
    return f'{names.file_title} #{number}{year_label}'


def _get_title(
    volume_data: VolumeData,
    issues: Sequence[IssueData]
) -> str:
    if volume_data.special_version in ONE_ISSUE_LABELS:
        return volume_data.title

    number = issues[0].issue_number
    if number == '1-2':
        # That's how '1/2' is stored
        number = '1/2'
    if len(issues) > 1:
        number += f'-{issues[-1].issue_number}'

    if volume_data.special_version == SpecialVersion.VOLUME_AS_ISSUE:
        return f'{volume_data.title} Vol. {number}'
    return f'{volume_data.title} #{number}'


# region Reader Folder
def get_reader_folder() -> Union[str, None]:
    """Get the reader folder, if the feature is enabled and it's safe to use.

    Returns:
        Union[str, None]: The path to the folder, or `None` if it's disabled or
            can't be used at the moment.
    """
    folder = Settings().sv.reader_folder
    if not folder:
        return None

    if not isdir(folder) or not access(folder, W_OK):
        LOGGER.error(
            'Reader folder does not exist or is not writable: %s', folder
        )
        return None

    # Volumes can be added or moved after the setting was set
    if reader_folder_collides_with_volume(folder):
        LOGGER.error(
            'Not exporting to reader folder because a volume folder is inside '
            'it or it is inside a volume folder: %s', folder
        )
        return None

    return folder


def reader_folder_collides_with_volume(folder: str) -> bool:
    """Check whether a folder is inside a volume folder, or the other way around.

    Args:
        folder (str): The (potential) reader folder.

    Returns:
        bool: Whether that is the case.
    """
    real_folder = realpath(folder)
    return any(
        folder_is_inside_folder(a, b) or folder_is_inside_folder(b, a)
        for volume_folder in first_of_subarrays(get_db().execute(
            "SELECT folder FROM volumes WHERE folder IS NOT NULL;"
        ))
        if volume_folder
        for a, b in (
            (abspath(folder), volume_folder),
            (real_folder, realpath(volume_folder))
        )
    )


# region Manifest
@dataclass
class ReaderFile:
    "An entry of the manifest: something that we put in the reader folder"
    filepath: str
    reader_folder: str
    volume_comicvine_id: int
    issue_comicvine_id: int
    source_path: str
    source_size: int
    source_mtime: int
    size: int
    mtime: int
    linked_inode: Union[str, None]
    sidecar_hash: Union[str, None]

    @property
    def sidecar(self) -> str:
        return _sidecar_path(self.filepath)

    def is_unchanged(self) -> bool:
        """Whether the published file still is what we put there"""
        try:
            current = stat(self.filepath, follow_symlinks=False)
        except OSError:
            return False
        return (
            (current.st_size, current.st_mtime_ns) == (self.size, self.mtime)
            # Hardlink changes along with the file in the library
            or self.linked_inode == _inode(current)
        )

    def is_sidecar_unchanged(self) -> bool:
        """Whether the metadata file still is what we put there"""
        return (
            self.sidecar_hash is not None
            and _hash_file(self.sidecar) == self.sidecar_hash
        )

    def save(self) -> None:
        # Commit immediately, because the filesystem can't be rolled back
        get_db().execute("""
            INSERT OR REPLACE INTO reader_files(
                filepath, reader_folder,
                volume_comicvine_id, issue_comicvine_id,
                source_path, source_size, source_mtime,
                size, mtime, linked_inode, sidecar_hash
            ) VALUES (
                :filepath, :reader_folder,
                :volume_comicvine_id, :issue_comicvine_id,
                :source_path, :source_size, :source_mtime,
                :size, :mtime, :linked_inode, :sidecar_hash
            );
            """,
            self.__dict__
        )
        _commit_now()
        return

    def move(self, filepath: str) -> None:
        """Note down that the published file has a new name.

        Args:
            filepath (str): The new path to the file.
        """
        get_db().execute(
            "UPDATE reader_files SET filepath = ? WHERE filepath = ?;",
            (filepath, self.filepath)
        )
        _commit_now()
        self.filepath = filepath
        return

    def forget(self) -> None:
        get_db().execute(
            "DELETE FROM reader_files WHERE filepath = ?;",
            (self.filepath,)
        )
        _commit_now()
        return


def _commit_now() -> None:
    try:
        commit()
    except DatabaseError:
        # Otherwise it's still committed later on, while
        # we'll act like it didn't happen
        get_db().connection.rollback()
        raise
    return


def _inode(s: stat_result) -> str:
    return f'{s.st_dev}:{s.st_ino}'


def _sidecar_path(filepath: str) -> str:
    return (
        extensionless_filepath(filepath, READER_EXTENSIONS) + SIDECAR_SUFFIX
    )


def _hash_file(filepath: str) -> Union[str, None]:
    try:
        with open(filepath, 'rb') as f:
            return sha256(f.read()).hexdigest()
    except OSError:
        return None


def _get_manifest(
    reader_folder: str,
    volume_comicvine_id: int
) -> List[ReaderFile]:
    return [
        ReaderFile(**row)
        for row in get_db().execute("""
            SELECT
                filepath, reader_folder,
                volume_comicvine_id, issue_comicvine_id,
                source_path, source_size, source_mtime,
                size, mtime, linked_inode, sidecar_hash
            FROM reader_files
            WHERE reader_folder = ?
                AND volume_comicvine_id = ?
            ORDER BY filepath;
            """,
            (reader_folder, volume_comicvine_id)
        ).fetchalldict()
    ]


# region Metadata
@dataclass
class ReaderMetadata:
    writers: List[str] = field(default_factory=list)
    store_date: Union[str, None] = None
    cover_date: Union[str, None] = None
    fetched_at: int = 0


def _get_cached_metadata(
    issue_cv_ids: Iterable[int]
) -> Dict[int, ReaderMetadata]:
    cursor = get_db()
    result: Dict[int, ReaderMetadata] = {}
    for ids in batched(list(issue_cv_ids), 500):
        for row in cursor.execute(f"""
            SELECT
                issue_comicvine_id, writers,
                store_date, cover_date, fetched_at
            FROM reader_metadata
            WHERE issue_comicvine_id IN ({','.join('?' * len(ids))});
            """, # nosec B608 # only placeholders are inserted
            tuple(ids)
        ):
            result[row[0]] = ReaderMetadata(loads(row[1]), row[2], row[3], row[4])
    return result


class FetchBudget:
    "Keeps track of how many issues can still be fetched"
    lock = Lock()
    fetch_times: List[float] = []
    blocked_until = 0.0

    @classmethod
    def get_remaining(cls) -> int:
        now = time()
        if now < cls.blocked_until:
            return 0
        cls.fetch_times = [t for t in cls.fetch_times if t > now - 3600]
        return max(0, METADATA_FETCH_LIMIT - len(cls.fetch_times))


def fetch_reader_metadata(issue_cv_ids: Sequence[int]) -> None:
    """Fetch the writers and release dates of issues, if we don't have them yet,
    and store them. Never raises an exception: what couldn't be fetched is left
    out and is tried again the next time. Can take a while because of the rate
    limit.

    Args:
        issue_cv_ids (Sequence[int]): The CV IDs of the issues.
    """
    cached = _get_cached_metadata(issue_cv_ids)
    current_time = round(time())
    missing = [
        cv_id
        for cv_id in issue_cv_ids
        if cv_id not in cached or (
            not cached[cv_id].writers
            and cached[cv_id].fetched_at < current_time - METADATA_RETRY_TIME
        )
    ]

    if not missing or StatusHandlers().problem_reported(
        StatusType.CV_RATE_LIMIT, 'fetch_issue'
    ):
        return

    with FetchBudget.lock:
        missing = missing[:FetchBudget.get_remaining()]
        if not missing:
            return
        FetchBudget.fetch_times += [time()] * len(missing)

    try:
        comicvine = ComicVine()
        batches = [list(b) for b in batched(missing, METADATA_FETCH_BATCH)]
        while batches:
            batch = batches.pop(0)
            fetched: Dict[int, Any]
            try:
                fetched = dict(run(
                    comicvine.fetch_extended_metadata_issues(batch)
                ))
                complete = len(fetched) == len(batch)

            except MetadataSourceDataEntryNotFound:
                if len(batch) > 1:
                    # Find out which one it is
                    batches = [[cv_id] for cv_id in batch] + batches
                    continue
                fetched, complete = {batch[0]: None}, True

            get_db().executemany("""
                INSERT OR REPLACE INTO reader_metadata(
                    issue_comicvine_id, writers,
                    store_date, cover_date, fetched_at
                ) VALUES (?, ?, ?, ?, ?);
                """,
                [
                    (
                        cv_id,
                        # Same person can have multiple roles
                        dumps(list(dict.fromkeys(
                            (data or {}).get('writer') or []
                        ))),
                        (data or {}).get('store_date'),
                        (data or {}).get('cover_date'),
                        current_time
                    )
                    for cv_id, data in fetched.items()
                ]
            )
            commit()

            if not complete:
                # Rate limit reached
                break
            if batches:
                sleep(Constants.CV_BRAKE_TIME * len(batch))

    except Exception as e:
        FetchBudget.blocked_until = time() + METADATA_COOLDOWN
        if isinstance(e, CredentialInvalid):
            LOGGER.warning(
                'No valid ComicVine API key, so reader metadata has no authors'
            )
        else:
            LOGGER.warning('Failed to fetch metadata for reader export: %r', e)

    return


# region Webhook
webhook_lock = Lock()
pending_webhook: Dict[Union[int, None], List[int]] = {}
webhook_target: Tuple[str, str] = ('', '')
webhook_timer: Union[Timer, None] = None


def send_webhook(url: str, token: str, payload: Dict[str, Any]) -> bool:
    """Notify the reader application. Failures are only logged.

    Args:
        url (str): The URL to post to.
        token (str): The bearer token, or an empty string for none.
        payload (Dict[str, Any]): The JSON to send.

    Returns:
        bool: Whether it was successful.
    """
    headers = {'User-Agent': Constants.DEFAULT_USERAGENT}
    if token:
        headers['Authorization'] = f'Bearer {token}'

    try:
        # No redirects, as the token is only meant for this URL
        response = post(
            url, json=payload, headers=headers,
            timeout=WEBHOOK_TIMEOUT, allow_redirects=False
        )
        if response.status_code >= 300:
            LOGGER.warning(
                'Reader webhook responded with status code %d',
                response.status_code
            )
            return False

    except (RequestException, ValueError) as e:
        # Message of the exception could contain credentials in the URL
        LOGGER.warning('Reader webhook failed: %s', type(e).__name__)
        return False

    return True


def _flush_webhook() -> None:
    global webhook_timer
    with webhook_lock:
        changes = dict(pending_webhook)
        pending_webhook.clear()
        webhook_timer = None
        url, token = webhook_target

    if not changes:
        return

    send_webhook(url, token, {
        'event': 'reader_export',
        'published': sum(c[0] for c in changes.values()),
        'removed': sum(c[1] for c in changes.values()),
        'volume_id': next(iter(changes)) if len(changes) == 1 else None
    })
    return


def _queue_webhook(
    volume_id: Union[int, None], published: int, removed: int
) -> None:
    """Send the webhook shortly, together with the changes that follow
    immediately after. E.g. when deleting multiple files."""
    global webhook_timer, webhook_target
    settings = Settings().sv
    if not settings.reader_webhook_url or not (published or removed):
        return

    with webhook_lock:
        webhook_target = (
            settings.reader_webhook_url, settings.reader_webhook_token
        )
        changes = pending_webhook.setdefault(volume_id, [0, 0])
        changes[0] += published
        changes[1] += removed

        if webhook_timer is not None:
            webhook_timer.cancel()
        webhook_timer = Timer(WEBHOOK_DEBOUNCE, _flush_webhook)
        webhook_timer.name = 'ReaderWebhookThread'
        webhook_timer.daemon = True
        webhook_timer.start()
    return


# region Removing
def _remove_published(entry: ReaderFile) -> bool:
    """Remove a published file and its metadata file from the reader folder, and
    the folder if that makes it empty. Files that were changed by something else
    are kept, but we're not responsible for them anymore.

    Args:
        entry (ReaderFile): What to remove.

    Returns:
        bool: Whether the file was removed.
    """
    removed = False
    if not _is_inside_reader(entry.reader_folder, entry.filepath):
        LOGGER.error('Published file is outside reader folder: %s', entry.filepath)

    elif not lexists(entry.filepath):
        # Already gone, so only clean up our metadata file
        if entry.is_sidecar_unchanged():
            remove_quietly(entry.sidecar)

    elif entry.is_unchanged():
        remove_quietly(entry.filepath)
        removed = not lexists(entry.filepath)
        if not removed:
            LOGGER.error('Failed to remove published file: %s', entry.filepath)
            return False

        if entry.is_sidecar_unchanged():
            remove_quietly(entry.sidecar)
        elif lexists(entry.sidecar):
            LOGGER.warning(
                'Keeping metadata file that was changed by something else: %s',
                entry.sidecar
            )

    else:
        LOGGER.warning(
            'Keeping published file that was changed by something else: %s',
            entry.filepath
        )

    entry.forget()
    _remove_if_empty(dirname(entry.filepath), entry.reader_folder)
    return removed


def _remove_if_empty(folder: str, reader_folder: str) -> None:
    if abspath(folder) == abspath(reader_folder):
        return
    try:
        # Fails if folder isn't empty
        rmdir(folder)
    except OSError:
        pass
    return


def _is_inside_reader(reader_folder: str, filepath: str) -> bool:
    """Check that a path really is one folder deep in the reader folder, also
    after resolving symlinks."""
    folder = dirname(abspath(filepath))
    return (
        abspath(filepath) == filepath
        and dirname(folder) == abspath(reader_folder)
        and dirname(realpath(folder)) == realpath(reader_folder)
    )


# region Publishing
@dataclass
class PlannedFile:
    issues: List[IssueData]
    source: str
    extension: str
    target: str = ''


def _get_reader_extension(filepath: str) -> Union[str, None]:
    """Determine the extension that the file should have in the reader folder,
    based on the content, or `None` if it can't be published."""
    extension = READER_EXTENSIONS.get(recognize_extension(filepath).lower())
    if extension in ('.cbz', '.cbr'):
        content = get_archive_mimetype(filepath)
        if content == 'zip':
            return '.cbz'
        if content == 'rar':
            return '.cbr'
        if content is not None:
            return None
    return extension


def _plan_files(
    volume_data: VolumeData,
    issues: List[IssueData],
    names: SeriesNames,
    reader_folder: str
) -> Tuple[List[PlannedFile], Set[int]]:
    """Determine what should be in the reader folder for a volume.

    Args:
        volume_data (VolumeData): The data of the volume.
        issues (List[IssueData]): The issues, including their files.
        names (SeriesNames): The names to use for the volume.
        reader_folder (str): The reader folder.

    Returns:
        Tuple[List[PlannedFile], Set[int]]: The files that should be there, and
            the CV IDs of the issues that have a file in the library but where
            the file can't be accessed.
    """
    format_preference = Settings().sv.format_preference
    issues = sorted(issues, key=lambda i: (i.calculated_issue_number, i.id))

    def rank(file) -> Tuple[int, int, str]:
        extension = recognize_extension(file['filepath']).lower().lstrip('.')
        return (
            (
                format_preference.index(extension)
                if extension in format_preference else
                len(format_preference)
            ),
            -(file['size'] or 0),
            file['filepath']
        )

    covered_issues: Dict[str, List[IssueData]] = {}
    for issue in issues:
        for file in issue.files:
            covered_issues.setdefault(file['filepath'], []).append(issue)

    inaccessible: Set[int] = set()
    planned: Dict[str, PlannedFile] = {}
    for issue in issues:
        for file in sorted(
            issue.files,
            # Prefer a file with only this issue
            key=lambda f: (len(covered_issues[f['filepath']]), rank(f))
        ):
            filepath: str = file['filepath']
            if (
                recognize_extension(filepath).lower() not in READER_EXTENSIONS
                or cover_regex.search(extensionless_filepath(basename(filepath)))
            ):
                continue

            if not isfile(filepath):
                inaccessible.add(issue.comicvine_id)
                continue

            if filepath in planned:
                break

            # A file with multiple issues is published once
            file_issues = covered_issues[filepath]
            if not any(i.monitored for i in file_issues):
                continue

            try:
                extension = _get_reader_extension(filepath)
                if extension is None or archive_contains_issues(filepath):
                    continue
            except (BadZipFile, OSError) as e:
                LOGGER.warning('Not publishing unreadable file %s: %s', filepath, e)
                inaccessible.add(issue.comicvine_id)
                continue

            planned[filepath] = PlannedFile(file_issues, filepath, extension)
            break

    used_targets: Set[str] = set()
    result = list(planned.values())
    for plan in result:
        body = _get_filename_body(volume_data, plan.issues, names)
        if body.casefold() in used_targets:
            body += f' [cv-{plan.issues[0].comicvine_id}]'
        used_targets.add(body.casefold())
        plan.target = join(
            abspath(reader_folder), names.folder, body + plan.extension
        )

    return result, inaccessible


def _move_published(entry: ReaderFile, target: str) -> bool:
    """Give a published file and its metadata file a new name.

    Args:
        entry (ReaderFile): The published file. Is updated.
        target (str): The new path.

    Returns:
        bool: Whether it was moved.
    """
    old_path, old_sidecar = entry.filepath, entry.sidecar
    new_sidecar = _sidecar_path(target)
    if (
        not entry.is_unchanged()
        or lexists(target)
        or (new_sidecar != old_sidecar and lexists(new_sidecar))
    ):
        return False

    create_folder(dirname(target))
    if not _is_inside_reader(entry.reader_folder, target):
        return False

    rename(old_path, target)
    try:
        if entry.sidecar_hash is not None and isfile(old_sidecar):
            # Also when it's changed, as it belongs to the file
            rename(old_sidecar, new_sidecar)
        entry.move(target)
    except BaseException:
        # Otherwise we wouldn't recognise our own file anymore
        rename(target, old_path)
        if lexists(new_sidecar) and not lexists(old_sidecar):
            rename(new_sidecar, old_sidecar)
        raise

    _remove_if_empty(dirname(old_path), entry.reader_folder)
    return True


def _plan_sidecar(
    target: str, content: bytes, entry: Union[ReaderFile, None]
) -> Tuple[Union[str, None], bool]:
    """Determine whether the metadata file next to a published file should be
    written.

    Args:
        target (str): The path to the published file.
        content (bytes): The content of the metadata file.
        entry (Union[ReaderFile, None]): The manifest entry, if there is one.

    Returns:
        Tuple[Union[str, None], bool]: The hash of what we last wrote once it's
            done, and whether it should be written now.
    """
    sidecar = _sidecar_path(target)
    last_hash = entry.sidecar_hash if entry else None
    new_hash = sha256(content).hexdigest()

    if lexists(sidecar):
        if entry is None or not entry.is_sidecar_unchanged():
            LOGGER.info(
                'Not overwriting metadata file that is not ours or was '
                'changed: %s', sidecar
            )
            return last_hash, False

        if new_hash == last_hash:
            return last_hash, False

    return new_hash, True


def _is_source_unchanged(entry: ReaderFile, source_stat: stat_result) -> bool:
    """Whether what we published still is the current version of the file in
    the library"""
    return (
        entry.linked_inode == _inode(source_stat)
        or (source_stat.st_size, source_stat.st_mtime_ns)
        == (entry.source_size, entry.source_mtime)
    )


def _get_target(
    plan: PlannedFile,
    entry: Union[ReaderFile, None],
    source_stat: stat_result,
    embed: bool
) -> str:
    """Determine the path of the published file. That's a CBZ file for a CBR
    file if we put metadata in it, because that's not possible in a CBR file.
    What's already published isn't converted afterwards, because the reader
    application would see it as a different book.

    Args:
        plan (PlannedFile): What to publish.
        entry (Union[ReaderFile, None]): The manifest entry, if it's already
            published.
        source_stat (stat_result): The status of the file in the library.
        embed (bool): Whether metadata is put in the file.

    Returns:
        str: The path.
    """
    if plan.extension != '.cbr':
        return plan.target

    if (
        entry is not None
        and lexists(entry.filepath)
        and _is_source_unchanged(entry, source_stat)
    ):
        is_converted = entry.filepath.endswith('.cbz')
    else:
        is_converted = embed

    if is_converted:
        return plan.target[:-len(plan.extension)] + '.cbz'
    return plan.target


def _copy_with_metadata(plan: PlannedFile, xml: str, folder: str) -> str:
    """Copy a CBZ or CBR file to a hidden CBZ file with metadata in it.

    Args:
        plan (PlannedFile): What to publish.
        xml (str): The ComicInfo xml.
        folder (str): The folder to put the hidden file in.

    Returns:
        str: The path to the hidden file.
    """
    if plan.extension == '.cbr':
        return convert_rar_to_temp_zip(xml, plan.source, folder)

    temp_file = copy_to_temp(plan.source, folder)
    try:
        add_comicinfo_to_zip(xml, temp_file)
    except BaseException:
        remove_quietly(temp_file)
        raise
    return temp_file


def _get_needed_space(plan: PlannedFile, source_size: int, embed: bool) -> int:
    if not embed:
        return source_size
    if plan.extension == '.cbr':
        return sum(list_archive_files(plan.source).values())
    # There are two copies for a moment
    return source_size * 2


def _publish_file(
    plan: PlannedFile,
    entry: Union[ReaderFile, None],
    sidecar_content: Union[bytes, None],
    reader_folder: str,
    volume_comicvine_id: int,
    embed_metadata: bool = True
) -> bool:
    """Make sure that a file is in the reader folder and is up to date.

    Args:
        plan (PlannedFile): What to publish.
        entry (Union[ReaderFile, None]): The manifest entry, if it's already
            published.
        sidecar_content (Union[bytes, None]): The content of the metadata file,
            or `None` if there shouldn't be one.
        reader_folder (str): The reader folder.
        volume_comicvine_id (int): The CV ID of the volume.
        embed_metadata (bool, optional): Also put the metadata inside the file,
            if that's possible.
            Defaults to True.

    Returns:
        bool: Whether something changed.
    """
    changed = False
    source_stat = stat(plan.source)
    link_mode = Settings().sv.reader_link_mode
    embed = (
        embed_metadata
        and sidecar_content is not None
        and plan.extension in ('.cbz', '.cbr')
        # It's the same file as the one in the library
        and link_mode != ReaderLinkMode.HARDLINK
    )
    target = _get_target(plan, entry, source_stat, embed)

    if entry is not None and entry.filepath != target:
        if _move_published(entry, target):
            changed = True
        elif lexists(target):
            LOGGER.warning(
                'Not renaming published file, because the new name is in use: %s',
                target
            )
            return False
        else:
            # Was changed or deleted by something else. Leave it and publish
            # again under the new name.
            _remove_published(entry)
            entry = None

    if entry is None and lexists(target):
        LOGGER.warning(
            'Not publishing file, because there already is a file that was not '
            'put there by Inkwell: %s', target
        )
        return False

    exists_now = lexists(target)
    if entry is not None and exists_now and not entry.is_unchanged():
        LOGGER.warning(
            'Not updating published file that was changed by something else: %s',
            target
        )
        return changed

    create_folder(dirname(target))
    if not _is_inside_reader(reader_folder, target):
        LOGGER.error('Not publishing file outside of reader folder: %s', target)
        return False

    needs_file = (
        not exists_now
        or entry is None
        or not _is_source_unchanged(entry, source_stat)
    )

    temp_file, linked_inode = None, None
    try:
        if needs_file:
            if link_mode == ReaderLinkMode.HARDLINK:
                try:
                    temp_file = link_to_temp(plan.source, dirname(target))
                    linked_inode = _inode(source_stat)
                except OSError:
                    LOGGER.debug('Hardlinking not possible, so copying')

            if temp_file is None:
                try:
                    if not has_free_space(
                        reader_folder,
                        _get_needed_space(plan, source_stat.st_size, embed)
                    ):
                        LOGGER.error(
                            'Not enough free space to publish file: %s', target
                        )
                        return changed

                    if embed and sidecar_content is not None:
                        temp_file = _copy_with_metadata(
                            plan, build_reader_comicinfo(sidecar_content),
                            dirname(target)
                        )
                    else:
                        temp_file = copy_to_temp(plan.source, dirname(target))

                except UNREADABLE_ERRORS as e:
                    if not embed:
                        raise
                    LOGGER.warning(
                        'Publishing file without metadata in it, because it '
                        "can't be added to %s: %s", plan.source, e
                    )
                    return _publish_file(
                        plan, entry, sidecar_content,
                        reader_folder, volume_comicvine_id,
                        embed_metadata=False
                    ) or changed

                try:
                    chmod(temp_file, 0o644)
                except OSError:
                    pass

        sidecar_hash = entry.sidecar_hash if entry else None
        write_sidecar = False
        if sidecar_content is not None:
            sidecar_hash, write_sidecar = _plan_sidecar(
                target, sidecar_content, entry
            )

        if entry is not None and temp_file is None:
            new_entry = replace(
                entry, source_path=plan.source, sidecar_hash=sidecar_hash
            )
            if entry.linked_inode is not None:
                new_entry.source_size = source_stat.st_size
                new_entry.source_mtime = source_stat.st_mtime_ns

        else:
            target_stat = stat(temp_file or target)
            new_entry = ReaderFile(
                filepath=target,
                reader_folder=reader_folder,
                volume_comicvine_id=volume_comicvine_id,
                issue_comicvine_id=plan.issues[0].comicvine_id,
                source_path=plan.source,
                source_size=source_stat.st_size,
                source_mtime=source_stat.st_mtime_ns,
                size=target_stat.st_size,
                mtime=target_stat.st_mtime_ns,
                linked_inode=linked_inode,
                sidecar_hash=sidecar_hash
            )

        # First remember what we're about to put there. If we'd do that
        # afterwards and it fails, we wouldn't recognise our own files anymore.
        new_entry.save()
        sidecar_written = False
        try:
            # Metadata file before the file itself, so that the reader
            # application never sees the file without it
            if write_sidecar and sidecar_content is not None:
                sidecar = _sidecar_path(target)
                write_file(
                    sidecar, sidecar_content,
                    mode=0o644, overwrite=lexists(sidecar)
                )
                sidecar_written = changed = True

            if temp_file is not None:
                if exists_now:
                    commit_replace(temp_file, target)
                else:
                    commit_new(temp_file, target)
                changed = True

        except BaseException as e:
            if entry is None:
                if sidecar_written:
                    remove_quietly(_sidecar_path(target))
                new_entry.forget()
            else:
                if not sidecar_written:
                    new_entry.sidecar_hash = entry.sidecar_hash
                replace(entry, sidecar_hash=new_entry.sidecar_hash).save()

            if isinstance(e, FileExistsError):
                LOGGER.warning(
                    'Not publishing file, because the name just got in use: %s',
                    target
                )
                return False
            raise

    finally:
        if temp_file is not None:
            remove_quietly(temp_file)

    return changed


def _build_sidecar(
    volume_data: VolumeData,
    plan: PlannedFile,
    names: SeriesNames,
    issue_count: int,
    metadata: Dict[int, ReaderMetadata]
) -> bytes:
    first_issue = plan.issues[0]
    dates = metadata.get(first_issue.comicvine_id, ReaderMetadata())
    return build_reader_sidecar(
        volume_data,
        plan.issues,
        _get_title(volume_data, plan.issues),
        names.series,
        issue_count,
        list(dict.fromkeys(
            writer
            for issue in plan.issues
            for writer in metadata.get(
                issue.comicvine_id, ReaderMetadata()
            ).writers
        )),
        # Which of the two the stored date is depends on what the setting was
        # when it was fetched. So only use that if we have nothing better.
        dates.store_date or dates.cover_date or first_issue.date
    ).encode('utf-8')


# region Exporting
def _is_library_available(root_folder_id: int) -> bool:
    """Check whether at least one known file in the root folder can be found. If
    not, then the root folder is probably not mounted, in which case a file
    missing in the library doesn't mean that it was deleted."""
    root_folder = RootFolders()[root_folder_id]
    return any(
        isfile(filepath)
        for filepath in first_of_subarrays(get_db().execute("""
            SELECT filepath
            FROM files
            WHERE substr(filepath, 1, ?) = ?
            LIMIT 100;
            """,
            (len(root_folder), root_folder)
        ))
    )


def export_volume(
    volume_id: int,
    reconcile: bool = False,
    fetch_metadata: bool = True,
    _names: Union[Dict[int, SeriesNames], None] = None
) -> Tuple[int, int]:
    """Bring the reader folder up to date for a volume.

    Args:
        volume_id (int): The ID of the volume.

        reconcile (bool, optional): Also remove the published files of which the
            issue isn't monitored or downloaded anymore. Otherwise only files
            of issues that don't exist anymore are removed.
            Defaults to False.

        fetch_metadata (bool, optional): Fetch the writers and release dates of
            the issues if we don't have them yet.
            Defaults to True.

        _names (Union[Dict[int, SeriesNames], None], optional): The names of all
            volumes if they're already generated.
            Defaults to None.

    Raises:
        VolumeNotFound: The volume doesn't exist.

    Returns:
        Tuple[int, int]: The amount of files that were published or updated,
            and the amount that were removed.
    """
    reader_folder = get_reader_folder()
    if reader_folder is None:
        return 0, 0

    published, removed = 0, 0
    volume = Volume(volume_id, check_existence=True)
    with_sidecar = Settings().sv.export_reader_sidecar
    if with_sidecar and fetch_metadata:
        # Outside the lock because this can take a while
        fetch_reader_metadata([
            i.comicvine_id
            for i in volume.get_issues()
            if i.monitored and i.files
        ])

    with export_lock:
        volume_data = volume.get_data()
        issues = volume.get_issues()
        names = (_names or get_series_names())[volume_id]
        plans, inaccessible = _plan_files(
            volume_data, issues, names, reader_folder
        )
        planned_ids = {p.issues[0].comicvine_id for p in plans}
        issue_ids = {i.comicvine_id for i in issues}

        manifest: Dict[int, ReaderFile] = {}
        for entry in _get_manifest(reader_folder, volume_data.comicvine_id):
            cv_id = entry.issue_comicvine_id
            if cv_id in planned_ids:
                manifest[cv_id] = entry

            elif issue_ids and cv_id not in issue_ids or (
                reconcile
                # Library could be temporarily unavailable
                and cv_id not in inaccessible
                and _is_library_available(volume_data.root_folder)
            ):
                removed += _remove_published(entry)

        metadata: Dict[int, ReaderMetadata] = {}
        if with_sidecar:
            metadata = _get_cached_metadata(
                i.comicvine_id for p in plans for i in p.issues
            )

        for plan in plans:
            try:
                published += _publish_file(
                    plan,
                    manifest.get(plan.issues[0].comicvine_id),
                    (
                        _build_sidecar(
                            volume_data, plan, names, len(issues), metadata
                        )
                        if with_sidecar else None
                    ),
                    reader_folder,
                    volume_data.comicvine_id
                )
            except OSError as e:
                LOGGER.error('Failed to publish %s: %s', plan.target, e)

    if published or removed:
        LOGGER.info(
            'Reader export of volume %d: %d published, %d removed',
            volume_id, published, removed
        )
    return published, removed


def _remove_unknown_volumes(reader_folder: str) -> int:
    "Remove what's left of volumes that were deleted while we couldn't access it"
    volume_cv_ids: List[int] = first_of_subarrays(get_db().execute("""
        SELECT DISTINCT volume_comicvine_id
        FROM reader_files
        WHERE reader_folder = ?
            AND volume_comicvine_id NOT IN (SELECT comicvine_id FROM volumes);
        """,
        (reader_folder,)
    ))
    with export_lock:
        return sum(
            _remove_published(entry)
            for cv_id in volume_cv_ids
            for entry in _get_manifest(reader_folder, cv_id)
        )


def export_volumes(
    volume_ids: Union[Sequence[int], None] = None,
    reconcile: bool = False
) -> Tuple[int, int]:
    """Bring the reader folder up to date for multiple volumes.

    Args:
        volume_ids (Union[Sequence[int], None], optional): The IDs of the
            volumes, or `None` for all of them.
            Defaults to None.
        reconcile (bool, optional): See `export_volume()`.
            Defaults to False.

    Returns:
        Tuple[int, int]: The amount of files that were published or updated,
            and the amount that were removed.
    """
    reader_folder = get_reader_folder()
    if reader_folder is None:
        return 0, 0

    names = get_series_names()
    published, removed = 0, 0
    if reconcile and volume_ids is None:
        removed += _remove_unknown_volumes(reader_folder)

    for volume_id in (names if volume_ids is None else volume_ids):
        if volume_id not in names:
            continue
        try:
            p, r = export_volume(volume_id, reconcile, _names=names)
            published += p
            removed += r
        except Exception:
            LOGGER.exception('Reader export of volume %d failed: ', volume_id)

    _queue_webhook(
        volume_ids[0] if volume_ids and len(volume_ids) == 1 else None,
        published, removed
    )
    return published, removed


def export_volume_quietly(volume_id: int) -> None:
    """Bring the reader folder up to date for a volume after something else was
    done. A failure is logged but doesn't affect what was done.

    Args:
        volume_id (int): The ID of the volume.
    """
    if not Settings().sv.reader_folder:
        return
    export_volumes((volume_id,))
    return


# region Triggers
def handle_deleted_file(volume_id: int, issue_ids: Sequence[int]) -> None:
    """Update the reader folder after a file was deleted from the library.

    Args:
        volume_id (int): The ID of the volume that the file was for.
        issue_ids (Sequence[int]): The IDs of the issues that the file was for.
    """
    reader_folder = get_reader_folder()
    if reader_folder is None:
        return

    published, removed = 0, 0
    with export_lock:
        volume = Volume(volume_id)
        issues = [i for i in volume.get_issues() if i.id in issue_ids]
        without_file = {i.comicvine_id for i in issues if not i.files}
        for entry in _get_manifest(reader_folder, volume.vd.comicvine_id):
            if entry.issue_comicvine_id in without_file:
                removed += _remove_published(entry)

        if any(i.files for i in issues):
            # Use other file of the issue
            published, _ = export_volume(volume_id, fetch_metadata=False)

    _queue_webhook(volume_id, published, removed)
    return


def handle_deleted_volume(volume_id: int, volume_comicvine_id: int) -> None:
    """Remove everything of a volume from the reader folder.

    Args:
        volume_id (int): The ID that the volume had.
        volume_comicvine_id (int): The CV ID of the volume.
    """
    reader_folder = get_reader_folder()
    if reader_folder is None:
        return

    with export_lock:
        removed = sum(
            _remove_published(entry)
            for entry in _get_manifest(reader_folder, volume_comicvine_id)
        )

    _queue_webhook(volume_id, 0, removed)
    return
