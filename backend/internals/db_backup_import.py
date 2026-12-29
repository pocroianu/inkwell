# -*- coding: utf-8 -*-

from __future__ import annotations

from datetime import datetime
from glob import escape, glob
from os import remove, replace
from os.path import basename, dirname, exists, getsize, isfile, join
from re import compile
from secrets import token_hex
from sqlite3 import DatabaseError, connect
from threading import Lock
from typing import Any, List

from backend.base.custom_exceptions import (DatabaseFileNotFound,
                                            InvalidDatabaseFile,
                                            InvalidKeyValue, RequestTooLarge)
from backend.base.definitions import (Constants, DatabaseBackupEntry,
                                      InvalidDatabaseReason, StartType)
from backend.base.files import (copy, delete_file_folder, list_files,
                                rename_file)
from backend.base.logging import LOGGER
from backend.internals.db import DBConnection, get_db
from backend.internals.db_migration import DatabaseMigrationHandler
from backend.internals.settings import Settings

SQLITE_HEADER = b"SQLite format 3\x00"

UPLOAD_PREFIX = "Inkwell_upload_"
UPLOAD_EXTENSION = ".part"
UPLOAD_ID_REGEX = compile(r'[0-9a-f]{32}')
upload_lock = Lock()

# region Backup
DB_FILE_REGEX = compile(
    r'(?:Inkwell|Kapowarr)_(?P<year>\d{4})_(?P<month>\d{2})_(?P<day>\d{2})_(?P<hour>\d{2})_(?P<minute>\d{2})\.db'
)


def get_backups() -> List[DatabaseBackupEntry]:
    """Get a list of currently existing backups, as found in the backup folder.

    Returns:
        List[DatabaseBackupEntry]: The backups found.
    """
    db_files = list_files(Settings().sv.db_backup_folder, ('.db',))
    result: List[DatabaseBackupEntry] = []

    for file in db_files:
        file_match = DB_FILE_REGEX.match(basename(file))
        if file_match is None:
            continue

        time_els = file_match.groupdict()
        timestamp = datetime(
            year=int(time_els['year']),
            month=int(time_els['month']),
            day=int(time_els['day']),
            hour=int(time_els['hour']),
            minute=int(time_els['minute'])
        ).timestamp()

        result.append({
            "index": len(result),
            "creation_date": int(timestamp),
            "filepath": file,
            "filename": basename(file)
        })

    result.sort(key=lambda f: f["creation_date"], reverse=True)

    return result


def get_backup(index: int) -> DatabaseBackupEntry:
    """Get info on a specific database backup.

    Args:
        index (int): The index of the backup (supplied by `get_backups()`).

    Raises:
        DatabaseFileNotFound: No backup entry with the given index.

    Returns:
        DatabaseBackupEntry: The info on the backup entry.
    """
    for b in get_backups():
        if b['index'] == index:
            return b
    raise DatabaseFileNotFound(index)


def create_database_copy(folder: str) -> str:
    """Export the current database into a file.

    Args:
        folder (str): The folder to put the copy into.

    Returns:
        str: The complete filepath of the created file.
    """
    current_date = datetime.now().strftime(r"%Y_%m_%d_%H_%M")
    filename = join(folder, f'Inkwell_{current_date}.db')
    DBConnection().create_backup(filename)
    return filename


def backup_database() -> None:
    """
    Create a backup of the database, delete old backups that
    surpass the backup limit and set timer for next run.
    """
    settings = Settings()
    sv = settings.get_settings()
    current_backups = get_backups()

    while current_backups and len(current_backups) >= sv.db_backup_amount:
        removed_backup = current_backups.pop()["filepath"]
        remove(removed_backup)
        LOGGER.info(f"Removed database backup: {removed_backup}")

    if not sv.db_backup_amount:
        return

    filepath = create_database_copy(sv.db_backup_folder)
    LOGGER.info(f"Created database backup: {filepath}")

    return


# region Import
def get_upload_filepath() -> str:
    """Get the path that a database that is going to be imported should be at.

    Returns:
        str: The filepath, in the same folder as the current database.
    """
    return join(dirname(DBConnection.default_file), "Inkwell_upload.db")


def _get_partial_upload(upload_id: Any) -> str:
    """Get the path to the file of an upload in chunks.

    Args:
        upload_id (Any): The ID of the upload, as given by the client.

    Raises:
        InvalidKeyValue: There is no such upload.

    Returns:
        str: The filepath.
    """
    if isinstance(upload_id, str) and UPLOAD_ID_REGEX.fullmatch(upload_id):
        filepath = join(
            dirname(DBConnection.default_file),
            f'{UPLOAD_PREFIX}{upload_id}{UPLOAD_EXTENSION}'
        )
        if isfile(filepath):
            return filepath
    raise InvalidKeyValue('upload_id', upload_id)


def remove_db_uploads() -> None:
    "Remove uploads that were never finished"
    for file in glob(join(
        escape(dirname(DBConnection.default_file)),
        f'{UPLOAD_PREFIX}*{UPLOAD_EXTENSION}'
    )):
        delete_file_folder(file)
    return


def start_db_upload() -> str:
    """Start uploading a database in chunks. It's directly stored next to the
    current database, because a temporary folder can be too small. There's only
    one upload at a time, so a previous one is cancelled.

    Returns:
        str: The ID of the upload.
    """
    upload_id = token_hex(16)
    with upload_lock:
        remove_db_uploads()
        with open(join(
            dirname(DBConnection.default_file),
            f'{UPLOAD_PREFIX}{upload_id}{UPLOAD_EXTENSION}'
        ), 'xb'):
            pass
    return upload_id


def add_to_db_upload(upload_id: str, offset: int, chunk: bytes) -> int:
    """Add the next chunk to an upload.

    Args:
        upload_id (str): The ID of the upload.
        offset (int): The position of the chunk in the file.
        chunk (bytes): The chunk.

    Raises:
        InvalidKeyValue: There is no such upload, or it's not the next chunk.
        RequestTooLarge: The file becomes too large.

    Returns:
        int: The size of what is uploaded so far.
    """
    with upload_lock:
        filepath = _get_partial_upload(upload_id)
        if getsize(filepath) != offset:
            raise InvalidKeyValue('offset', offset)

        if offset + len(chunk) > Constants.MAX_DB_UPLOAD_SIZE:
            remove(filepath)
            raise RequestTooLarge()

        with open(filepath, 'ab') as f:
            f.write(chunk)
        return offset + len(chunk)


def finish_db_upload(upload_id: Any) -> str:
    """Finish an upload.

    Args:
        upload_id (Any): The ID of the upload.

    Raises:
        InvalidKeyValue: There is no such upload.

    Returns:
        str: The path to the database file.
    """
    with upload_lock:
        target = get_upload_filepath()
        replace(_get_partial_upload(upload_id), target)
        return target


def validate_db_file(db_file: str) -> None:
    """Check that a file is an intact SQLite database of Inkwell or Kapowarr,
    before it's used.

    Args:
        db_file (str): The path to the database file.

    Raises:
        InvalidDatabaseFile: The database file is invalid or unsupported.
    """
    invalid = InvalidDatabaseReason.NOT_KAPOWARR_DB

    with open(db_file, 'rb') as f:
        if f.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
            raise InvalidDatabaseFile(db_file, invalid)

    connection = connect(db_file)
    try:
        # Don't run functions with side effects from the schema of the file
        connection.execute("PRAGMA trusted_schema = OFF;")
        connection.execute("PRAGMA cell_size_check = ON;")

        if connection.execute("PRAGMA quick_check(1);").fetchone()[0] != 'ok':
            raise InvalidDatabaseFile(db_file, invalid)

        # We don't use these, and they'd change what our own queries do
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view');"
        ).fetchone():
            raise InvalidDatabaseFile(db_file, invalid)

        version = connection.execute(
            "SELECT value FROM config WHERE key = 'database_version' LIMIT 1;"
        ).fetchone()
        for table in ('volumes', 'issues', 'files', 'root_folders'):
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;",
                (table,)
            ).fetchone():
                raise InvalidDatabaseFile(db_file, invalid)

    except DatabaseError:
        raise InvalidDatabaseFile(db_file, invalid)

    finally:
        connection.close()

    if version is None or not isinstance(version[0], int):
        raise InvalidDatabaseFile(db_file, invalid)

    if version[0] > DatabaseMigrationHandler.latest_db_version():
        raise InvalidDatabaseFile(
            db_file,
            InvalidDatabaseReason.VERSION_NOT_SUPPORTED
        )

    return


def revert_db_import(
    swap: bool,
    other_db_file: str = ''
) -> None:
    """Revert the database import process.

    Args:
        swap (bool): Keep the other database file instead of the current
            database file.

        other_db_file (str, optional): The other database file. Keep empty to
            use `Constants.DB_ORIGINAL_FILENAME`.
            Defaults to ''.

    Raises:
        InvalidDatabaseFile: The other database file does not exist.
    """
    original_db_file = DBConnection.default_file
    if not other_db_file:
        other_db_file = join(
            dirname(DBConnection.default_file),
            Constants.DB_ORIGINAL_NAME
        )

    if not exists(other_db_file):
        raise InvalidDatabaseFile(
            other_db_file,
            InvalidDatabaseReason.DOES_NOT_EXIST
        )

    if swap:
        remove(original_db_file)
        rename_file(
            other_db_file,
            original_db_file
        )

    else:
        remove(other_db_file)

    return


def import_db(
    new_db_file: str,
    copy_hosting_settings: bool
) -> None:
    """Replace the current database with a new one.

    Args:
        new_db_file (str): The path to the new database file.
        copy_hosting_settings (bool): Keep the hosting settings from the current
            database.

    Raises:
        InvalidDatabaseFile: The new database file is invalid or unsupported.
    """
    from backend.internals.server import Server

    LOGGER.info(f"Importing new database; {copy_hosting_settings=}")

    try:
        validate_db_file(new_db_file)
    except InvalidDatabaseFile:
        for suffix in ('', '-wal', '-shm', '-journal'):
            delete_file_folder(new_db_file + suffix)
        raise

    cursor_current = get_db()
    cursor_new = DBConnection(db_file=new_db_file).cursor()

    if copy_hosting_settings:
        cursor_current.execute("""
            SELECT key, value
            FROM config
            WHERE key = 'host'
                OR key = 'port'
                OR key = 'url_base';
            """
        )
        for key, value in cursor_current:
            cursor_new.execute(
                "UPDATE config SET value = ? WHERE key = ?;",
                (value, key)
            )

    has_backup_task = cursor_new.execute(
        "SELECT 1 FROM task_intervals WHERE task_name = 'backup_db';"
    ).exists()
    if has_backup_task:
        next_run = cursor_current.execute(
            "SELECT next_run FROM task_intervals WHERE task_name = 'backup_db';"
        ).exists()
        cursor_new.execute(
            "UPDATE task_intervals SET next_run = ? WHERE task_name = 'backup_db';",
            (next_run,))

    cursor_new.connection.commit()
    cursor_new.connection.close()

    DBConnection().merge_wal_files()
    rename_file(
        DBConnection.default_file,
        join(dirname(DBConnection.default_file), Constants.DB_ORIGINAL_NAME)
    )
    rename_file(
        new_db_file,
        DBConnection.default_file
    )

    Server().restart(StartType.RESTART_DB_CHANGES)

    return


def import_db_backup(
    index: int,
    copy_hosting_settings: bool
) -> None:
    """Replace the current database with a backup.

    Args:
        index (int): The index of the backup (supplied by `get_backups()`).
        copy_hosting_settings (bool): Keep the hosting settings from the current
            database.

    Raises:
        DatabaseFileNotFound: No backup entry with the given index.
        InvalidDatabaseFile: The new database file is invalid or unsupported.
    """
    LOGGER.info(f"Importing database backup with index {index}")

    backup = get_backup(index)
    dest = copy(
        backup["filepath"],
        get_upload_filepath()
    )

    import_db(dest, copy_hosting_settings)
    return
