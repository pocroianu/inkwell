# -*- coding: utf-8 -*-

from __future__ import annotations

from os import listdir
from os.path import basename, exists, isdir, islink, join, realpath
from re import compile
from sqlite3 import OperationalError
from threading import Lock
from time import sleep
from typing import (TYPE_CHECKING, Any, Dict, Iterable, List, Set, Tuple,
                    Union, cast)

from typing_extensions import assert_never

from backend.base.custom_exceptions import (ClientNotWorking,
                                            CredentialInvalid,
                                            DownloadLinkBroken,
                                            DownloadLinkRejected,
                                            DownloadQueueEntryNotFound,
                                            DownloadQueueEntryUnmovable,
                                            DownloadServiceRateLimitReached,
                                            EnqueuingDownloadFailure,
                                            InvalidKeyValue, IssueNotFound)
from backend.base.definitions import (BlocklistReason, BrokenClientReason,
                                      Constants, Download,
                                      DownloadClientIdentifier,
                                      DownloadService, DownloadState,
                                      DownloadType,
                                      EnqueuingDownloadFailureReason,
                                      ExternalDownload, SeedingHandling)
from backend.base.files import (create_folder, delete_file_folder,
                                folder_is_inside_folder)
from backend.base.helpers import (CommaList, Singleton, get_link_identity,
                                  redact_url)
from backend.base.logging import LOGGER
from backend.features.post_processing import (PostProcessor,
                                              PostProcessorExternalComplete,
                                              PostProcessorExternalCopySeeding,
                                              running_imports)
from backend.implementations.blocklist import add_to_blocklist
from backend.implementations.download_client_manager import DownloadClients
from backend.implementations.download_clients.base import BaseDirectDownload
from backend.implementations.download_clients.Torrent import TorrentDownload
from backend.implementations.download_prepper_manager import DownloadPreppers
from backend.implementations.external_client_manager import (
    BaseTorrentClient, ExternalClients)
from backend.implementations.indexer_client_manager import IndexerClients
from backend.implementations.seeding import get_own_folders_in_torrents
from backend.implementations.volumes import Issue, Volume
from backend.internals.db import commit, get_db, iter_commit
from backend.internals.server import (AddedToQueueEvent, QueueStatusEvent,
                                      RemovedFromQueueEvent, Server, WebSocket)
from backend.internals.settings import Settings

if TYPE_CHECKING:
    from threading import Thread

own_folder_regex = compile(
    # Of a direct download, or of an import that is unpacking files
    r'\.inkwell-(?:download-[0-9a-f]{32}|(?P<import>[a-z0-9_]{8}))'
)
"The names of the folders that we make in the download folder"


class DownloadHandler(metaclass=Singleton):
    queue: List[Download] = []

    def __init__(self) -> None:
        """Setup the download handler"""
        self.settings = Settings()
        self.__process_lock = Lock()
        create_folder(self.settings.sv.download_folder)
        return

    # region Adding
    def __prepare_downloads_for_queue(
        self,
        downloads: List[Download],
        forced_match: bool
    ) -> List[Download]:
        """Get download instances ready to be put in the queue.
        Registers them in the db if not already. Adds them to the queue.
        Creates the download thread.
        For torrents, it chooses the client and runs the download (status) thread.

        Args:
            downloads (List[Download]): The downloads to get ready.

            forced_match (bool): The download was forced.

        Returns:
            List[Download]: The downloads, now prepared.
        """
        cursor = get_db()
        for download in downloads:
            if download.id is None:
                if isinstance(download, ExternalDownload):
                    external_client_id = download.external_client.id
                else:
                    external_client_id = None

                if isinstance(download.covered_issues, tuple):
                    covered_issues = str(CommaList(
                        map(str, download.covered_issues)
                    ))

                elif isinstance(download.covered_issues, float):
                    covered_issues = str(download.covered_issues)

                else:
                    covered_issues = None

                torrent_data: Dict[str, Any] = {
                    'issue_id': None,
                    'torrent_name': None,
                    'torrent_file': None
                }
                download_link = download.download_link
                if isinstance(download, TorrentDownload):
                    torrent_data = {
                        'issue_id': download.issue_id,
                        'torrent_name': download.torrent_name,
                        'torrent_file': download.torrent_file
                    }
                    if download.torrent_file is not None:
                        # The link isn't needed anymore and has the API key of
                        # the indexer, so don't store it
                        download_link = get_link_identity(download_link)

                download.id = cursor.execute(
                    """
                    INSERT INTO download_queue(
                        volume_id, client_type, external_client_id,
                        download_link, covered_issues, force_original_name,
                        source_type, source_name,
                        web_link, web_title, web_sub_title,
                        issue_id, torrent_name, torrent_file
                    )
                    VALUES (
                        :volume_id, :client_type, :external_client_id,
                        :download_link, :covered_issues, :force_original_name,
                        :source_type, :source_name,
                        :web_link, :web_title, :web_sub_title,
                        :issue_id, :torrent_name, :torrent_file
                    );
                    """,
                    {
                        'volume_id': download.volume_id,
                        'client_type': download.identifier.value,
                        'external_client_id': external_client_id,
                        'download_link': download_link,
                        'covered_issues': covered_issues,
                        'force_original_name': forced_match,
                        'source_type': download.download_service.value,
                        'source_name': download.source_name,
                        'web_link': download.web_link,
                        'web_title': download.web_title,
                        'web_sub_title': download.web_sub_title,
                        **torrent_data
                    }
                ).lastrowid

            # A torrent that is already complete is imported immediately. So
            # everything has to be registered before starting the thread, as the
            # thread will also undo that registration.
            commit()
            self.queue.append(download)
            WebSocket().emit(AddedToQueueEvent(download))

            if not isinstance(download, ExternalDownload):
                download.download_thread = Server().get_db_thread(
                    target=self.__run_download,
                    args=(download,),
                    name=f'DownloadThread-{download.id}'
                )

            else:
                thread = Server().get_db_thread(
                    target=self.__run_external_download,
                    args=(download,),
                    name=f'ExternalDownloadThread-{download.id}'
                )
                download.download_thread = thread
                thread.start()

        return downloads

    def add(
        self,
        link: str,
        indexer_id: int,
        title: str,
        volume_id: int,
        issue_id: Union[int, None] = None,
        web_link: Union[str, None] = None,
        force_match: bool = False
    ) -> List[Dict[str, Any]]:
        """Add a download to the queue.

        Args:
            link (str): A link to download from.

            indexer_id (int): The ID of the indexer that the link came from.

            title (str): The original title returned by the indexer.

            volume_id (int): The ID of the volume for which the download is
                intended.

            issue_id (Union[int, None], optional): The ID of the issue for which
                the download is intended.
                Defaults to None.

            web_link (Union[str, None], optional): A link to the webpage for
                the download.
                Defaults to None.

            force_match (bool, optional): On sources where downloads are
                filtered, don't and instead download everything.
                Defaults to False.

        Raises:
            EnqueuingDownloadFailure: Failed to add download to queue.

        Returns:
            List[Dict[str, Any]]: Queue entries that were added from the link.
        """
        LOGGER.info(
            'Adding download for ' +
            f'volume {volume_id}{f" issue {issue_id}" if issue_id else ""}: ' +
            f'{redact_url(link)}'
        )

        indexer = IndexerClients.get_client(indexer_id)
        if indexer.download_type == DownloadType.TORRENT:
            in_queue = self.torrent_in_queue(
                link, web_link, volume_id, issue_id
            )
        else:
            in_queue = self.link_in_queue(link)

        if in_queue:
            LOGGER.info('Download already in queue')
            return []

        PrepperClass = DownloadPreppers.get_prepper(
            indexer.download_type, indexer.client_type
        )
        prepper = PrepperClass(
            link, indexer_id,
            title,
            volume_id, issue_id,
            web_link,
            force_match
        )

        try:
            downloads = prepper.get_downloads()

        except EnqueuingDownloadFailure as e:
            if indexer.download_type != DownloadType.DDL:
                if e.reason == EnqueuingDownloadFailureReason.WEBPAGE_BROKEN:
                    # The link isn't a webpage and has the API key of the indexer
                    add_to_blocklist(
                        web_link=web_link,
                        web_title=title,
                        web_sub_title=None,
                        download_link=link,
                        download_service=(
                            DownloadService.TORRENT
                            if indexer.download_type == DownloadType.TORRENT
                            else DownloadService.USENET
                        ),
                        volume_id=volume_id,
                        issue_id=issue_id,
                        reason=BlocklistReason.LINK_BROKEN
                    )

            elif e.reason == EnqueuingDownloadFailureReason.WEBPAGE_BROKEN:
                add_to_blocklist(
                    web_link=link,
                    web_title=prepper.web_title,
                    web_sub_title=None,
                    download_link=None,
                    download_service=None,
                    volume_id=volume_id,
                    issue_id=issue_id,
                    reason=BlocklistReason.LINK_BROKEN
                )

            elif e.reason == EnqueuingDownloadFailureReason.NO_WORKING_LINKS:
                add_to_blocklist(
                    web_link=link,
                    web_title=prepper.web_title,
                    web_sub_title=None,
                    download_link=None,
                    download_service=None,
                    volume_id=volume_id,
                    issue_id=issue_id,
                    reason=BlocklistReason.NO_WORKING_LINKS
                )

            raise e

        result = self.__prepare_downloads_for_queue(
            downloads,
            forced_match=force_match
        )

        self._process_queue()
        return [r.as_dict() for r in result]

    def add_multiple(self, add_args: Iterable[Tuple[
        str, int, str, int, Union[int, None], Union[str, None], bool
    ]]) -> None:
        for entry in add_args:
            try:
                self.add(*entry)
            except EnqueuingDownloadFailure:
                pass

            commit()
            sleep(1.0)
        return

    def __load_downloads(self) -> None:
        """
        Load downloads from the database and add them to the queue
        for re-downloading.
        """
        cursor = get_db()
        downloads = cursor.execute("""
            SELECT
                id, volume_id, client_type, external_client_id,
                download_link, covered_issues,
                force_original_name,
                source_type, source_name,
                web_link, web_title, web_sub_title,
                issue_id, external_id,
                torrent_name, torrent_file,
                was_in_client, files_copied
            FROM download_queue;
        """).fetchall()

        if downloads:
            LOGGER.info('Loading downloads')

        for download in iter_commit(downloads):
            LOGGER.debug(f'Download from database: {download["id"]}')
            if download['covered_issues'] is None:
                covered_issues = None

            elif ',' in download['covered_issues']:
                covered_issues = (
                    float(download['covered_issues'].split(',')[0]),
                    float(download['covered_issues'].split(',')[1])
                )

            else:
                covered_issues = float(download['covered_issues'])

            DownloadClient = DownloadClients.get_client(
                DownloadClientIdentifier(download['client_type'])
            )
            kwargs: Dict[str, Any] = {}
            if issubclass(
                DownloadClient,
                ExternalDownload
            ):
                kwargs = {
                    'external_client': ExternalClients.get_client(
                        download['external_client_id']
                    )
                }

            if issubclass(DownloadClient, TorrentDownload):
                # Issue could've been removed in the meantime
                issue_exists = cursor.execute(
                    "SELECT 1 FROM issues WHERE id = ? LIMIT 1;",
                    (download['issue_id'],)
                ).exists()
                kwargs.update({
                    'issue_id': (
                        download['issue_id'] if issue_exists else None
                    ),
                    'external_id': download['external_id'],
                    'torrent_name': download['torrent_name'],
                    'torrent_file': download['torrent_file'],
                    'was_in_client': bool(download['was_in_client']),
                    'files_copied': bool(download['files_copied'])
                })

            try:
                dl_instance = DownloadClient(
                    download_link=download['download_link'],
                    volume_id=download['volume_id'],
                    covered_issues=covered_issues,
                    download_service=DownloadService(download['source_type']),
                    source_name=download['source_name'],
                    web_link=download['web_link'],
                    web_title=download['web_title'],
                    web_sub_title=download['web_sub_title'],
                    forced_match=download['force_original_name'],
                    **kwargs
                )
                dl_instance.id = download['id']

            except DownloadLinkBroken:
                # Link is broken

                issue_id = None
                if isinstance(covered_issues, float):
                    issue_id = Issue.from_volume_and_calc_number(
                        download['volume_id'],
                        covered_issues
                    ).id

                add_to_blocklist(
                    web_link=download['web_link'],
                    web_title=download['web_title'],
                    web_sub_title=download['web_sub_title'],
                    download_link=download['download_link'],
                    download_service=DownloadService(download['source_type']),
                    volume_id=download['volume_id'],
                    issue_id=issue_id,
                    reason=BlocklistReason.LINK_BROKEN
                )
                cursor.execute(
                    "DELETE FROM download_queue WHERE id = ?;",
                    (download['id'],)
                )
                continue

            except (
                DownloadServiceRateLimitReached, IssueNotFound,
                ClientNotWorking, DownloadLinkRejected
            ):
                cursor.execute(
                    "DELETE FROM download_queue WHERE id = ?;",
                    (download['id'],)
                )
                continue

            self.__prepare_downloads_for_queue(
                [dl_instance],
                forced_match=download['force_original_name']
            )

        self._process_queue()
        return

    def __delete_leftovers(self) -> None:
        """Delete the folders of direct downloads that were running when we
        didn't get the chance to stop properly. Should only be called before any
        download is started, as those get a new folder."""
        folder = self.settings.sv.download_folder
        try:
            for name in listdir(folder):
                path = join(folder, name)
                match = own_folder_regex.fullmatch(name)
                if (
                    match is not None
                    and match.group('import') is None
                    and isdir(path)
                    and not islink(path)
                ):
                    LOGGER.info('Deleting unfinished download: %s', path)
                    delete_file_folder(path)

        except OSError:
            LOGGER.exception("Can't delete unfinished downloads: ")
        return

    def load_downloads(self) -> Thread:
        """Load downloads from the database and add them to the queue
        for re-downloading. This is done in a separate thread.

        Returns:
            Thread: The thread that is loading the downloads.
        """
        self.__delete_leftovers()
        result = Server().get_db_thread(
            target=self.__load_downloads,
            name="DownloadImportThread"
        )
        result.start()
        return result

    # region Running Download
    def __run_download(self, download: Download) -> None:
        """Start a download. Intended to be run in a thread.

        Args:
            download (Download): The download to run.
                One of the entries in self.queue.
        """
        LOGGER.info(f'Starting download: {download.id}')

        try:
            self.__run_and_process_download(download)

        except Exception:
            # E.g. can't connect to host or database is locked
            LOGGER.exception("Download %d failed: ", download.id)
            self.__rollback()
            if download.state != DownloadState.SHUTDOWN_STATE:
                self.__fail_download(download)

        if download.state == DownloadState.SHUTDOWN_STATE:
            return

        # Whatever happened, nothing will look after the download anymore
        if download in self.queue:
            self.queue.remove(download)
        WebSocket().emit(RemovedFromQueueEvent(download))

        self._process_queue()
        return

    def __run_and_process_download(self, download: Download) -> None:
        """Run a download and act on the result.

        Args:
            download (Download): The download.
        """
        ws = WebSocket()
        status_event = QueueStatusEvent(download)
        try:
            download.run()

        except DownloadServiceRateLimitReached as e:
            download.stop(DownloadState.FAILED_STATE)
            self._remove_all_of_service(e.service, exclude_id=download.id)

        ws.emit(status_event)
        pp = PostProcessor(download)
        if download.state == DownloadState.SHUTDOWN_STATE:
            pp.shutdown()

        elif download.state == DownloadState.CANCELED_STATE:
            pp.canceled()

        elif download.state == DownloadState.FAILED_STATE:
            pp.failed()

        elif download.state == DownloadState.DOWNLOADING_STATE:
            download.state = DownloadState.IMPORTING_STATE
            ws.emit(status_event)

            # While this download is post-processing, start the next one.
            self._process_queue()

            pp.success()

        return

    def __fail_download(self, download: Download) -> None:
        """Handle a direct download that failed unexpectedly. If the database
        keeps failing, then the download stays in there and is tried again after
        a restart.

        Args:
            download (Download): The download.
        """
        if download.state != DownloadState.CANCELED_STATE:
            download.state = DownloadState.FAILED_STATE
        WebSocket().emit(QueueStatusEvent(download))

        ctx = PostProcessor(download).ctx
        for tries_left in reversed(range(Constants.DB_FAILURE_RETRIES)):
            try:
                is_in_database = get_db().execute(
                    "SELECT 1 FROM download_queue WHERE id = ? LIMIT 1;",
                    (download.id,)
                ).exists()
                if is_in_database:
                    # Otherwise the result is in the history already
                    ctx.remove_from_queue()
                    if download.state == DownloadState.FAILED_STATE:
                        ctx.add_to_history()
                commit()
                break

            except OperationalError:
                LOGGER.exception(
                    "Database failed while removing download %d: ", download.id
                )
                self.__rollback()
                if tries_left:
                    sleep(Constants.DB_FAILURE_DELAY)

        try:
            private_folder = getattr(download, 'private_folder', None)
            if private_folder is not None and isdir(private_folder):
                delete_file_folder(private_folder)
        except OSError:
            LOGGER.exception("Can't delete files of download: ")
        return

    def __remove_external_download(self, download: ExternalDownload) -> None:
        """Remove an external download from the queue and database. Does not
        touch the download in the client, nor any files.

        Args:
            download (ExternalDownload): The download to remove.
        """
        get_db().execute(
            "DELETE FROM download_queue WHERE id = ?;",
            (download.id,)
        )
        commit()

        if (
            isinstance(download, TorrentDownload)
            and download.external_id is not None
        ):
            cast(
                BaseTorrentClient, download.external_client
            ).forget_download(download.external_id)

        if download in self.queue:
            self.queue.remove(download)
        WebSocket().emit(RemovedFromQueueEvent(download))
        return

    def __start_external_download(self, download: ExternalDownload) -> bool:
        """Add an external download to its client. Keeps trying while the
        client can't be reached.

        Args:
            download (ExternalDownload): The download to start.

        Returns:
            bool: Whether the download should be processed further. If not, the
                client refused it and it's removed from the queue.
        """
        while download.state not in (
            DownloadState.CANCELED_STATE,
            DownloadState.SHUTDOWN_STATE
        ):
            try:
                download.run()
                break

            except (ClientNotWorking, CredentialInvalid) as e:
                if (
                    isinstance(e, ClientNotWorking)
                    and e.reason == BrokenClientReason.CONNECTION_ERROR
                ):
                    download.sleep_event.wait(
                        timeout=Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL
                    )
                    continue

                LOGGER.error(
                    "External client %s refused download %d",
                    download.external_client.title, download.id
                )
                download.state = DownloadState.FAILED_STATE
                WebSocket().emit(QueueStatusEvent(download))
                # Not the fault of the link, so don't blocklist it
                PostProcessor(download).ctx.add_to_history()
                self.__remove_external_download(download)
                return False

        if isinstance(download, TorrentDownload) and download.external_id:
            # Makes it possible to continue with this torrent after a restart
            get_db().execute(
                """
                UPDATE download_queue
                SET external_id = ?, was_in_client = ?
                WHERE id = ?;
                """,
                (
                    download.external_id,
                    download.was_in_client,
                    download.id
                )
            )
            commit()

        return True

    def __update_external_download(self, download: ExternalDownload) -> bool:
        """Update the status of an external download.

        Args:
            download (ExternalDownload): The download to update.

        Returns:
            bool: Whether the status is up to date. `False` if the client
                currently isn't working.
        """
        if download.state in (
            DownloadState.CANCELED_STATE,
            DownloadState.SHUTDOWN_STATE
        ):
            return True

        try:
            download.update_status()

        except (ClientNotWorking, CredentialInvalid):
            # Client could be restarting, so we don't know anything about
            # the download
            return False

        WebSocket().emit(QueueStatusEvent(download))
        return True

    def __run_external_download(self, download: ExternalDownload) -> None:
        """Start an external download. Intended to be run in a thread.

        Args:
            download (ExternalDownload): The external download to run.
                One of the entries in self.queue.
        """
        is_started = is_done = False
        while True:
            try:
                if not is_started:
                    if not self.__start_external_download(download):
                        return
                    is_started = True

                is_up_to_date = (
                    is_done
                    or self.__update_external_download(download)
                )

                if download.state == DownloadState.SHUTDOWN_STATE:
                    return

                if is_up_to_date and not is_done:
                    is_done = self.__process_up_to_date_download(download)

                if is_done:
                    self.__remove_external_download(download)
                    return

            except OperationalError:
                # E.g. database is locked. Without this thread, nothing would
                # look after the download anymore.
                LOGGER.exception(
                    "Database failed while handling download %d, trying again: ",
                    download.id
                )
                self.__rollback()
                if download.state == DownloadState.SHUTDOWN_STATE:
                    return
                # Waiting for the event returns immediately if it's canceled
                sleep(min(1.0, Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL))

            download.sleep_event.wait(
                timeout=Constants.EXTERNAL_CLIENT_UPDATE_INTERVAL
            )

    @staticmethod
    def __rollback() -> None:
        "Forget changes that aren't committed, if the database allows it"
        try:
            get_db().connection.rollback()
        except OperationalError:
            pass
        return

    def __process_up_to_date_download(self, download: ExternalDownload) -> bool:
        """Act on the current state of an external download.

        Args:
            download (ExternalDownload): The external download.

        Returns:
            bool: Whether we're done with the download.
        """
        if isinstance(download, TorrentDownload):
            if (
                download.is_missing
                and download.state != DownloadState.CANCELED_STATE
            ):
                self.__process_missing_torrent(download)
                return True

            # Setting can be changed while the download is running
            if download.is_protected:
                return self.__process_protected_torrent(download)

        return self.__process_external_download(download)

    def __process_missing_torrent(self, download: TorrentDownload) -> None:
        """Handle a torrent that is gone from the client. We don't know why, so
        the files are never deleted.

        Args:
            download (TorrentDownload): The torrent.
        """
        LOGGER.warning(
            "Torrent of download %d is gone from client %s. Not following it "
            "anymore and leaving its files as they are.",
            download.id, download.external_client.title
        )
        if not download.files_copied:
            download.state = DownloadState.FAILED_STATE
            PostProcessor(download).ctx.add_to_history()
            commit()
        return

    def __process_protected_torrent(self, download: TorrentDownload) -> bool:
        """Act on the current state of a torrent that has to stay in the client.
        Files are only ever copied. The post-processing methods for a canceled,
        failed, successful or shut down download should NEVER be called in here,
        because they delete or move the files of the torrent.

        Args:
            download (TorrentDownload): The torrent.

        Returns:
            bool: Whether we're done with the download.
        """
        if download.state == DownloadState.CANCELED_STATE:
            LOGGER.info(
                "Download %d is canceled, leaving torrent and files as they are",
                download.id
            )
            return True

        if download.state == DownloadState.FAILED_STATE:
            LOGGER.info(
                "Download %d failed, leaving torrent and files as they are",
                download.id
            )
            ctx = PostProcessor(download).ctx
            ctx.add_to_history()
            ctx.add_dl_to_blocklist()
            commit()
            return True

        if download.state not in (
            DownloadState.SEEDING_STATE,
            DownloadState.IMPORTING_STATE
        ):
            return False

        if download.files_copied:
            return True

        storage = download.files[0]
        if not exists(storage):
            LOGGER.error(
                "Files of finished torrent not found at %s. Is a remote "
                "mapping missing for client %s? Trying again later.",
                storage, download.external_client.title
            )
            return False

        real_storage = realpath(storage)
        real_volume_folder = realpath(Volume(download.volume_id).vd.folder)
        if (
            folder_is_inside_folder(real_volume_folder, real_storage)
            or folder_is_inside_folder(real_storage, real_volume_folder)
        ):
            # Importing would replace the files of the torrent
            LOGGER.error(
                "Torrent is stored inside the volume folder, so not importing "
                "it: %s",
                storage
            )
            download.state = DownloadState.FAILED_STATE
            PostProcessor(download).ctx.add_to_history()
            commit()
            return True

        try:
            PostProcessorExternalCopySeeding(download).seeding()
        except Exception:
            LOGGER.exception(
                "Importing copy of torrent failed. Torrent is not affected: "
            )
            get_db().connection.rollback()
            download.state = DownloadState.FAILED_STATE
            PostProcessor(download).ctx.add_to_history()
            commit()

        return True

    def __process_external_download(self, download: ExternalDownload) -> bool:
        """Act on the current state of an external download that is allowed to
        be removed from the client.

        Args:
            download (ExternalDownload): The external download.

        Returns:
            bool: Whether we're done with the download.
        """
        copy_seeding = False
        if isinstance(download, TorrentDownload):
            if download.external_id is None:
                # Canceled before it was added to the client. We were not able
                # to check if the torrent was already in the client, so don't
                # touch any files.
                return True

            seeding_handling = self.settings.sv.seeding_handling
            if seeding_handling == SeedingHandling.COMPLETE:
                pass

            elif seeding_handling == SeedingHandling.COPY:
                copy_seeding = True

            else:
                assert_never(seeding_handling)

        pp: PostProcessor
        if copy_seeding:
            pp = PostProcessorExternalCopySeeding(download)
        else:
            pp = PostProcessorExternalComplete(download)

        if download.state == DownloadState.CANCELED_STATE:
            self.__remove_from_client(download, delete_files=True)
            pp.canceled()
            return True

        if download.state == DownloadState.FAILED_STATE:
            self.__remove_from_client(download, delete_files=True)
            pp.perm_failed()
            return True

        if (
            isinstance(download, TorrentDownload)
            and copy_seeding
            and download.state in (
                DownloadState.SEEDING_STATE,
                # Seeding could be finished before we noticed that it started
                DownloadState.IMPORTING_STATE
            )
            and not download.files_copied
        ):
            files = download.files
            pp.seeding()
            download.files = files
            download.files_copied = True
            get_db().execute(
                "UPDATE download_queue SET files_copied = 1 WHERE id = ?;",
                (download.id,)
            )
            commit()

        if download.state == DownloadState.IMPORTING_STATE:
            if self.settings.sv.delete_completed_downloads:
                self.__remove_from_client(download, delete_files=False)
            pp.success()
            return True

        # Queued
        # Or downloading
        # Or seeding with files copied
        # Or seeding with seeding_handling = 'complete'
        return False

    @staticmethod
    def __remove_from_client(
        download: ExternalDownload,
        delete_files: bool
    ) -> None:
        """Remove a download from its client, if the client is working.

        Args:
            download (ExternalDownload): The download.
            delete_files (bool): Whether to also delete the files.
        """
        try:
            download.remove_from_client(delete_files=delete_files)
        except (ClientNotWorking, CredentialInvalid):
            LOGGER.error(
                "Failed to remove download %d from client %s",
                download.id, download.external_client.title
            )
        return

    # region Queue Management
    def link_in_queue(self, link: str) -> bool:
        """Check if a link is already in the queue.

        Args:
            link (str): The link to check for.

        Returns:
            bool: Whether the link is in the queue.
        """
        return any(
            link in (d.web_link, d.download_link)
            for d in self.queue
        )

    def torrent_in_queue(
        self,
        link: str,
        web_link: Union[str, None],
        volume_id: int,
        issue_id: Union[int, None]
    ) -> bool:
        """Check if a torrent is already in the queue for the volume or issue.
        A pack can be downloaded for multiple volumes at the same time.

        Args:
            link (str): The download link, which can be different every time.
            web_link (Union[str, None]): The link to the page of the release.
            volume_id (int): The ID of the volume that it's for.
            issue_id (Union[int, None]): The ID of the issue that it's for.

        Returns:
            bool: Whether the torrent is in the queue.
        """
        link_identity = get_link_identity(link)
        for download in self.queue:
            if not (
                link == download.web_link
                or link_identity == get_link_identity(download.download_link)
                or web_link and web_link == download.web_link
            ):
                continue

            if not (
                isinstance(download, TorrentDownload)
                and download.is_protected
            ):
                # The first one that finishes would remove the files
                return True

            if (
                download.volume_id == volume_id
                and (
                    isinstance(download.covered_issues, float)
                    or download.issue_id in (None, issue_id)
                )
            ):
                return True

        return False

    def download_for_volume_queued(self, volume_id: int) -> bool:
        """Check whether there is a download in the queue for a given volume.

        Args:
            volume_id (int): The ID of the volume to check for.

        Returns:
            bool: Whether there is a download in the queue for the given volume.
        """
        return any(
            d.volume_id == volume_id
            for d in self.queue
        )

    def _process_queue(self) -> None:
        """
        Handle the queue. In the case that there is something in the queue
        and not the max amount of downloads are active, start a download.
        This can safely be called at any point in time and with the queue in
        any state.
        """
        active_downloads = 0
        max_downloads = self.settings.sv.concurrent_direct_downloads
        with self.__process_lock:
            for download in list(self.queue):
                if isinstance(download, ExternalDownload):
                    continue

                if download.state == DownloadState.DOWNLOADING_STATE:
                    active_downloads += 1

                elif (
                    download.state == DownloadState.QUEUED_STATE
                    and active_downloads < max_downloads
                ):
                    if (
                        download.download_thread is not None
                        # Could've been started by another thread just now
                        and download.download_thread.ident is None
                    ):
                        download.download_thread.start()
                    active_downloads += 1

                if active_downloads >= max_downloads:
                    break

        return

    def set_queue_location(
        self,
        download_id: int,
        index: int
    ) -> None:
        """Set the location of a download in the queue.

        Args:
            download_id (int): The ID of the download to move.

            index (int): The new index of the download.

        Raises:
            DownloadQueueEntryNotFound: The ID doesn't map to any download in
                the queue.
            DownloadUnmovable: The download is not allowed to be moved.
            InvalidKeyValue: The index is out of bounds.
        """
        download = self.get_one(download_id)
        if download.state != DownloadState.QUEUED_STATE:
            raise DownloadQueueEntryUnmovable(download_id)

        if index < 0 or index >= len(self.queue):
            raise InvalidKeyValue('index', index)

        self.queue.remove(download)
        self.queue.insert(index, download)
        return

    # region Getting
    def get_all(self) -> List[Dict[str, Any]]:
        """Get all queue entries

        Returns:
            List[Dict[str, Any]]: All queue entries.
        """
        return [e.as_dict() for e in self.queue]

    def get_one(self, download_id: int) -> Download:
        """Get a queue entry based on it's ID.

        Args:
            download_id (int): The ID of the download to fetch.

        Raises:
            DownloadQueueEntryNotFound: The ID doesn't map to any download in
                the queue.

        Returns:
            Download: The queue entry.
        """
        for entry in self.queue:
            if entry.id == download_id:
                return entry
        raise DownloadQueueEntryNotFound(download_id)

    # region Removing and stopping
    def remove(self, download_id: int, blocklist: bool = False) -> None:
        """Remove a download entry from the queue.

        Args:
            download_id (int): The ID of the download to remove from the queue.

            blocklist (bool, optional): Add the page link to the blocklist.
                Defaults to False.

        Raises:
            DownloadQueueEntryNotFound: The ID doesn't map to any download in
                the queue.
        """
        LOGGER.info(f'Removing download with id {download_id} and {blocklist=}')

        download = self.get_one(download_id)
        if not download.download_thread:
            return

        prev_state = download.state
        was_thread_running = download.download_thread.is_alive()
        download.stop()
        WebSocket().emit(QueueStatusEvent(download))

        if (
            # DDL download
            not isinstance(download, ExternalDownload)
            and (
                # Download was queued when we stopped it
                prev_state == DownloadState.QUEUED_STATE
                # Download errored out without catching it
                or not was_thread_running
            )
        ):
            if download in self.queue:
                self.queue.remove(download)
            PostProcessor(download).canceled()
            WebSocket().emit(RemovedFromQueueEvent(download))

        elif (
            isinstance(download, ExternalDownload)
            and not was_thread_running
        ):
            # Download errored out without catching it, so there's no thread
            # that will handle the removal.
            self.__remove_external_download(download)

        if blocklist:
            add_to_blocklist(
                web_link=download.web_link,
                web_title=download.web_title,
                web_sub_title=download.web_sub_title,
                download_link=download.download_link,
                download_service=download.download_service,
                volume_id=download.volume_id,
                issue_id=download.issue_id,
                reason=BlocklistReason.ADDED_BY_USER
            )

        return

    def _remove_all_of_service(
        self,
        download_service: DownloadService,
        exclude_id: int
    ) -> None:
        """Remove all downloads from the queue that are from a given download
        download service, except for the one with the id of `exclude_id`.
        That one will be handled by the download itself.

        Args:
            download_service (DownloadService): The service of which to remove
                all downloads in the queue.
            exclude_id (int): The ID of the download to not remove from the
                queue.
        """
        for download in reversed(self.queue):
            if (
                download.download_service == download_service
                and download.id != exclude_id
            ):
                self.remove(download.id)
        return

    def remove_all(self) -> None:
        """Remove all downloads from the queue"""
        for download in reversed(self.queue):
            self.remove(download.id)

        for download in self.queue:
            if download.download_thread is not None:
                download.download_thread.join()

        get_db().execute(
            "DELETE FROM download_queue;"
        )

        return

    def stop_handle(self) -> None:
        """Cancel any running download and stop the handler"""
        LOGGER.debug('Stopping download thread')

        for e in self.queue:
            e.stop(DownloadState.SHUTDOWN_STATE)

        for e in self.queue:
            if (
                e.download_thread is not None
                and e.download_thread.is_alive()
            ):
                e.download_thread.join()

        return

    def empty_download_folder(self) -> List[str]:
        """
        Empty the download folder of files that aren't being downloaded.
        Handy in the case that a crash left half-downloaded files behind in the
        folder. Only deletes folders that were made by us. Everything else could
        be from a torrent, even if it's not in any of the clients.

        Returns:
            List[str]: The names of the files and folders that were left alone,
                because they weren't made by us.

        Raises:
            ClientNotWorking: Can't find out which files belong to torrents, so
                nothing is deleted.
            CredentialInvalid: Credentials of a torrent client are invalid, so
                nothing is deleted.
        """
        LOGGER.info('Emptying the download folder')
        folder = self.settings.sv.download_folder

        torrent_names = get_own_folders_in_torrents()

        # List the folder before checking what is used. What is made after that,
        # is then not in the list.
        names = listdir(folder)
        is_importing = bool(running_imports)
        used_names = {
            basename(download.private_folder)
            for download in self.queue
            if isinstance(download, BaseDirectDownload)
            and download.private_folder is not None
        }

        unknown_names: List[str] = []
        for name in names:
            path = join(folder, name)
            match = own_folder_regex.fullmatch(name)
            if (
                match is None
                or name in torrent_names
                or islink(path)
                or not isdir(path)
            ):
                unknown_names.append(name)

            elif not (
                name in used_names
                or match.group('import') and is_importing
            ):
                delete_file_folder(path)

        if unknown_names:
            LOGGER.warning(
                "Not deleting %d files and folders in the download folder, as "
                "they weren't made by Inkwell and could belong to torrents: %s",
                len(unknown_names), unknown_names
            )
        return unknown_names


# region Download History
def get_download_history(
    volume_id: Union[int, None] = None,
    issue_id: Union[int, None] = None,
    offset: int = 0
) -> List[Dict[str, Any]]:
    """Get the download history in blocks of 50.

    Args:
        volume_id (Union[int, None], optional): Get the history of a specific
            volume.
            Defaults to None.

        issue_id (Union[int, None], optional): Get the history of a specific
            issue. No need to supply volume_id in order to get issue history.
            Defaults to None.

        offset (int, optional): The offset of the list. The higher the number,
            the deeper into history you go.
            Defaults to 0.

    Returns:
        List[Dict[str, Any]]: The history entries.
    """
    if issue_id is not None:
        comm = """
            SELECT
                web_link, web_title, web_sub_title,
                file_title,
                volume_id, issue_id,
                source, downloaded_at, success
            FROM download_history
            WHERE issue_id = :issue_id
            ORDER BY downloaded_at DESC
            LIMIT 50
            OFFSET :offset;
            """

    elif volume_id is not None:
        comm = """
            SELECT
                web_link, web_title, web_sub_title,
                file_title,
                volume_id, issue_id,
                source, downloaded_at, success
            FROM download_history
            WHERE volume_id = :volume_id
            ORDER BY downloaded_at DESC
            LIMIT 50
            OFFSET :offset;
            """

    else:
        comm = """
            SELECT
                web_link, web_title, web_sub_title,
                file_title,
                volume_id, issue_id,
                source, downloaded_at, success
            FROM download_history
            ORDER BY downloaded_at DESC
            LIMIT 50
            OFFSET :offset;
            """

    return get_db().execute(
        comm,
        {
            'issue_id': issue_id,
            'volume_id': volume_id,
            'offset': offset * 50
        }
    ).fetchalldict()


def delete_download_history() -> None:
    "Delete complete download history"
    LOGGER.info("Deleting download history")
    get_db().execute("DELETE FROM download_history;")
    return
