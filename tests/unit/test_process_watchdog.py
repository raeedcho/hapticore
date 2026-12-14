"""Unit tests for start_parent_watchdog."""

from __future__ import annotations

import multiprocessing
import threading
import time
import types
from typing import Any
from unittest.mock import patch

from hapticore.core import process_watchdog
from hapticore.core.process_watchdog import start_parent_watchdog


def test_sets_event_after_ppid_changes_and_not_before() -> None:
    shutdown = threading.Event()
    ppid = [1000]
    with (
        patch.object(process_watchdog, "_POLL_INTERVAL_S", 0.01),
        patch.object(process_watchdog.os, "getppid", side_effect=lambda: ppid[0]),
    ):
        start_parent_watchdog(shutdown)
        # Unchanged ppid: event must stay clear across several polls.
        assert not shutdown.wait(0.2)
        ppid[0] = 1
        assert shutdown.wait(5.0)


def test_sets_event_when_logical_parent_already_gone_at_start() -> None:
    """Parent died before the watchdog started: ppid is already the reaper."""
    shutdown = threading.Event()
    parent = types.SimpleNamespace(pid=4242)
    with (
        patch.object(process_watchdog, "_POLL_INTERVAL_S", 0.01),
        patch.object(process_watchdog.os, "getppid", return_value=1),
        patch.object(
            process_watchdog.multiprocessing, "parent_process", return_value=parent
        ),
        patch.object(process_watchdog, "_pid_exists", return_value=False),
    ):
        start_parent_watchdog(shutdown)
        # ppid never changes; the event must still be set promptly.
        assert shutdown.wait(5.0)


def test_fork_server_in_between_waits_for_ppid_change() -> None:
    """ppid differs from the logical parent but the parent is alive."""
    shutdown = threading.Event()
    ppid = [500]  # fork server
    parent = types.SimpleNamespace(pid=4242)
    with (
        patch.object(process_watchdog, "_POLL_INTERVAL_S", 0.01),
        patch.object(process_watchdog.os, "getppid", side_effect=lambda: ppid[0]),
        patch.object(
            process_watchdog.multiprocessing, "parent_process", return_value=parent
        ),
        patch.object(process_watchdog, "_pid_exists", return_value=True),
    ):
        start_parent_watchdog(shutdown)
        assert not shutdown.wait(0.2)
        ppid[0] = 1
        assert shutdown.wait(5.0)


def test_pid_exists_semantics() -> None:
    with patch.object(process_watchdog.os, "kill", side_effect=ProcessLookupError):
        assert not process_watchdog._pid_exists(1234)
    with patch.object(process_watchdog.os, "kill", side_effect=PermissionError):
        assert process_watchdog._pid_exists(1234)
    with patch.object(process_watchdog.os, "kill", return_value=None):
        assert process_watchdog._pid_exists(1234)


def test_thread_is_daemon() -> None:
    shutdown = threading.Event()
    before = set(threading.enumerate())
    with patch.object(process_watchdog.os, "getppid", return_value=1000):
        start_parent_watchdog(shutdown)
        new = [t for t in threading.enumerate() if t not in before]
        try:
            assert len(new) == 1
            assert new[0].daemon
        finally:
            shutdown.set()  # lets the thread exit
            new[0].join(5.0)


def _child_exits_mid_watchdog_wait(shutdown: Any) -> None:
    start_parent_watchdog(shutdown)
    # Exit while the watchdog thread is parked in its poll wait (0.5 s).
    time.sleep(0.2)


def test_child_exit_mid_wait_does_not_block_parent_set() -> None:
    """A child exiting mid-wait must not leave a sleeper on the shared Event.

    Regression: the watchdog used to wait on the shared multiprocessing
    Event; a child exiting while parked there left a dead sleeper, and the
    parent's next set() blocked forever in Condition.notify().
    """
    shutdown = multiprocessing.Event()
    child = multiprocessing.Process(
        target=_child_exits_mid_watchdog_wait, args=(shutdown,),
    )
    child.start()
    setter: threading.Thread | None = None
    try:
        child.join(10.0)
        assert not child.is_alive()
        setter = threading.Thread(target=shutdown.set, daemon=True)
        setter.start()
        setter.join(5.0)
        assert not setter.is_alive(), "shutdown.set() blocked after child exit"
        assert shutdown.is_set()
    finally:
        if child.is_alive():
            child.terminate()
