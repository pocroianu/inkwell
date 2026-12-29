# -*- coding: utf-8 -*-

"""
Setting up, using and altering the logger
"""

import logging
import logging.config
from io import StringIO
from logging.handlers import RotatingFileHandler
from os.path import exists, isdir, isfile, join
from re import IGNORECASE, compile
from typing import Any, Dict, Mapping, Union

from backend.base.definitions import Constants

REDACTED = '<REDACTED>'

_SENSITIVE_NAMES = (
    r"(?:"
    r"api[-_]?key|api[-_]?token|token|secret|passkey|pass[-_]?phrase|"
    r"passwd|password|pwd|username|email|authkey|auth_salt|rsskey|"
    r"torrent[-_]?pass|cf_clearance|security_hash|cookie"
    r")"
)
"The (end of) names of keys that have a value that should never be logged"

_SENSITIVE_NAME_REGEX = compile(_SENSITIVE_NAMES + r"$", IGNORECASE)

_REDACTIONS = (
    # Credentials in a URL: https://user:pass@host
    (
        compile(r"(\b[a-z][a-z0-9+.-]{0,20}://)[^\s/?#'\"<>]+@", IGNORECASE),
        rf"\1{REDACTED}@"
    ),
    # Authorization: Basic abc, 'Authorization': 'Bearer abc'
    (
        compile(
            r"(authorization['\"]?\s*[:=]\s*(?:b?['\"])?)[^'\"\r\n]+",
            IGNORECASE
        ),
        rf"\1{REDACTED}"
    ),
    # 'password': 'it\'s', "api_key": "abc", password='abc'
    (
        compile(
            rf"({_SENSITIVE_NAMES}(?:\\?['\"])?\s*[:=]\s*b?)"
            r"(?:'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"|\\\"[^\"\\]*\\\")",
            IGNORECASE
        ),
        rf"\1'{REDACTED}'"
    ),
    # ?apikey=a%20b&, X-Api-Key: abc, and URL-encoded ones: apikey%3Dabc%26
    (
        compile(
            rf"({_SENSITIVE_NAMES}(?:=|:\s?))(?!['\"\s])[^&\s'\"<>,;)}}\]]+",
            IGNORECASE
        ),
        rf"\1{REDACTED}"
    ),
    (
        compile(
            rf"({_SENSITIVE_NAMES}%3D)(?:(?!%26)[^&\s'\"<>])+",
            IGNORECASE
        ),
        rf"\1{REDACTED}"
    ),
    # Newznab download links use 'r' for the API key
    (
        compile(r"([?&]r=)\w{16,}", IGNORECASE),
        rf"\1{REDACTED}"
    ),
    # Tracker URLs with the passkey in the path
    (
        compile(r"(/|%2F)\w{20,}(?=(?:/|%2F)announce)", IGNORECASE),
        rf"\1{REDACTED}"
    )
)


def is_sensitive_key(key: str) -> bool:
    """Whether the value of a key with the given name should never be logged.

    Args:
        key (str): The name of the key.

    Returns:
        bool: Whether the value is sensitive.
    """
    return _SENSITIVE_NAME_REGEX.search(key) is not None


def mask_sensitive_values(data: Mapping[str, Any]) -> Dict[str, Any]:
    """Get a copy of the mapping where the values of sensitive keys are
    replaced, such that it can be logged.

    Args:
        data (Mapping[str, Any]): The mapping to copy.

    Returns:
        Dict[str, Any]: The copy, without sensitive values.
    """
    return {
        k: REDACTED if v and is_sensitive_key(k) else v
        for k, v in data.items()
    }


def redact(text: str) -> str:
    """Remove credentials from text.

    Args:
        text (str): The text that could contain credentials.

    Returns:
        str: The text without the credentials.
    """
    for regex, replacement in _REDACTIONS:
        text = regex.sub(replacement, text)
    return text


class UpToInfoFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno <= logging.INFO


class RedactionFormatter(logging.Formatter):
    def formatMessage(self, record: logging.LogRecord) -> str:
        # Names from files and feeds shouldn't be able to fake a log line
        record.message = record.message.replace(
            '\r', '\\r'
        ).replace('\n', '\\n')
        return super().formatMessage(record)

    def format(self, record: logging.LogRecord) -> Any:
        return redact(super().format(record))


class ErrorColorFormatter(RedactionFormatter):
    def format(self, record: logging.LogRecord) -> Any:
        result = super().format(record)
        return f"\033[1;31:40m{result}\033[0m"


class MPRotatingFileHandler(RotatingFileHandler):
    def __init__(self,
        filename,
        mode="a",
        maxBytes=0,
        backupCount=0,
        encoding=None,
        delay=False,
        do_rollover=True
    ) -> None:
        self.do_rollover = do_rollover
        return super().__init__(
            filename, mode, maxBytes, backupCount, encoding, delay
        )

    def shouldRollover(self, record: logging.LogRecord) -> int:
        if not self.do_rollover:
            return 0
        return super().shouldRollover(record)


LOGGER = logging.getLogger(Constants.LOGGER_NAME)
LOGGING_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {
            "()": RedactionFormatter,
            "format": "[%(asctime)s][%(levelname)s] %(message)s",
            "datefmt": "%H:%M:%S"
        },
        "simple_red": {
            "()": ErrorColorFormatter,
            "format": "[%(asctime)s][%(levelname)s] %(message)s",
            "datefmt": "%H:%M:%S"
        },
        "detailed": {
            "()": RedactionFormatter,
            "format": "%(asctime)s | %(processName)s | %(threadName)s | %(filename)sL%(lineno)s | %(levelname)s | %(message)s",
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
        }
    },
    "filters": {
        "up_to_info": {
            "()": UpToInfoFilter
        }
    },
    "handlers": {
        "console_error": {
            "class": "logging.StreamHandler",
            "level": "WARNING",
            "formatter": "simple_red",
            "stream": "ext://sys.stderr"
        },
        "console": {
            "class": "logging.StreamHandler",
            "level": "DEBUG",
            "formatter": "simple",
            "filters": ["up_to_info"],
            "stream": "ext://sys.stdout"
        },
        "file": {
            "()": MPRotatingFileHandler,
            "level": "DEBUG",
            "formatter": "detailed",
            "filename": "",
            "maxBytes": 1_000_000,
            "backupCount": 1,
            "do_rollover": True
        }
    },
    "loggers": {
        Constants.LOGGER_NAME: {}
    },
    "root": {
        "level": "INFO",
        "handlers": [
            "console",
            "console_error",
            "file"
        ]
    }
}


def setup_logging(
    log_folder: Union[str, None],
    log_file: Union[str, None],
    log_level: Union[int, None] = None,
    do_rollover: bool = True
) -> None:
    """Setup the basic config of the logging module.

    Args:
        log_folder (Union[str, None]): The folder to put the log file in.
            If `None`, the log file will be in the same folder as the
            application folder. It will be created if it doesn't exist yet.

        log_file (Union[str, None]): The filename of the log file.
            If `None`, the default filename will be used.  It will be created if
            it doesn't exist yet.

        log_level (Union[int, None], optional): The log level to set the logger
            to. If `None`, the default level will be used.
            Defaults to None.

        do_rollover (bool, optional): Whether to allow the log file to rollover
            when it reaches the maximum size.
            Defaults to True.

    Raises:
        ValueError: The given log folder is not a folder, or the given log file
            is not a file.
    """
    from backend.base.files import create_folder, folder_path

    if log_folder:
        if exists(log_folder) and not isdir(log_folder):
            raise ValueError("Logging folder is not a folder")

        create_folder(log_folder)

    if log_file:
        if exists(log_file) and not isfile(log_file):
            raise ValueError("Logging file is not a file")
    else:
        log_file = Constants.LOGGER_FILENAME

    if log_folder is None:
        LOGGING_CONFIG["handlers"]["file"]["filename"] = folder_path(log_file)
    else:
        LOGGING_CONFIG["handlers"]["file"]["filename"] = join(
            log_folder,
            log_file
        )

    LOGGING_CONFIG["handlers"]["file"]["do_rollover"] = do_rollover

    logging.config.dictConfig(LOGGING_CONFIG)

    # Log uncaught exceptions using the logger instead of printing to stderr.
    # Logger goes to stderr anyway, so still visible in console but also logs
    # to file, so that downloaded log file also contains any exceptions.
    import sys
    import threading
    from traceback import format_exception

    def log_uncaught_exceptions(e_type, value, tb):
        LOGGER.error(
            "UNCAUGHT EXCEPTION:\n" +
            ''.join(format_exception(e_type, value, tb))
        )
        return

    def log_uncaught_threading_exceptions(args):
        LOGGER.exception(
            f"UNCAUGHT EXCEPTION IN THREAD: {args.exc_value}"
        )
        return

    sys.excepthook = log_uncaught_exceptions
    threading.excepthook = log_uncaught_threading_exceptions

    if log_level is not None:
        set_log_level(log_level)

    logging.getLogger("magnet2torrent").setLevel(logging.WARNING)

    return


def get_log_filepath() -> str:
    """Get the filepath to the log file.

    Returns:
        str: The filepath.
    """
    return LOGGING_CONFIG["handlers"]["file"]["filename"]


def get_log_file_contents() -> StringIO:
    """Get all the logs from the log file(s).

    Raises:
        FileNotFound: The log file does not exist.

    Returns:
        StringIO: The contents of the log file(s).
    """
    from backend.base.custom_exceptions import FileNotFound

    file = get_log_filepath()
    if not exists(file):
        raise FileNotFound(file)

    sio = StringIO()
    for ext in ('.1', ''):
        lf = file + ext
        if not exists(lf):
            continue
        with open(lf, 'r', errors='replace') as f:
            sio.writelines(redact(line) for line in f)

    return sio


def set_log_level(
    level: Union[int, str]
) -> None:
    """Change the logging level.

    Args:
        level (Union[int, str]): The level to set the logging to.
            Should be a logging level, like `logging.INFO` or `"DEBUG"`.
    """
    if isinstance(level, str):
        level = logging._nameToLevel[level.upper()]

    root_logger = logging.getLogger()
    if root_logger.level == level:
        return

    LOGGER.debug(f'Setting logging level: {level}')
    root_logger.setLevel(level)

    return
