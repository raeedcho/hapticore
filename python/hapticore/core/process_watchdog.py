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


def _pid_exists(pid: int) -> bool:
    """Return True if a process with *pid* exists."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def start_parent_watchdog(shutdown: threading.Event | multiprocessing.synchronize.Event) -> None:
    """Set *shutdown* when this process's parent dies.

    Records ``os.getppid()`` now, then starts a daemon thread that re-reads
    it every 0.5 s. When the value differs from the recorded one, the thread
    logs a warning and sets *shutdown*.

    Two cases are handled at start:

    * The logical parent (``multiprocessing.parent_process()``) is already
      gone: the parent died during interpreter startup, so the recorded ppid
      is the reaper's and would never change. If the ppid differs from the
      logical parent's pid and that pid no longer exists, *shutdown* is set
      immediately.
    * The ppid differs from the logical parent's pid but the parent is
      alive: a fork server sits in between (``forkserver``). The watch is
      then against the ppid recorded at start.

    In the main process ``parent_process()`` is ``None`` and only the ppid
    watch applies. ``parent_process().is_alive()`` is deliberately not used;
    it watches a pipe that sibling processes forked later also hold open.
    """
    initial_ppid = os.getppid()
    name = multiprocessing.current_process().name

    logical_parent = multiprocessing.parent_process()
    if (
        logical_parent is not None
        and logical_parent.pid is not None
        and logical_parent.pid != initial_ppid
        and not _pid_exists(logical_parent.pid)
    ):
        logger.warning(
            "%s: parent process %d already gone at start; shutting down",
            name, logical_parent.pid,
        )
        shutdown.set()
        return

    # Sleep on a private threading.Event, never on *shutdown*. A child that
    # exits while this daemon thread is parked in ``shutdown.wait()`` leaves
    # a dead sleeper on the shared multiprocessing Event, and the parent's
    # next ``shutdown.set()`` then blocks forever waiting for it to wake.
    pause = threading.Event()

    def _watch() -> None:
        while not shutdown.is_set():
            if os.getppid() != initial_ppid:
                logger.warning(
                    "%s: parent process died (ppid was %d); shutting down",
                    name, initial_ppid,
                )
                shutdown.set()
                return
            pause.wait(_POLL_INTERVAL_S)

    threading.Thread(
        target=_watch, name=f"{name}-parent-watchdog", daemon=True,
    ).start()
