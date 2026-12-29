# -*- coding: utf-8 -*-

from __future__ import annotations

from threading import Lock
from time import time
from typing import TYPE_CHECKING, Set, Union

from backend.base.definitions import (BlocklistReason,
                                      DownloadClientIdentifier, DownloadState,
                                      StatusType)
from backend.base.files import delete_file_folder
from backend.base.helpers import force_range
from backend.base.logging import LOGGER
from backend.implementations.blocklist import add_to_blocklist
from backend.implementations.conversion import mass_convert
from backend.implementations.file_processing import mass_process_files
from backend.implementations.metadata_export import export_issues_metadata
from backend.implementations.pack_import import (ImportFailure, import_files,
                                                 is_safe_to_delete)
from backend.implementations.reader_export import export_volume_quietly
from backend.implementations.root_folders import RootFolders
from backend.implementations.volumes import Volume
from backend.internals.db import commit, get_db
from backend.internals.settings import Settings
from backend.internals.status import StatusHandlers

if TYPE_CHECKING:
    from backend.base.definitions import Download


class _RunningImports:
    "Keeps count of the imports that are using files in the download folder"

    def __init__(self) -> None:
        self.__lock = Lock()
        self.__count = 0
        return

    def __enter__(self) -> None:
        with self.__lock:
            self.__count += 1
        return

    def __exit__(self, *_) -> None:
        with self.__lock:
            self.__count -= 1
        return

    def __bool__(self) -> bool:
        return self.__count > 0


running_imports = _RunningImports()


class PostProcessingContext:
    def __init__(
        self,
        download: Download,
        source_is_seeding: bool = False
    ) -> None:
        """Create the context.

        Args:
            download (Download): The download to process.
            source_is_seeding (bool, optional): Whether the torrent client still
                uses the files, so they can only be read.
                Defaults to False.
        """
        self.download = download
        self.source_is_seeding = source_is_seeding
        return

    @property
    def keep_source(self) -> bool:
        """Whether the downloaded files belong to the torrent client and may
        never be deleted by us."""
        if getattr(self.download, 'is_protected', False):
            # E.g. the torrent was already in the client before we added it
            return True

        return (
            self.source_is_seeding
            or self.download.identifier == DownloadClientIdentifier.TORRENT
        ) and getattr(Settings().sv, 'keep_torrents_seeding', True)

    # region Ctx Database
    def remove_from_queue(self) -> None:
        "Delete the download from the queue in the database"
        get_db().execute(
            "DELETE FROM download_queue WHERE id = ?",
            (self.download.id,)
        )
        return

    def is_imported(self) -> bool:
        """Whether the files were already imported, possibly before a restart
        while the torrent was still seeding."""
        return get_db().execute(
            "SELECT 1 FROM imported_downloads WHERE download_id = ? LIMIT 1;",
            (self.download.id,)
        ).exists() is not None

    def mark_as_imported(self) -> None:
        "Remember that the files were imported, for as long as it's in the queue"
        get_db().execute("""
            INSERT OR IGNORE INTO imported_downloads(download_id)
            SELECT id FROM download_queue WHERE id = ?;
            """,
            (self.download.id,)
        )
        return

    def add_to_history(self, success: Union[bool, None] = None) -> None:
        """Add the download to history in the database.

        Args:
            success (Union[bool, None], optional): Whether the download was
                successful. If `None`, it's based on the state of the download.
                Defaults to None.
        """
        get_db().execute(
            """
            INSERT INTO download_history(
                web_link, web_title, web_sub_title,
                file_title,
                volume_id, issue_id,
                source, downloaded_at, success
            ) VALUES (
                :web_link, :web_title, :web_sub_title,
                :file_title,
                :volume_id, :issue_id,
                :source, :downloaded_at, :success
            );
            """,
            {
                'web_link': self.download.web_link,
                'web_title': self.download.web_title,
                'web_sub_title': self.download.web_sub_title,
                'file_title': self.download.title,
                'volume_id': self.download.volume_id,
                'issue_id': self.download.issue_id,
                'source': self.download.source_name,
                'downloaded_at': round(time()),
                'success': (
                    self.download.state != DownloadState.FAILED_STATE
                    if success is None else
                    success
                )
            }
        )
        return

    # region Ctx Blocklist
    def add_dl_to_blocklist(self) -> None:
        "Add the download to the blocklist in the database"
        add_to_blocklist(
            self.download.web_link,
            self.download.web_title,
            self.download.web_sub_title,
            self.download.download_link,
            self.download.download_service,
            self.download.volume_id,
            self.download.issue_id,
            BlocklistReason.LINK_BROKEN
        )
        return

    # region Ctx Importing
    def _get_explicit_issues(self) -> Set[int]:
        """Get the issues that the user asked for specifically: the issue that
        the download is for, or everything that a forced download covers.

        Returns:
            Set[int]: The IDs of the issues.
        """
        result: Set[int] = set()
        if self.download.issue_id is not None:
            result.add(self.download.issue_id)

        covered_issues = self.download.covered_issues
        if covered_issues is not None:
            forced = get_db().execute("""
                SELECT force_original_name
                FROM download_queue
                WHERE id = ?
                LIMIT 1;
                """,
                (self.download.id,)
            ).exists()

            if forced or not isinstance(covered_issues, tuple):
                start, end = force_range(covered_issues)
                result.update(
                    issue.id
                    for issue in Volume(
                        self.download.volume_id
                    ).get_issues(_skip_files=True)
                    if start <= issue.calculated_issue_number <= end
                )

        return result

    def import_download(self) -> bool:
        """Get the files that we want from the download in to the library.
        Changes `download.files` to the files in the library. The source is
        never changed. If something is imported, then the source is deleted
        afterwards, unless it's still used by the torrent client.

        Returns:
            bool: Whether something was imported. If not, `download.files` still
                is the source, the source still exists and the reason is
                reported.
        """
        source = self.download.files[0]
        volume_id = self.download.volume_id
        keep_source = self.source_is_seeding or self.keep_source
        LOGGER.debug(f'Importing download {self.download} from {source}')

        try:
            with running_imports:
                files = import_files(
                    source,
                    volume_id,
                    self._get_explicit_issues(),
                    default_name=self.download.filename_body,
                    protect_source=keep_source
                )

        except Exception as e:
            if isinstance(e, ImportFailure):
                reason = str(e)
                LOGGER.warning(
                    'Import of download %s failed, keeping the files in %s: %s',
                    self.download.title, source, reason
                )
            else:
                reason = 'Unexpected error, see the logs'
                LOGGER.exception(
                    'Import of download %s failed, keeping the files in %s: ',
                    self.download.title, source
                )

            StatusHandlers().report(
                StatusType.IMPORT_FAILED,
                f'{self.download.title} ({reason})'
            )
            return False

        # A new list, as the current one could be used by the download itself
        self.download.files = list(files)
        if not keep_source:
            self.delete_source(source)
        return True

    def delete_source(self, source: str) -> None:
        """Delete the downloaded file or folder.

        Args:
            source (str): The path to the file or folder.
        """
        if self.keep_source:
            LOGGER.debug('Keeping files of torrent: %s', source)
            return

        private_folder = getattr(self.download, 'private_folder', None)
        if private_folder is not None:
            # Everything in there, and nothing outside of it, is ours
            delete_file_folder(private_folder)
            return

        if not getattr(self.download, 'is_storage_known', True):
            # Only a guess, so it could be something else with the same name
            LOGGER.debug('Client did not report files, so not deleting any')
            return

        if not is_safe_to_delete(
            source,
            (Settings().sv.download_folder, *RootFolders().get_folder_list())
        ):
            LOGGER.error(
                'Not deleting download as it contains other folders: %s', source
            )
            return

        delete_file_folder(source)
        return

    # region Ctx Extras
    def delete_file(self) -> None:
        "Delete file from download folder"
        for f in self.download.files:
            self.delete_source(f)
        return

    def convert_file(self) -> None:
        "Convert a file into a different format based on settings"
        if not Settings().sv.convert:
            return

        self.download.files += mass_convert(
            self.download.volume_id,
            filepath_filter=self.download.files,
            update_websocket_files=True,
            process_individual_files=False
        )
        return

    def set_file_properties(self) -> None:
        "Process the file to set ownership, permissions and file date"
        mass_process_files(self.download.volume_id)
        return

    def export_metadata(self) -> None:
        "Export the metadata of the downloaded files"
        if not Settings().sv.auto_export_metadata:
            return

        export_issues_metadata(
            self.download.volume_id,
            force=True,
            filepath_filter=self.download.files
        )

        return

    def export_to_reader(self) -> None:
        "Publish the imported files in the reader folder"
        export_volume_quietly(self.download.volume_id)
        return


# region Post-Processors
class PostProcessor:
    def __init__(self, download: Download) -> None:
        self.download = download
        self.ctx = PostProcessingContext(download)
        return

    def _process_imported_files(self) -> None:
        "Everything that should happen to the files once they're in the library"
        self.ctx.convert_file()
        self.ctx.export_metadata()
        self.ctx.set_file_properties()
        commit()
        self.ctx.export_to_reader()
        return

    def success(self) -> None:
        LOGGER.info(
            f'Postprocessing of successful download: {self.download.id}'
        )
        # Import first, so that history has the actual result. It needs the entry
        # in the queue, so only remove it afterwards.
        imported = self.ctx.import_download()
        self.ctx.remove_from_queue()
        self.ctx.add_to_history(imported)
        commit()
        if imported:
            self._process_imported_files()
        return

    def seeding(self) -> None:
        return

    def canceled(self) -> None:
        LOGGER.info(f'Postprocessing of canceled download: {self.download.id}')
        self.ctx.delete_file()
        self.ctx.remove_from_queue()
        return

    def shutdown(self) -> None:
        LOGGER.info(f'Postprocessing of shut down download: {self.download.id}')
        self.ctx.delete_file()
        return

    def failed(self) -> None:
        LOGGER.info(f'Postprocessing of failed download: {self.download.id}')
        self.ctx.remove_from_queue()
        self.ctx.add_to_history()
        commit()
        self.ctx.delete_file()
        return

    def perm_failed(self) -> None:
        LOGGER.info(
            f'Postprocessing of permanently failed download: {self.download.id}'
        )
        self.ctx.remove_from_queue()
        self.ctx.add_to_history()
        self.ctx.add_dl_to_blocklist()
        commit()
        self.ctx.delete_file()
        return


class PostProcessorExternalComplete(PostProcessor):
    """
    For downloads of which the external client doesn't need the files anymore
    once it's completed. Importing takes care of it being a file or a folder.
    """


class PostProcessorExternalCopySeeding(PostProcessor):
    """
    For torrents of which the files are imported while they're still seeding.
    The files are only ever read until the torrent is completely done.
    """

    def __init__(self, download: Download) -> None:
        self.download = download
        self.ctx = PostProcessingContext(download, source_is_seeding=True)
        self.import_failed = False
        return

    def _import(self) -> None:
        source_files = self.download.files
        try:
            imported = self.ctx.import_download()
            self.import_failed = not imported
            if imported:
                self.ctx.mark_as_imported()
            self.ctx.add_to_history(imported)
            commit()
            if imported:
                self._process_imported_files()

        finally:
            self.download.files = source_files
        return

    def seeding(self) -> None:
        LOGGER.info(f'Postprocessing of seeding download: {self.download.id}')
        if self.ctx.is_imported():
            LOGGER.debug('Files were already imported')
            return

        self._import()
        return

    def success(self) -> None:
        LOGGER.info(
            f'Postprocessing of successful download: {self.download.id}'
        )
        if not self.import_failed and not self.ctx.is_imported():
            # Completed without us having seen it seeding
            self._import()

        self.ctx.remove_from_queue()
        commit()
        if not self.import_failed:
            self.ctx.delete_file()
        return
