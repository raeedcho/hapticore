"""Tests for Control Center error survival and clean stop on exit (CC-C.8)."""

from __future__ import annotations

import logging
import os
import signal
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtGui import QCloseEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from hapticore.control import app as app_module  # noqa: E402
from hapticore.control.app import ControlCenterWindow, make_excepthook  # noqa: E402
from hapticore.control.recording_panel import RecordingPanel  # noqa: E402

_CONFIGS = Path(__file__).resolve().parents[2] / "configs"
_ERROR_TEXT = "Error: unexpected error (see log)"


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


@pytest.fixture()
def window(qapp: QApplication) -> Iterator[ControlCenterWindow]:
    win = ControlCenterWindow(configs_root=_CONFIGS)
    win.show()
    yield win
    win.session_panel._session = None  # never let teardown hit a mock session
    win.close()


@pytest.fixture(autouse=True)
def _restore_excepthook() -> Iterator[None]:
    saved = sys.excepthook
    saved_sigint = signal.getsignal(signal.SIGINT)
    yield
    sys.excepthook = saved
    signal.signal(signal.SIGINT, saved_sigint)


def _bind_running_session(window: ControlCenterWindow) -> MagicMock:
    """Make the session panel look like it has a running session."""
    window.session_panel._session = MagicMock()
    stop = MagicMock()
    window.session_panel.stop_session = stop  # type: ignore[method-assign]
    return stop


def _raise_at_site(exc: BaseException) -> tuple[type[BaseException], BaseException, object]:
    try:
        raise exc  # one fixed raise site
    except BaseException:  # noqa: BLE001
        return sys.exc_info()  # type: ignore[return-value]


def _error_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


class TestExcepthook:
    def test_logs_once_shows_error_and_keeps_session(
        self, window: ControlCenterWindow, caplog: pytest.LogCaptureFixture,
    ) -> None:
        stop = _bind_running_session(window)
        hook = make_excepthook(window)
        with caplog.at_level(logging.ERROR, logger="hapticore.control.app"):
            hook(*_raise_at_site(ValueError("boom")))  # type: ignore[arg-type]
        records = _error_records(caplog)
        assert len(records) == 1
        assert records[0].exc_info is not None
        assert records[0].exc_info[0] is ValueError
        assert window.status_strip._session_label.full_text() == _ERROR_TEXT
        stop.assert_not_called()
        assert window.session_panel.session is not None

    def test_repeat_from_same_place_not_logged_but_different_is(
        self, window: ControlCenterWindow, caplog: pytest.LogCaptureFixture,
    ) -> None:
        hook = make_excepthook(window)

        def raise_a(exc: BaseException) -> None:
            raise exc

        def raise_b(exc: BaseException) -> None:
            raise exc

        def capture(fn: object, exc: BaseException) -> tuple[object, ...]:
            try:
                fn(exc)  # type: ignore[operator]
            except BaseException:  # noqa: BLE001
                return sys.exc_info()
            raise AssertionError("unreachable")

        with caplog.at_level(logging.ERROR, logger="hapticore.control.app"):
            hook(*capture(raise_a, ValueError("1")))  # type: ignore[arg-type]
            hook(*capture(raise_a, ValueError("2")))  # type: ignore[arg-type]
            assert len(_error_records(caplog)) == 1
            hook(*capture(raise_b, ValueError("3")))  # type: ignore[arg-type]
            assert len(_error_records(caplog)) == 2
            hook(*capture(raise_a, KeyError("4")))  # type: ignore[arg-type]
            assert len(_error_records(caplog)) == 3

    @pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(0)])
    def test_interrupt_stops_running_session_and_quits(
        self, window: ControlCenterWindow, exc: BaseException,
    ) -> None:
        stop = _bind_running_session(window)
        hook = make_excepthook(window)
        with patch.object(QApplication, "quit") as quit_mock:
            hook(*_raise_at_site(exc))  # type: ignore[arg-type]
        stop.assert_called_once_with()
        quit_mock.assert_called_once_with()

    def test_interrupt_without_session_just_quits(
        self, window: ControlCenterWindow,
    ) -> None:
        stop = MagicMock()
        window.session_panel.stop_session = stop  # type: ignore[method-assign]
        hook = make_excepthook(window)
        with patch.object(QApplication, "quit") as quit_mock:
            hook(*_raise_at_site(KeyboardInterrupt()))  # type: ignore[arg-type]
        stop.assert_not_called()
        quit_mock.assert_called_once_with()

    @pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(0)])
    def test_interrupt_ignores_sigint_before_stopping_session(
        self, window: ControlCenterWindow, exc: BaseException,
    ) -> None:
        stop = _bind_running_session(window)
        calls = MagicMock()
        calls.attach_mock(stop, "stop")
        hook = make_excepthook(window)
        with (
            patch.object(QApplication, "quit"),
            patch.object(app_module.signal, "signal") as sig_mock,
        ):
            calls.attach_mock(sig_mock, "signal")
            hook(*_raise_at_site(exc))  # type: ignore[arg-type]
        sig_mock.assert_called_once_with(signal.SIGINT, signal.SIG_IGN)
        names = [c[0] for c in calls.mock_calls]
        assert names.index("signal") < names.index("stop")


class TestRunControlCenter:
    def test_installs_hook_during_exec_and_restores_after(
        self, qapp: QApplication,
    ) -> None:
        previous = sys.excepthook
        seen: list[object] = []

        def fake_exec(self: QApplication) -> int:
            seen.append(sys.excepthook)
            return 7

        with (
            patch.object(QApplication, "exec", fake_exec),
            patch.object(app_module.ControlCenterWindow, "show"),
        ):
            assert app_module.run_control_center(configs_root=_CONFIGS) == 7
        assert seen[0] is not previous
        assert sys.excepthook is previous


class TestCloseEvent:
    def test_no_session_closes_without_asking(self, window: ControlCenterWindow) -> None:
        with patch.object(QMessageBox, "question") as question:
            event = QCloseEvent()
            window.closeEvent(event)
        question.assert_not_called()
        assert event.isAccepted()

    def test_running_session_no_keeps_window_and_session(
        self, window: ControlCenterWindow,
    ) -> None:
        stop = _bind_running_session(window)
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.No,
        ) as question:
            event = QCloseEvent()
            window.closeEvent(event)
        assert question.call_args.args[2] == "A session is running. Stop it and quit?"
        assert question.call_args.args[4] == QMessageBox.StandardButton.No
        assert not event.isAccepted()
        stop.assert_not_called()
        assert window.session_panel.session is not None

    def test_running_session_yes_stops_and_closes(
        self, window: ControlCenterWindow,
    ) -> None:
        stop = _bind_running_session(window)
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes,
        ):
            event = QCloseEvent()
            window.closeEvent(event)
        stop.assert_called_once_with()
        assert event.isAccepted()

    def test_real_close_with_yes_closes_window(self, window: ControlCenterWindow) -> None:
        stop = _bind_running_session(window)
        with patch.object(
            QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes,
        ):
            assert window.close()
        stop.assert_called_once_with()
        assert not window.isVisible()


class TestSlotCatchAlls:
    def test_start_recording_oserror_is_logged_and_shown(
        self, qapp: QApplication, caplog: pytest.LogCaptureFixture,
    ) -> None:
        panel = RecordingPanel()
        session = MagicMock()
        session.start_recording.side_effect = OSError("disk full")
        panel.set_session(session, MagicMock())
        statuses: list[tuple[str, bool]] = []
        panel.status_changed.connect(lambda t, e: statuses.append((t, e)))
        with caplog.at_level(logging.ERROR, logger="hapticore.control.recording_panel"):
            panel._on_start_recording()
        assert statuses[-1] == ("Error: failed to start recording (see log)", True)
        records = _error_records(caplog)
        assert len(records) == 1
        assert records[0].exc_info is not None
        assert records[0].exc_info[0] is OSError

    def test_start_trials_failure_stops_session_and_shows_error(
        self, window: ControlCenterWindow, caplog: pytest.LogCaptureFixture,
    ) -> None:
        panel = window.session_panel
        controller = MagicMock()
        controller.start_first_trial.side_effect = RuntimeError("no trial")
        panel._controller = controller
        panel._session = MagicMock()
        panel._session.is_recording = False
        with caplog.at_level(logging.ERROR, logger="hapticore.control.session_panel"):
            panel._on_start_trials()
        assert panel.session is None
        assert panel.controller is None
        assert window.status_strip._session_label.full_text() == (
            "Error: could not start trials (see log)"
        )
        records = _error_records(caplog)
        assert len(records) == 1
        assert records[0].exc_info is not None
        controller.teardown.assert_called_once()
