"""Unit tests for start_parent_watchdog."""

from __future__ import annotations

import threading
import types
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
