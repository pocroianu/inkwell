# -*- coding: utf-8 -*-

"""
Setting up, running and shutting down the webserver.
Also handling startup types and the websocket.
"""

from __future__ import annotations

import select
from copy import copy
from json import dumps, loads
from multiprocessing import Pipe
from os import name as os_name, read, set_blocking, urandom, write
from threading import BoundedSemaphore, Thread, Timer
from time import monotonic, sleep
from typing import (TYPE_CHECKING, Any, Callable, Dict, Iterable, Iterator,
                    List, Mapping, Type, TypeVar, Union)
from urllib.parse import parse_qs

from flask import Flask, Response, render_template, request
from flask.json.provider import DefaultJSONProvider
from flask_socketio import SocketIO
from socketio import PubSubManager, Server as SocketIOServer
from waitress.channel import HTTPChannel
from waitress.parser import HTTPRequestParser
from waitress.server import TcpWSGIServer, create_server
from waitress.task import ThreadedTaskDispatcher as TTD
from werkzeug.middleware.dispatcher import DispatcherMiddleware

from backend.base.custom_exceptions import (ApiKeyInvalid, BadRequest,
                                            InternalError, MethodNotAllowed,
                                            NotFound, PasswordInvalid,
                                            RequestTooLarge)
from backend.base.definitions import (Constants, KapowarrException, StartType,
                                      StartTypeHandler, WebSocketEvent,
                                      WebSocketEventType)
from backend.base.files import folder_path
from backend.base.helpers import Singleton, return_api
from backend.base.logging import LOGGER, setup_logging
from backend.base.security import (get_client_ip, get_security_headers,
                                   is_origin_allowed)
from backend.internals.db import (DBConnectionManager, close_db,
                                  set_db_location,
                                  setup_db_adapters_and_converters)
from backend.internals.db_backup_import import revert_db_import
from backend.internals.settings import Settings

if TYPE_CHECKING:
    from _typeshed.wsgi import StartResponse, WSGIApplication
    from flask.ctx import AppContext

    from backend.base.definitions import Download, Task


# region Thread Manager
class ThreadedTaskDispatcher(TTD):
    def __init__(self) -> None:
        super().__init__()

        # The DB connection should be closed when the thread is ending, but
        # right before it actually has. Waitress will consider a thread closed
        # once it's not in the self.threads set anymore, regardless of whether
        # the thread has actually ended/joined, so anything we do after that
        # could be cut short by the main thread ending. So we need to close
        # the DB connection before the thread is discarded from the set.
        class TDDSet(set):
            def discard(self, element: Any) -> None:
                DBConnectionManager.close_connection_of_thread()
                return super().discard(element)

        self.threads = TDDSet()
        return

    def shutdown(self, cancel_pending: bool = True, timeout: int = 5) -> bool:
        print()
        LOGGER.info('Shutting down Inkwell')

        WebSocket().disconnect_all()

        result = super().shutdown(cancel_pending, timeout)
        return result


class RequestParser(HTTPRequestParser):
    """
    Waitress stores the complete body of a request before we see any of it. So
    refuse large bodies of clients that aren't logged in based on the headers.
    """

    def parse_header(self, header_plus: bytes) -> None:
        super().parse_header(header_plus)
        limit = Constants.MAX_UNAUTHENTICATED_REQUEST_SIZE
        if (
            (self.chunked or self.content_length > limit)
            and not Server().is_authenticated(
                self.headers.get('X_API_KEY'), self.query
            )
        ):
            self.adj = copy(self.adj)
            self.adj.max_request_body_size = limit + 1
        return


class RequestChannel(HTTPChannel):
    parser_class = RequestParser


# region Server
class Server(metaclass=Singleton):
    url_base = ''

    def __init__(self) -> None:
        self.__start_type = None
        self.app = self._create_app()
        return

    def _create_app(self) -> Flask:
        """Creates a flask app instance that can be used to start a web server.

        Returns:
            Flask: The instance.
        """
        from frontend.api import api
        from frontend.ui import ui

        # Setup webserver
        app = Flask(
            __name__,
            template_folder=folder_path('frontend', 'templates'),
            static_folder=folder_path('frontend', 'static'),
            static_url_path='/static'
        )
        app.config['SECRET_KEY'] = urandom(32)
        app.config['MAX_CONTENT_LENGTH'] = Constants.MAX_REQUEST_SIZE

        json_provider = DefaultJSONProvider(app)
        json_provider.sort_keys = False
        json_provider.compact = False
        app.json = json_provider

        # Add error handlers
        @app.errorhandler(400)
        def bad_request(e):
            return return_api(**BadRequest().api_response)

        @app.errorhandler(404)
        def not_found(e):
            if request.path.startswith(Constants.API_PREFIX):
                return return_api(**NotFound().api_response)
            return render_template('page_not_found.html')

        @app.errorhandler(405)
        def method_not_allowed(e):
            return return_api(**MethodNotAllowed().api_response)

        @app.errorhandler(413)
        def request_too_large(e):
            return return_api(**RequestTooLarge().api_response)

        @app.errorhandler(500)
        def internal_error(e):
            return return_api(**InternalError().api_response)

        @app.errorhandler(KapowarrException)
        def inkwell_exception(e: KapowarrException):
            if isinstance(e, (ApiKeyInvalid, PasswordInvalid)):
                LOGGER.warning(
                    'Unauthorised request from %s',
                    get_client_ip(request.environ)
                )

            return return_api(**e.api_response)

        @app.after_request
        def add_security_headers(response: Response) -> Response:
            for key, value in get_security_headers().items():
                response.headers.setdefault(key, value)
            if response.is_json:
                # Responses can contain credentials
                response.headers.setdefault('Cache-Control', 'no-store')
            return response

        # Add endpoints
        app.register_blueprint(ui)
        app.register_blueprint(api, url_prefix=Constants.API_PREFIX)

        # Setup db handling
        app.teardown_appcontext(close_db)

        # Setup websocket
        ws = WebSocket()
        ws.init_app(
            app,
            path=f'{Constants.API_PREFIX}/socket.io',
            cors_allowed_origins=is_origin_allowed,
            cors_credentials=False,
            async_mode='threading',
            # Waitress doesn't support websockets
            transports=['polling'],
            client_manager=MPWebSocketQueue(EventPipe(), write_only=False)
        )
        # Needs to run before anything is able to emit an event
        ws.start_listener()
        app.wsgi_app = self._guard_websocket(app.wsgi_app) # type: ignore

        @ws.on('connect')
        def auth_ws(auth_payload: Any) -> bool:
            if not (
                isinstance(auth_payload, dict)
                and Settings().is_api_key_valid(auth_payload.get('api_key'))
            ):
                LOGGER.warning(
                    'Unauthorised request from %s',
                    get_client_ip(request.environ)
                )
                return False

            return True

        return app

    def is_authenticated(
        self,
        header: Union[str, None],
        query_string: str
    ) -> bool:
        """Whether a request has a valid API key, for when it's not handled by
        Flask (yet).

        Args:
            header (Union[str, None]): The value of the `X-Api-Key` header.
            query_string (str): The query string of the URL.

        Returns:
            bool: Whether the API key is valid.
        """
        api_key = header or parse_qs(query_string).get('api_key', [None])[0]
        if not api_key:
            return False
        with self.app.app_context():
            return Settings().is_api_key_valid(api_key)

    def _guard_websocket(self, wsgi_app: WSGIApplication) -> WSGIApplication:
        """Every client of the websocket keeps a thread of the webserver
        occupied, waiting for the next event. So only let clients through that
        are logged in, and not more than there are threads for.

        Args:
            wsgi_app (WSGIApplication): The app that includes the websocket.

        Returns:
            WSGIApplication: The app that should be used instead.
        """
        poll_slots = BoundedSemaphore(Constants.WS_MAX_CLIENTS)

        def refuse(
            code: int, error: str,
            environ: Dict[str, Any], start_response: StartResponse
        ) -> Iterable[bytes]:
            return Response(
                dumps({'error': error, 'result': {}}),
                status=code,
                headers=get_security_headers(),
                mimetype='application/json'
            )(environ, start_response)

        def guard(
            environ: Dict[str, Any], start_response: StartResponse
        ) -> Iterable[bytes]:
            if (
                not environ.get('PATH_INFO', '').startswith(
                    f'{Constants.API_PREFIX}/socket.io'
                )
                # Preflight request, which can't have the key
                or environ['REQUEST_METHOD'] == 'OPTIONS'
            ):
                return wsgi_app(environ, start_response)

            query_string = environ.get('QUERY_STRING', '')
            if not self.is_authenticated(
                environ.get('HTTP_X_API_KEY'), query_string
            ):
                LOGGER.warning(
                    'Unauthorised request from %s', get_client_ip(environ)
                )
                return refuse(401, 'ApiKeyInvalid', environ, start_response)

            if environ['REQUEST_METHOD'] != 'GET':
                return wsgi_app(environ, start_response)

            if (
                'sid' not in parse_qs(query_string)
                and WebSocket().client_count >= Constants.WS_MAX_CLIENTS
            ) or not poll_slots.acquire(blocking=False):
                # The client tries again after a few seconds
                LOGGER.debug('Refusing websocket client: too many clients')
                return refuse(503, 'TooManyClients', environ, start_response)

            try:
                # The waiting happens in here, not when iterating the result
                return wsgi_app(environ, start_response)
            finally:
                poll_slots.release()

        return guard

    def run(
        self,
        host: str,
        port: int,
        url_base: str
    ) -> Union[StartType, None]:
        """Start the webserver.

        Args:
            host (str): IP address to bind to, or `0.0.0.0` for all.
            port (int): The port to listen on.
            url_base (str): The url prefix/base to host the endpoints on, or
                an empty string for no prefix.

        Returns:
            Union[StartType, None]: `None` on shutdown, `StartType` on restart.
        """
        self.app.config["APPLICATION_ROOT"] = url_base
        self.app.wsgi_app = DispatcherMiddleware( # type: ignore
            Flask(__name__),
            {url_base: self.app.wsgi_app}
        )
        self.__class__.url_base = url_base

        dispatcher = ThreadedTaskDispatcher()
        dispatcher.set_thread_count(Constants.HOSTING_THREADS)

        TcpWSGIServer.channel_class = RequestChannel
        self.server = create_server(
            self.app,
            _dispatcher=dispatcher,
            host=host,
            port=port,
            threads=Constants.HOSTING_THREADS,
            connection_limit=Constants.HOSTING_CONNECTION_LIMIT,
            asyncore_use_poll=hasattr(select, 'poll'),
            # Waitress refuses from this size on
            max_request_body_size=Constants.MAX_REQUEST_SIZE + 1,
            # We only use these headers after checking the IP address
            clear_untrusted_proxy_headers=False,
            ident=None
        )

        LOGGER.info(f'Inkwell running on http://{host}:{port}{self.url_base}')
        # Start Waitress
        self.server.run()

        return self.__start_type

    def __trigger_server_shutdown(self) -> None:
        """Shutdown waitress server. Intended to be run in a thread."""
        if not hasattr(self, 'server'):
            return

        self.server.task_dispatcher.shutdown()
        self.server.close()
        self.server._map.clear() # type: ignore
        return

    def shutdown(self) -> None:
        """
        Stop the waitress server. Starts a thread that will trigger the server
        shutdown after one second.
        """
        self.get_db_timer_thread(
            interval=1.0,
            target=self.__trigger_server_shutdown,
            name="InternalStateHandler"
        ).start()
        return

    def restart(
        self,
        start_type: StartType = StartType.RESTART
    ) -> None:
        """Same as `self.shutdown()`, but restart instead of shutting down.

        Args:
            start_type (StartType, optional): Why Inkwell should restart.
                Defaults to StartType.RESTART.
        """
        self.__start_type = start_type
        self.shutdown()
        return

    def get_db_thread(
        self,
        target: Callable,
        name: str,
        args: Iterable[Any] = (),
        kwargs: Mapping[str, Any] = {}
    ) -> Thread:
        """Create a thread that runs under Flask app context.

        Args:
            target (Callable): The function to run in the thread.

            name (str): The name of the thread.

            args (Iterable[Any], optional): The arguments to pass to the function.
                Defaults to ().

            kwargs (Mapping[str, Any], optional): The keyword arguments to pass
                to the function.
                Defaults to {}.

        Returns:
            Thread: The Thread instance.
        """
        def db_thread(*args, **kwargs) -> None:
            with self.app.app_context():
                target(*args, **kwargs)
            return

        t = Thread(
            target=db_thread,
            name=name,
            args=args,
            kwargs=kwargs
        )
        return t

    def get_db_timer_thread(
        self,
        interval: float,
        target: Callable,
        name: Union[str, None] = None,
        args: Iterable[Any] = (),
        kwargs: Mapping[str, Any] = {}
    ) -> Timer:
        """Create a timer thread that runs under Flask app context.

        Args:
            interval (float): The time to wait before running the target.

            target (Callable): The function to run in the thread.

            name (Union[str, None], optional): The name of the thread.
                Defaults to None.

            args (Iterable[Any], optional): The arguments to pass to the function.
                Defaults to ().

            kwargs (Mapping[str, Any], optional): The keyword arguments to pass
                to the function.
                Defaults to {}.

        Returns:
            Timer: The timer thread instance.
        """
        def db_thread(*args, **kwargs) -> None:
            with self.app.app_context():
                target(*args, **kwargs)
            return

        t = Timer(
            interval=interval,
            function=db_thread,
            args=args,
            kwargs=kwargs
        )
        if name:
            t.name = name
        return t


# region Websocket
class EventPipe:
    """
    A queue to send websocket events from sub-processes to the main process.
    Putting something on the queue never blocks for long: when the pipe stays
    full, the event is dropped.

    Every event is one line of JSON. Lines are written atomically, so multiple
    processes can write without needing a lock (which would be held forever if
    a process is killed at the wrong moment).
    """

    def __init__(self) -> None:
        self._reader, self._writer = Pipe(duplex=False)
        if os_name != 'nt':
            set_blocking(self._writer.fileno(), False)
        return

    def put(
        self,
        data: Dict[str, Any],
        timeout: float = Constants.WS_PUT_TIMEOUT
    ) -> bool:
        """Put data on the queue.

        Args:
            data (Dict[str, Any]): The data. Needs to be JSON serialisable.
            timeout (float, optional): The amount of seconds to wait for space
                if the queue is full.
                Defaults to Constants.WS_PUT_TIMEOUT.

        Returns:
            bool: Whether the data is on the queue. Otherwise, it's dropped.
        """
        line = dumps(data).encode() + b'\n'
        if os_name == 'nt':
            self._writer.send_bytes(line)
            return True

        if len(line) > select.PIPE_BUF:
            # Not possible to write atomically
            return False

        fd = self._writer.fileno()
        deadline = monotonic() + timeout
        while True:
            try:
                write(fd, line)
                return True

            except BlockingIOError:
                if monotonic() >= deadline:
                    return False
                sleep(0.01)

    def listen(self) -> Iterator[Dict[str, Any]]:
        """Get the data that is put on the queue. Waits for new data.

        Yields:
            Iterator[Dict[str, Any]]: The data. Invalid data is skipped.
        """
        buffer = b''
        while True:
            if os_name == 'nt':
                buffer += self._reader.recv_bytes()
            else:
                buffer += read(self._reader.fileno(), 65536)

            *lines, buffer = buffer.split(b'\n')
            for line in lines:
                try:
                    data = loads(line)
                except ValueError:
                    LOGGER.debug("Skipping invalid websocket event")
                    continue
                if isinstance(data, dict):
                    yield data


class MPWebSocketQueue(PubSubManager):
    """
    The main process sends events directly to the clients. Sub-processes send
    them to the main process using the queue.
    """
    name = 'mp_queue'

    def __init__(
        self,
        queue: EventPipe,
        write_only: bool = False,
        channel='flask-socketio',
        logger=None
    ) -> None:
        super().__init__(channel, write_only, logger)
        self.queue = queue
        self.thread: Union[Thread, None] = None
        return

    def initialize(self):
        if self.thread is not None:
            # There should only be one listener
            return

        super().initialize()
        if not self.write_only:
            self.thread.name = "WebSocketQueueThread"
        return

    def _publish(self, data: Dict[str, Any]):
        # Only the main process listens to the queue, so it
        # doesn't have to publish anything.
        if self.write_only:
            self.queue.put(data)
        return

    def _listen(self):
        # The thread of PubSubManager catches exceptions in the handling of a
        # message, and calls this again if reading fails.
        return self.queue.listen()


class WebSocket(SocketIO, metaclass=Singleton):
    server_options: dict
    server: SocketIOServer

    @property
    def client_manager(self) -> MPWebSocketQueue:
        return self.server_options['client_manager']

    def start_listener(self) -> None:
        """
        Start the thread that forwards the events of sub-processes to the
        clients. By default, that would only happen once a client connects.
        """
        self.server.manager_initialized = True
        self.client_manager.initialize()
        return

    @property
    def client_count(self) -> int:
        "The amount of clients that are connected"
        return sum(
            not client.closed
            for client in list(self.server.eio.sockets.values())
        )

    def disconnect_all(self) -> None:
        """Disconnect all clients. They could try to connect again, for which
        they need a valid API key."""
        for client in list(self.server.eio.sockets.values()):
            if client.closed:
                continue
            try:
                # Don't wait until the client received everything, because
                # there might be nobody there anymore
                client.close(wait=False)
            except Exception:
                LOGGER.debug('Failed to disconnect client: ', exc_info=True)
        return

    def emit(self, event: WebSocketEvent) -> None: # type: ignore
        """Emit an event. Never raises an exception and never blocks for long,
        because updating the web-UI should not influence what is being done.

        Args:
            event (WebSocketEvent): The event to emit.
        """
        cm = self.client_manager

        try:
            if not cm.write_only:
                super().emit(
                    event.get_type().value,
                    event.get_body()
                )

            else:
                cm._publish({
                    'method': 'emit',
                    'event': event.get_type().value,
                    'data': event.get_body(),
                    'namespace': '/',
                    'host_id': cm.host_id
                })

        except Exception:
            LOGGER.exception(
                "Failed to emit websocket event %s: ", event.get_type().value
            )

        return


# region Websocket Events
class AddedToQueueEvent(WebSocketEvent):
    "A download has been added to the queue"

    def __init__(self, download: Download) -> None:
        """Create the event.

        Args:
            download (Download): The download that has been added.
        """
        self.download = download
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.QUEUE_ADDED

    def get_body(self) -> Dict[str, Any]:
        return self.download.as_dict()


class QueueStatusEvent(WebSocketEvent):
    "The status of a download has changed (progress, speed, state, etc.)"

    def __init__(self, download: Download) -> None:
        """Create the event.

        Args:
            download (Download): The download for which the status
                should be shared.
        """
        self.download = download
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.QUEUE_STATUS

    def get_body(self) -> Dict[str, Any]:
        return {
            "id": self.download.id,
            "status": self.download.state.value,
            "size": self.download.size,
            "speed": self.download.speed,
            "progress": self.download.progress
        }


class RemovedFromQueueEvent(WebSocketEvent):
    """
    A download has been removed from the queue because it has finished or
    has been cancelled
    """

    def __init__(self, download: Download) -> None:
        """Create the event.

        Args:
            download (Download): The download that has been finished or cancelled.
        """
        self.download = download
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.QUEUE_ENDED

    def get_body(self) -> Dict[str, Any]:
        return {
            "id": self.download.id
        }


class TaskAddedEvent(WebSocketEvent):
    "A task has been added to the queue"

    def __init__(self, task: Task) -> None:
        """Create the event.

        Args:
            task (Task): The task that has been added.
        """
        self.task = task
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.TASK_ADDED

    def get_body(self) -> Dict[str, Any]:
        return {
            "action": self.task.action,
            "volume_id": self.task.volume_id,
            "issue_id": self.task.issue_id
        }


class TaskStatusEvent(WebSocketEvent):
    "Update on the status of the currently running task"

    def __init__(self, message: str) -> None:
        """Create the event.

        Args:
            message (str): The message representing the status of the task.
        """
        self.message = message
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.TASK_STATUS

    def get_body(self) -> Dict[str, Any]:
        return {
            "message": self.message
        }


class TaskEndedEvent(WebSocketEvent):
    """
    A task has been removed from the queue because it has finished or
    has been cancelled
    """

    def __init__(self, task: Task) -> None:
        """Create the event.

        Args:
            task (Task): The task that has been finished or cancelled.
        """
        self.task = task
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.TASK_ENDED

    def get_body(self) -> Dict[str, Any]:
        return {
            "action": self.task.action,
            "volume_id": self.task.volume_id,
            "issue_id": self.task.issue_id
        }


class MassEditorStatusEvent(WebSocketEvent):
    "Update on the Mass Editor progress"

    def __init__(
        self,
        identifier: str,
        current_item: int,
        total_items: int
    ) -> None:
        """Create the event.

        Args:
            identifier (str): The identifier of the job.
            current_item (int): The item number currently being worked on.
            total_items (int): The total number of items that will be worked on.
        """
        self.identifier = identifier
        self.current_item = current_item
        self.total_items = total_items
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.MASS_EDITOR_STATUS

    def get_body(self) -> Dict[str, Any]:
        return {
            "identifier": self.identifier,
            "current_item": self.current_item,
            "total_items": self.total_items
        }


class DownloadedStatusEvent(WebSocketEvent):
    "A change in what issues are marked as downloaded or not for a volume"

    def __init__(
        self,
        volume_id: int,
        not_downloaded_issues: List[int] = [],
        downloaded_issues: List[int] = []
    ) -> None:
        """Create the event.

        Args:
            volume_id (int): The ID of the volume.

            not_downloaded_issues (List[int], optional): The issue IDs that were
                previously downloaded, but aren't anymore.
                Defaults to [].

            downloaded_issues (List[int], optional): The issue IDs that were
                previously not downloaded, but now are.
                Defaults to [].
        """
        self.volume_id = volume_id
        self.not_downloaded_issues = not_downloaded_issues
        self.downloaded_issues = downloaded_issues
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.DOWNLOADED_STATUS

    def get_body(self) -> Dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "not_downloaded_issues": self.not_downloaded_issues,
            "downloaded_issues": self.downloaded_issues
        }


class StatusCountEvent(WebSocketEvent):
    "The number of active status issues has changed"

    def __init__(self, count: int) -> None:
        """Create the event.

        Args:
            count (int): The total number of active status types.
        """
        self.count = count
        return

    def get_type(self) -> WebSocketEventType:
        return WebSocketEventType.STATUS_COUNT

    def get_body(self) -> Dict[str, Any]:
        return {
            "count": self.count
        }


# region StartType Handling
StartTypeHandlerType = TypeVar("StartTypeHandlerType", bound=StartTypeHandler)


class StartTypeHandlers:
    handlers: dict[StartType, StartTypeHandler] = {}
    timeout_thread: Union[Timer, None] = None
    running_handler: Union[StartType, None] = None

    @classmethod
    def register_handler(cls, start_type: StartType):
        """Register a handler for a certain start type.

        ```
        @StartTypeHandlers.register_handler(example_type)
        class ExampleHandler(StartTypeHandler):
            ...
        ```

        Args:
            start_type (StartType): The start type that the handler is for.

        Raises:
            RuntimeError: A start type handler with the given start type is
                already registered.
        """
        def wrapper(
            handler_class: Type[StartTypeHandlerType]
        ) -> Type[StartTypeHandlerType]:
            if start_type in cls.handlers:
                raise RuntimeError(
                    f"Start type handler with start type {start_type.name} "
                    "registered multiple times"
                )
            cls.handlers[start_type] = handler_class()
            return handler_class
        return wrapper

    @staticmethod
    def _on_timeout_wrapper(
        handler_description: str,
        on_timeout: Callable[[], None],
        restart_on_timeout: bool
    ) -> None:
        LOGGER.info(
            "Timer for %s expired",
            handler_description
        )
        on_timeout()
        if restart_on_timeout:
            Server().restart()
        return

    @classmethod
    def start_timer(cls, start_type: StartType) -> None:
        """Start the timer for a start type.

        Args:
            start_type (StartType): The start type to start the timer for.
        """
        if start_type not in cls.handlers:
            return

        if cls.timeout_thread and cls.timeout_thread.is_alive():
            cls.timeout_thread.cancel()

        handler = cls.handlers[start_type]
        cls.running_handler = start_type
        cls.timeout_thread = Server().get_db_timer_thread(
            interval=handler.timeout,
            target=cls._on_timeout_wrapper,
            name=f"StartTypeHandler.{start_type.name}",
            args=(
                handler.description,
                handler.on_timeout,
                handler.restart_on_timeout
            )
        )
        cls.timeout_thread.start()
        LOGGER.info(
            "Starting timer for %s (%d seconds)",
            handler.description, handler.timeout
        )
        return

    @classmethod
    def diffuse_timer(cls, start_type: StartType) -> None:
        """Stop/Diffuse the timer for a start type.

        Args:
            start_type (StartType): The start type to stop the timer for.
        """
        if cls.running_handler != start_type:
            return

        timeout_thread = cls.timeout_thread
        if not (timeout_thread and timeout_thread.is_alive()):
            return

        timeout_thread.cancel()
        cls.timeout_thread = None

        handler = cls.handlers[start_type]
        LOGGER.info(
            "Timer for %s diffused",
            handler.description
        )
        cls.running_handler = None
        handler.on_diffuse()
        return


@StartTypeHandlers.register_handler(StartType.RESTART_HOSTING_CHANGES)
class HostingChangesHandler(StartTypeHandler):
    description = "hosting changes"
    timeout = Constants.HOSTING_REVERT_TIME
    restart_on_timeout = True

    def on_timeout(self) -> None:
        Settings().restore_hosting_settings()
        return

    def on_diffuse(self) -> None:
        return


@StartTypeHandlers.register_handler(StartType.RESTART_DB_CHANGES)
class DatabaseChangesHandler(StartTypeHandler):
    description = "database import"
    timeout = Constants.DB_REVERT_TIME
    restart_on_timeout = True

    def on_timeout(self) -> None:
        revert_db_import(swap=True)
        return

    def on_diffuse(self) -> None:
        revert_db_import(swap=False)
        return


# region Subprocess Handling
def setup_process(
    log_level: int,
    log_folder: Union[str, None],
    log_file: Union[str, None],
    db_folder: Union[str, None],
    ws_queue: EventPipe
) -> Callable[[], AppContext]:
    setup_logging(log_folder, log_file, log_level, do_rollover=False)
    set_db_location(db_folder)
    setup_db_adapters_and_converters()

    WebSocket(client_manager=MPWebSocketQueue(ws_queue, write_only=True))

    app = Flask(__name__)
    app.teardown_appcontext(close_db)
    return app.app_context
