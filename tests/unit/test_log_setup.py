"""Unit tests for hapticore.core.log_setup and SessionManager's main.log."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from hapticore.core.config import (
    DisplayConfig,
    ExperimentConfig,
    HapticConfig,
    RecordingConfig,
    SubjectConfig,
    SyncConfig,
    TaskConfig,
)
from hapticore.core.log_setup import (
    HapticoreFormatter,
    attach_file_handler,
    setup_child_logging,
    setup_console_logging,
)
from hapticore.session import SessionManager


@pytest.fixture(autouse=True)
def restore_root_logger() -> Iterator[None]:
    """Restore root/hapticore handlers and levels (pytest's capture handler lives there)."""
    root = logging.getLogger()
    hap = logging.getLogger("hapticore")
    handlers, level, hap_level = list(root.handlers), root.level, hap.level
    setup_console_logging()  # what cli.main() does: root WARNING, hapticore DEBUG
    yield
    for h in list(root.handlers):
        if h not in handlers:
            root.removeHandler(h)
            h.close()
    for h in handlers:
        if h not in root.handlers:
            root.addHandler(h)
    root.setLevel(level)
    hap.setLevel(hap_level)


def _config(save_dir: Path) -> ExperimentConfig:
    return ExperimentConfig(
        experiment_name="log_test",
        subject=SubjectConfig(subject_id="test-monkey"),
        haptic=HapticConfig(backend="mock"),
        display=DisplayConfig(backend="mock"),
        recording=RecordingConfig(
            save_dir=save_dir, granularity="session", data_logging_enabled=False,
        ),
        task=TaskConfig(
            task_class="hapticore.tasks.center_out.CenterOutTask",
            conditions=[{"target_angle": 0}],
            block_size=1,
            num_blocks=1,
        ),
        sync=SyncConfig(backend="mock"),
    )


def _file_handlers() -> list[logging.FileHandler]:
    return [
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.FileHandler) and h.baseFilename != "/dev/null"
    ]


class TestFormatter:
    def test_line_has_utc_timestamp_and_monotonic(self) -> None:
        record = logging.LogRecord(
            "hapticore.x", logging.INFO, __file__, 1, "hello %s", ("w",), None,
        )
        line = HapticoreFormatter("main").format(record)
        pattern = (
            r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z \d+\.\d{6} "
            r"INFO main hapticore\.x: hello w$"
        )
        assert re.match(pattern, line), line


class TestConsoleSetup:
    def test_twice_adds_one_handler(self) -> None:
        setup_console_logging()
        setup_console_logging()
        stream_handlers = [
            h for h in logging.getLogger().handlers
            if getattr(h, "_hapticore_console", False)
        ]
        assert len(stream_handlers) == 1
        assert logging.getLogger().level == logging.WARNING
        assert logging.getLogger("hapticore").level == logging.DEBUG


class TestChildSetup:
    def test_removes_inherited_handler_and_filters(self, tmp_path: Path) -> None:
        inherited = logging.FileHandler(tmp_path / "inherited.log")
        logging.getLogger().addHandler(inherited)

        setup_child_logging("display", tmp_path / "logs")

        assert inherited not in logging.getLogger().handlers
        logging.getLogger("hapticore.child").debug("hap-debug")
        logging.getLogger("other.lib").info("other-info")
        logging.getLogger("other.lib").warning("other-warning")

        text = (tmp_path / "logs" / "display.log").read_text()
        assert "hap-debug" in text
        assert " display hapticore.child: " in text
        assert "other-info" not in text
        assert "other-warning" in text
        assert not (tmp_path / "inherited.log").read_text()

    def test_log_dir_none_is_stderr_only(self) -> None:
        setup_child_logging("sync", None)
        assert not _file_handlers()


class TestUnopenableLog:
    def test_warns_on_stderr_and_does_not_raise(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        assert attach_file_handler(blocker / "logs", "main") is None
        err = capsys.readouterr().err
        assert "cannot open log file" in err


class TestSessionManagerMainLog:
    def test_writes_during_session_and_stops_after(self, tmp_path: Path) -> None:
        mgr = SessionManager(_config(tmp_path))
        mgr.start()
        assert mgr.session_dir is not None
        log = mgr.session_dir / "logs" / "main.log"
        logging.getLogger("hapticore.test").debug("during-session")
        mgr.stop()
        logging.getLogger("hapticore.test").debug("after-stop")

        text = log.read_text()
        assert "during-session" in text
        assert "after-stop" not in text
        assert " main hapticore.test: " in text
        assert not _file_handlers()

    def test_two_sessions_use_separate_files(self, tmp_path: Path) -> None:
        logs = []
        for marker in ("first", "second"):
            mgr = SessionManager(_config(tmp_path))
            mgr.start()
            assert mgr.session_dir is not None
            logs.append(mgr.session_dir / "logs" / "main.log")
            logging.getLogger("hapticore.test").debug("marker-%s", marker)
            mgr.stop()
        assert logs[0] != logs[1]
        assert "marker-first" in logs[0].read_text()
        assert "marker-second" not in logs[0].read_text()
        assert "marker-second" in logs[1].read_text()
        assert not _file_handlers()

    def test_failed_start_logs_error_and_removes_handler(self, tmp_path: Path) -> None:
        mgr = SessionManager(_config(tmp_path))
        with (
            patch(
                "hapticore.session.manager.make_display_interface",
                side_effect=RuntimeError("display boom"),
            ),
            pytest.raises(RuntimeError, match="display boom"),
        ):
            mgr.start()
        logs = list(tmp_path.glob("sub-*/ses-*/logs/main.log"))
        assert len(logs) == 1
        assert "display boom" in logs[0].read_text()
        assert not _file_handlers()
