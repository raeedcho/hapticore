"""Unit tests for start_parent_watchdog."""

from __future__ import annotations

import threading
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
