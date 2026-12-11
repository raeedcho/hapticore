"""Logging setup shared by the main process and every child process.

Nothing here runs on import. The CLI calls :func:`setup_console_logging`
once; :class:`~hapticore.session.manager.SessionManager` attaches the
session's ``main.log`` with :func:`attach_file_handler`; each multiprocessing
child calls :func:`setup_child_logging` at the top of ``run()``.

Handlers write directly (no queue thread) so each line is on disk before the
logging call returns. Logging never stops a session: a log file that cannot
be opened produces a warning on stderr and the process carries on without it.
"""

from __future__ import annotations

import datetime
import logging
import sys
import time
from pathlib import Path

__all__ = [
    "HapticoreFormatter",
    "attach_file_handler",
    "detach_handler",
    "setup_child_logging",
    "setup_console_logging",
]

_FILE_LEVEL = logging.DEBUG
_CONSOLE_LEVEL = logging.INFO
_CONSOLE_MARKER = "_hapticore_console"


class HapticoreFormatter(logging.Formatter):
    """``<UTC ISO time>Z <monotonic s> <LEVEL> <process> <logger>: <message>``."""

    def __init__(self, process_name: str) -> None:
        super().__init__()
        self._process_name = process_name

    def format(self, record: logging.LogRecord) -> str:
        utc = datetime.datetime.fromtimestamp(record.created, datetime.UTC)
        stamp = utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"
        # record.created is wall-clock; the monotonic time is the current
        # value, which equals the record's time to within the formatting delay.
        monotonic = _record_monotonic(record)
        line = (
            f"{stamp} {monotonic:.6f} {record.levelname} "
            f"{self._process_name} {record.name}: {record.getMessage()}"
        )
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            line += "\n" + record.exc_text
        if record.stack_info:
            line += "\n" + self.formatStack(record.stack_info)
        return line


def _record_monotonic(record: logging.LogRecord) -> float:
    """Return the record's ``time.monotonic()`` value in seconds."""
    # Derive from the record's own creation time so it matches the record,
    # not the moment of formatting.
    return time.monotonic() - (time.time() - record.created)


def _set_levels() -> None:
    logging.getLogger().setLevel(logging.WARNING)
    logging.getLogger("hapticore").setLevel(logging.DEBUG)


def _console_handler(process_name: str) -> logging.Handler:
    handler = logging.StreamHandler(sys.stderr)
    handler.setLevel(_CONSOLE_LEVEL)
    handler.setFormatter(HapticoreFormatter(process_name))
    setattr(handler, _CONSOLE_MARKER, True)
    return handler


def setup_console_logging() -> None:
    """Set the levels and add the stderr handler to the root logger, once."""
    _set_levels()
    root = logging.getLogger()
    if any(getattr(h, _CONSOLE_MARKER, False) for h in root.handlers):
        return
    root.addHandler(_console_handler("main"))


def _open_file_handler(log_dir: Path, process_name: str) -> logging.Handler | None:
    path = log_dir / f"{process_name}.log"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    except OSError as exc:
        print(
            f"WARNING: cannot open log file {path}: {exc}; "
            f"continuing without it",
            file=sys.stderr,
        )
        return None
    handler.setLevel(_FILE_LEVEL)
    handler.setFormatter(HapticoreFormatter(process_name))
    return handler


def attach_file_handler(log_dir: Path, process_name: str) -> logging.Handler | None:
    """Attach ``{log_dir}/{process_name}.log`` to the root logger.

    Returns the handler, or ``None`` if the file could not be opened.
    """
    handler = _open_file_handler(log_dir, process_name)
    if handler is not None:
        logging.getLogger().addHandler(handler)
    return handler


def detach_handler(handler: logging.Handler) -> None:
    """Remove *handler* from the root logger and close it."""
    logging.getLogger().removeHandler(handler)
    handler.close()


def setup_child_logging(process_name: str, log_dir: Path | None) -> None:
    """Configure logging at the top of a child process's ``run()``.

    Removes and closes every inherited root handler (fork copies the
    parent's; spawn does not), sets the levels, and adds a stderr handler
    plus, when *log_dir* is given, ``{log_dir}/{process_name}.log``.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    _set_levels()
    root.addHandler(_console_handler(process_name))
    if log_dir is not None:
        attach_file_handler(log_dir, process_name)
