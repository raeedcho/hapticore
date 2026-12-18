"""Unit tests for SessionPanel, SessionManager properties, TrialManager.clear_stop_request."""

from __future__ import annotations

import logging
from unittest.mock import patch
import os
from pathlib import Path

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication

from hapticore.control.app import ControlCenterWindow
from hapticore.control.session_panel import SessionPanel
from hapticore.core.config import ExperimentConfig, load_config
from hapticore.session import SessionManager
from hapticore.tasks.trial_manager import TrialManager

# ---------------------------------------------------------------------------
# Session-scoped QApplication fixture (same pattern as test_control_center.py)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    """Provide a single QApplication for all tests (required by Qt widgets)."""
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

_CONFIGS_ROOT = Path("configs")


@pytest.fixture()
def minimal_config(tmp_path: Path) -> ExperimentConfig:
    """A valid ExperimentConfig using mock backends and tmp_path for data."""
    config = load_config(
        _CONFIGS_ROOT / "rig" / "ci.yaml",
        _CONFIGS_ROOT / "subject" / "example_subject.yaml",
        _CONFIGS_ROOT / "experiments" / "center_out.yaml",
    )
    config = config.model_copy(
        update={"recording": config.recording.model_copy(update={"save_dir": tmp_path})}
    )
    return config


# ---------------------------------------------------------------------------
# TestSessionPanel
# ---------------------------------------------------------------------------


def _capture(panel: SessionPanel) -> list[tuple[str, bool]]:
    statuses: list[tuple[str, bool]] = []
    panel.status_changed.connect(lambda text, err: statuses.append((text, err)))
    return statuses


class TestSessionPanel:
    def test_initial_state(self, qapp: QApplication) -> None:
        panel = SessionPanel()
        assert not panel._start_trials_btn.isEnabled()
        assert not panel._stop_block_btn.isEnabled()
        assert not panel._stop_trial_btn.isEnabled()
        assert not panel._stop_session_btn.isEnabled()
        assert panel.session is None
        assert panel.task is None

    def test_start_session_enables_controls(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        statuses = _capture(panel)
        try:
            panel.start_session(minimal_config)
            assert statuses[-1] == ("Session ready", False)
            assert panel.session is not None
            assert panel._start_trials_btn.isEnabled()
            assert panel._stop_session_btn.isEnabled()
            assert not panel._stop_block_btn.isEnabled()
            assert not panel._stop_trial_btn.isEnabled()
        finally:
            panel.stop_session()

    def test_start_session_emits_signal(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        captured: list[object] = []
        panel.session_started.connect(lambda: captured.append(True))
        try:
            panel.start_session(minimal_config)
            assert len(captured) == 1
        finally:
            panel.stop_session()

    def test_start_session_failure_shows_error(
        self,
        qapp: QApplication,
        minimal_config: ExperimentConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bad_config = minimal_config.model_copy(
            update={
                "task": minimal_config.task.model_copy(
                    update={"task_class": "nonexistent.NoSuchTask"}
                )
            }
        )
        panel = SessionPanel()
        statuses = _capture(panel)
        with caplog.at_level(logging.ERROR):
            panel.start_session(bad_config)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert errors[0].exc_info is not None
        assert statuses[-1][0].startswith("Error")
        assert statuses[-1][1] is True
        assert panel.session is None

    def test_start_session_undotted_task_class_logs_error(
        self,
        qapp: QApplication,
        minimal_config: ExperimentConfig,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bad_config = minimal_config.model_copy(
            update={
                "task": minimal_config.task.model_copy(update={"task_class": "NoDot"})
            }
        )
        panel = SessionPanel()
        statuses = _capture(panel)
        with caplog.at_level(logging.ERROR):
            panel.start_session(bad_config)
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1
        assert "dotted path" in errors[0].getMessage()
        assert statuses[-1][1] is True
        assert panel.session is None

    def test_start_trials_enables_stop_buttons(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        try:
            panel.start_session(minimal_config)
            panel._on_start_trials()
            assert panel._stop_block_btn.isEnabled()
            assert panel._stop_trial_btn.isEnabled()
            assert not panel._start_trials_btn.isEnabled()
        finally:
            panel.stop_session()

    def test_tick_stop_reason_shown_as_error(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        statuses = _capture(panel)
        try:
            panel.start_session(minimal_config)
            panel._on_start_trials()
            controller = panel._controller
            assert controller is not None
            controller.tick = lambda: False  # type: ignore[method-assign]
            controller.stop_reason = "Stopped trials: test reason"
            panel._on_tick()
            assert statuses[-1] == ("Stopped trials: test reason", True)
        finally:
            panel.stop_session()

    def test_stop_trials_enables_restart(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        statuses = _capture(panel)
        try:
            panel.start_session(minimal_config)
            panel._on_start_trials()
            panel._stop_trials("Paused")
            assert panel._start_trials_btn.isEnabled()
            assert not panel._stop_block_btn.isEnabled()
            assert not panel._stop_trial_btn.isEnabled()
            assert statuses[-1] == ("Paused", False)
            assert panel.session is not None
        finally:
            panel.stop_session()

    def test_stop_session_clears_all(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        statuses = _capture(panel)
        panel.start_session(minimal_config)
        panel.stop_session()
        assert not panel._start_trials_btn.isEnabled()
        assert not panel._stop_block_btn.isEnabled()
        assert not panel._stop_trial_btn.isEnabled()
        assert not panel._stop_session_btn.isEnabled()
        assert panel.session is None
        assert panel.task is None
        assert statuses[-1] == ("Stopped", False)

    def test_stop_session_emits_signal(
        self, qapp: QApplication, minimal_config: ExperimentConfig
    ) -> None:
        panel = SessionPanel()
        captured: list[object] = []
        panel.session_stopped.connect(lambda: captured.append(True))
        panel.start_session(minimal_config)
        panel.stop_session()
        assert len(captured) == 1

    def test_start_button_reenabled_on_failure(
        self, qapp: QApplication, tmp_path: Path
    ) -> None:
        window = ControlCenterWindow(configs_root=_CONFIGS_ROOT)
        # Build a config with a bad task class
        from hapticore.core.config import (
            DisplayConfig,
            ExperimentConfig,
            HapticConfig,
            RecordingConfig,
            SubjectConfig,
            SyncConfig,
            TaskConfig,
        )
        bad_config = ExperimentConfig(
            experiment_name="test",
            subject=SubjectConfig(subject_id="test-monkey"),
            haptic=HapticConfig(backend="mock"),
            display=DisplayConfig(backend="mock"),
            recording=RecordingConfig(save_dir=tmp_path, data_logging_enabled=False),
            task=TaskConfig(
                task_class="nonexistent.NoSuchTask",
                conditions=[{"target_angle": 0}],
                block_size=1,
                num_blocks=1,
            ),
            sync=SyncConfig(backend="mock"),
        )
        window.config_panel._validated_config = bad_config
        window.config_panel.start_session_btn.setEnabled(True)
        window._on_start_session()
        assert window.config_panel.start_session_btn.isEnabled()


# ---------------------------------------------------------------------------
# TestSessionManagerProperties
# ---------------------------------------------------------------------------


class TestSessionManagerProperties:
    def test_zmq_context_before_start_raises(
        self, minimal_config: ExperimentConfig
    ) -> None:
        session = SessionManager(minimal_config)
        with pytest.raises(RuntimeError):
            _ = session.zmq_context

    def test_event_pub_address_before_start_raises(
        self, minimal_config: ExperimentConfig
    ) -> None:
        session = SessionManager(minimal_config)
        with pytest.raises(RuntimeError):
            _ = session.event_pub_address

    def test_zmq_context_after_start(self, minimal_config: ExperimentConfig) -> None:
        import zmq

        session = SessionManager(minimal_config)
        try:
            session.start()
            assert isinstance(session.zmq_context, zmq.Context)
        finally:
            session.stop()

    def test_event_pub_address_after_start(
        self, minimal_config: ExperimentConfig
    ) -> None:
        session = SessionManager(minimal_config)
        try:
            session.start()
            addr = session.event_pub_address
            assert isinstance(addr, str)
            assert len(addr) > 0
        finally:
            session.stop()

    def test_event_pub_address_after_stop_raises(
        self, minimal_config: ExperimentConfig
    ) -> None:
        session = SessionManager(minimal_config)
        session.start()
        session.stop()
        with pytest.raises(RuntimeError):
            _ = session.event_pub_address


# ---------------------------------------------------------------------------
# TestTrialManagerClearStop
# ---------------------------------------------------------------------------


class TestTrialManagerClearStop:
    def _make_tm(self, num_blocks: int | None = None) -> TrialManager:
        return TrialManager(
            conditions=[{"target_id": i} for i in range(4)],
            block_size=4,
            num_blocks=num_blocks,
            randomization="sequential",
        )

    def test_clear_stop_request_allows_advance(self) -> None:
        tm = self._make_tm(num_blocks=None)
        # Advance through the first block
        for _ in range(4):
            result = tm.advance()
            assert result is not None
            tm.log_trial(outcome="success")
        # Request stop at block boundary — at_block_boundary is now True
        tm.request_stop(after="block")
        # advance() should return None at block boundary
        assert tm.advance() is None
        # Clear the stop — advance should work again
        tm.clear_stop_request()
        result = tm.advance()
        assert result is not None

    def test_clear_stop_request_after_trial_stop(self) -> None:
        tm = self._make_tm(num_blocks=None)
        # Advance one trial
        result = tm.advance()
        assert result is not None
        tm.log_trial(outcome="success")
        # Request stop after trial
        tm.request_stop(after="trial")
        # advance() should return None
        assert tm.advance() is None
        # Clear the stop — advance should work again
        tm.clear_stop_request()
        result = tm.advance()
        assert result is not None


class TestStartupFeedback:
    def test_status_set_before_start_and_is_starting_during(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        panel = SessionPanel()
        statuses = _capture(panel)
        seen: dict[str, object] = {}
        real_start = SessionManager.start

        def spy(self_: SessionManager, **kwargs: object) -> None:
            seen["statuses"] = list(statuses)
            seen["is_starting"] = panel.is_starting
            real_start(self_, **kwargs)  # type: ignore[arg-type]

        try:
            with patch.object(SessionManager, "start", spy):
                panel.start_session(minimal_config)
            assert seen["statuses"] == [("Starting session…", False)]
            assert seen["is_starting"] is True
            assert not panel.is_starting
        finally:
            panel.stop_session()

    def test_is_starting_cleared_and_notice_reset_on_failure(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        panel = SessionPanel()
        notices: list[str] = []
        panel.startup_notice.connect(notices.append)
        seen: dict[str, bool] = {}

        def boom(self_: SessionManager, **kwargs: object) -> None:
            seen["is_starting"] = panel.is_starting
            raise RuntimeError("boom")

        with patch.object(SessionManager, "start", boom):
            panel.start_session(minimal_config)
        assert seen["is_starting"] is True
        assert not panel.is_starting
        assert notices[-1] == ""
        assert panel.session is None

    def test_progress_callback_emits_changes_only_and_pumps_events(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        panel = SessionPanel()
        notices: list[str] = []
        panel.startup_notice.connect(notices.append)

        def fake_start(self_: SessionManager, *, on_progress: object = None) -> None:
            cb = on_progress
            assert callable(cb)
            for value in (None, "calibrating", "calibrating", "calibrating", None):
                cb(value)
            raise RuntimeError("stop here")

        with patch.object(SessionManager, "start", fake_start), patch(
            "hapticore.control.session_panel.QApplication.processEvents",
        ) as pump:
            panel.start_session(minimal_config)
        assert notices == ["calibrating", "", ""]  # "" on change, then the final reset
        assert pump.call_count == 6  # 5 progress callbacks + final flush before filter removal
        for call in pump.call_args_list:
            assert call.args == ()

    def test_close_ignored_while_starting(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        from PyQt6.QtGui import QCloseEvent

        window = ControlCenterWindow()
        event = QCloseEvent()
        window.session_panel._is_starting = True  # noqa: SLF001
        window.closeEvent(event)
        assert not event.isAccepted()
        window.session_panel._is_starting = False  # noqa: SLF001
        event2 = QCloseEvent()
        window.closeEvent(event2)
        assert event2.isAccepted()


class TestStartupInputBlocking:
    def test_filter_installed_during_start_and_removed_after_success(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        from hapticore.control import session_panel as sp

        panel = SessionPanel()
        seen: dict[str, bool] = {}
        real_install = QApplication.installEventFilter
        real_remove = QApplication.removeEventFilter
        installed: list[object] = []

        def install(self_: QApplication, obj: object) -> None:
            installed.append(obj)
            real_install(self_, obj)  # type: ignore[arg-type]

        def remove(self_: QApplication, obj: object) -> None:
            installed.remove(obj)
            real_remove(self_, obj)  # type: ignore[arg-type]

        real_start = SessionManager.start

        def spy(self_: SessionManager, **kwargs: object) -> None:
            seen["during"] = any(isinstance(o, sp._InputBlocker) for o in installed)  # noqa: SLF001
            real_start(self_, **kwargs)  # type: ignore[arg-type]

        try:
            with patch.object(QApplication, "installEventFilter", install), patch.object(
                QApplication, "removeEventFilter", remove,
            ), patch.object(SessionManager, "start", spy):
                panel.start_session(minimal_config)
            assert seen["during"] is True
            assert installed == []
        finally:
            panel.stop_session()

    def test_filter_removed_after_failure(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        from hapticore.control import session_panel as sp

        panel = SessionPanel()
        installed: list[object] = []
        real_install = QApplication.installEventFilter
        real_remove = QApplication.removeEventFilter

        def install(self_: QApplication, obj: object) -> None:
            installed.append(obj)
            real_install(self_, obj)  # type: ignore[arg-type]

        def remove(self_: QApplication, obj: object) -> None:
            installed.remove(obj)
            real_remove(self_, obj)  # type: ignore[arg-type]

        seen: dict[str, bool] = {}

        def boom(self_: SessionManager, **kwargs: object) -> None:
            seen["during"] = any(isinstance(o, sp._InputBlocker) for o in installed)  # noqa: SLF001
            raise RuntimeError("boom")

        with patch.object(QApplication, "installEventFilter", install), patch.object(
            QApplication, "removeEventFilter", remove,
        ), patch.object(SessionManager, "start", boom):
            panel.start_session(minimal_config)
        assert seen["during"] is True
        assert installed == []

    def test_blocker_consumes_input_and_passes_other_events(
        self, qapp: QApplication,
    ) -> None:
        from PyQt6.QtCore import QEvent, QPoint, QPointF, Qt
        from PyQt6.QtGui import QKeyEvent, QMouseEvent, QPaintEvent, QRegion, QWheelEvent

        from hapticore.control.session_panel import _InputBlocker

        blocker = _InputBlocker()
        target = SessionPanel()
        mouse = QMouseEvent(
            QEvent.Type.MouseButtonPress, QPointF(1, 1), Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        key = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_A, Qt.KeyboardModifier.NoModifier)
        wheel = QWheelEvent(
            QPointF(1, 1), QPointF(1, 1), QPoint(0, 0), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        paint = QPaintEvent(QRegion(0, 0, 1, 1))
        timer = QEvent(QEvent.Type.Timer)
        assert blocker.eventFilter(target, mouse) is True
        assert blocker.eventFilter(target, key) is True
        assert blocker.eventFilter(target, wheel) is True
        assert blocker.eventFilter(target, paint) is False
        assert blocker.eventFilter(target, timer) is False

    def test_input_sent_during_start_is_dropped(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        from PyQt6.QtCore import QEvent, QPointF, Qt
        from PyQt6.QtGui import QMouseEvent

        panel = SessionPanel()
        clicks: list[bool] = []
        panel._start_trials_btn.clicked.connect(lambda *_: clicks.append(True))  # noqa: SLF001
        panel._start_trials_btn.setEnabled(True)  # noqa: SLF001

        def fake_start(self_: SessionManager, **kwargs: object) -> None:
            btn = panel._start_trials_btn  # noqa: SLF001
            pos = QPointF(btn.rect().center())
            for t in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                QApplication.postEvent(btn, QMouseEvent(
                    t, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                ))
            QApplication.processEvents()
            raise RuntimeError("stop here")

        with patch.object(SessionManager, "start", fake_start):
            panel.start_session(minimal_config)
        QApplication.processEvents()
        assert clicks == []

    def test_input_posted_at_end_of_start_is_dropped(
        self, qapp: QApplication, minimal_config: ExperimentConfig,
    ) -> None:
        from PyQt6.QtCore import QEvent, QPointF, Qt
        from PyQt6.QtGui import QMouseEvent

        panel = SessionPanel()
        clicks: list[bool] = []
        panel._start_trials_btn.clicked.connect(lambda *_: clicks.append(True))  # noqa: SLF001
        panel._start_trials_btn.setEnabled(True)  # noqa: SLF001

        def fake_start(self_: SessionManager, **kwargs: object) -> None:
            # Posted last, with no processEvents() afterwards (like input
            # arriving during controller.setup()).
            btn = panel._start_trials_btn  # noqa: SLF001
            pos = QPointF(btn.rect().center())
            for t in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                QApplication.postEvent(btn, QMouseEvent(
                    t, pos, Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                    Qt.KeyboardModifier.NoModifier,
                ))
            raise RuntimeError("stop here")

        with patch.object(SessionManager, "start", fake_start):
            panel.start_session(minimal_config)
        QApplication.processEvents()
        assert clicks == []
