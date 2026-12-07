"""Parent-death watchdog for child processes.

A child process whose parent dies without unwinding (segfault, SIGKILL,
SIGTERM) is orphaned: multiprocessing only terminates daemonic children
from the parent's ``atexit``. :func:`start_parent_watchdog` lets each child
notice the orphaning and shut itself down through its normal path.
"""

from __future__ import annotations

import logging
import multiprocessing
import os
import threading

logger = logging.getLogger(__name__)

_POLL_INTERVAL_S = 0.5


def start_parent_watchdog(shutdown: threading.Event | multiprocessing.synchronize.Event) -> None:
    """Set *shutdown* when this process's parent changes.

    Records ``os.getppid()`` now, then starts a daemon thread that re-reads
    it every 0.5 s. When the value differs from the recorded one, the thread
    logs a warning and sets *shutdown*.

    The comparison is against the ppid recorded at start, not the logical
    parent's pid: under ``forkserver`` the OS parent is the fork server.
    ``multiprocessing.parent_process().is_alive()`` is deliberately not used;
    it watches a pipe that sibling processes forked later also hold open.
    """
    initial_ppid = os.getppid()
    name = multiprocessing.current_process().name

    def _watch() -> None:
        while not shutdown.is_set():
            if os.getppid() != initial_ppid:
                logger.warning(
                    "%s: parent process died (ppid was %d); shutting down",
                    name, initial_ppid,
                )
                shutdown.set()
                return
            shutdown.wait(_POLL_INTERVAL_S)

    threading.Thread(
        target=_watch, name=f"{name}-parent-watchdog", daemon=True,
    ).start()
