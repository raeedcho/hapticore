"""Unit tests for StatusStrip."""

from __future__ import annotations

import os
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication  # noqa: E402

from hapticore.control.status_strip import StatusStrip  # noqa: E402


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


@pytest.fixture()
def mock_session() -> MagicMock:
    session = MagicMock()
    session.is_recording = False
    session.session_id = "sess-123"
    return session


@pytest.fixture()
def mock_controller() -> MagicMock:
    controller = MagicMock()
    controller.trial_manager.current_trial = -1
    controller.trial_manager.current_block = 0
    return controller


class TestStatusText:
    def test_unbound_shows_only_no_session(self, qapp: QApplication) -> None:
        strip = StatusStrip()
        assert strip._session_label.text() == "No session"
        assert strip._id_label.isHidden()
        assert strip._trial_label.isHidden()
        assert strip._recording_label.isHidden()

    def test_shows_received_session_status(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        strip.set_session_status("Trials running", False)
        assert strip._session_label.text() == "Trials running"
        assert strip._session_label.styleSheet() == ""
        assert strip._id_label.text() == "sess-123"
        assert not strip._id_label.isHidden()

    def test_error_status_is_red(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        strip.set_session_status("Error: tick failed", True)
        assert "#c00" in strip._session_label.styleSheet()
        strip.set_recording_status("Error: logger stopped", True)
        assert strip._recording_label.text() == "Error: logger stopped"
        assert "#c00" in strip._recording_label.styleSheet()

    def test_failed_start_error_stays_visible_while_unbound(self, qapp: QApplication) -> None:
        strip = StatusStrip()
        strip.set_session_status("Error: boom", True)
        assert strip._session_label.text() == "Error: boom"
        strip.set_session_status("Stopped", False)
        assert strip._session_label.text() == "No session"

    def test_recording_status_shown_after_bind(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        assert strip._recording_label.text() == "Not recording"
        mock_session.is_recording = True
        strip.set_recording_status("Recording: seg-001", False)
        assert strip._recording_label.text() == "Recording: seg-001"

    def test_unbind_hides_everything_but_no_session(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        strip.set_session(None, None)
        assert strip._session_label.text() == "No session"
        assert strip._id_label.isHidden()
        assert strip._recording_label.isHidden()
        assert not strip._timer.isActive()


class TestTrialDisplay:
    def test_no_trials_yet(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        assert strip._trial_label.text() == "No trials yet"

    def test_poll_shows_one_based_trial_and_block(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        assert strip._timer.isActive()
        mock_controller.trial_manager.current_trial = 11
        mock_controller.trial_manager.current_block = 1
        strip._poll()
        assert strip._trial_label.text() == "Trial 12 · block 2"


class TestWarning:
    def _bound(
        self, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> StatusStrip:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        return strip

    def test_shown_while_trials_run_without_recording(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        strip.set_trials_running(True)
        assert strip._recording_label.text() == "Trials running without recording"
        assert "#FFA500" in strip._recording_label.styleSheet()

    def test_not_shown_when_idle(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        assert strip._recording_label.text() == "Not recording"
        assert "#FFA500" not in strip._recording_label.styleSheet()

    def test_not_shown_when_recording_active(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        mock_session.is_recording = True
        strip.set_trials_running(True)
        assert strip._recording_label.text() == "Not recording"

    def test_cleared_when_recording_starts(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        strip.set_trials_running(True)
        mock_session.is_recording = True
        strip.set_recording_status("Recording: seg-001", False)
        assert strip._recording_label.text() == "Recording: seg-001"
        assert "#FFA500" not in strip._recording_label.styleSheet()

    def test_reappears_when_recording_stops_with_trials_running(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        mock_session.is_recording = True
        strip.set_trials_running(True)
        mock_session.is_recording = False
        strip.set_recording_status("Not recording", False)
        assert strip._recording_label.text() == "Trials running without recording"

    def test_cleared_when_trials_stop(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        strip.set_trials_running(True)
        strip.set_trials_running(False)
        assert strip._recording_label.text() == "Not recording"

    def test_cleared_on_unbind_and_not_carried_to_next_bind(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = self._bound(mock_session, mock_controller)
        strip.set_trials_running(True)
        strip.set_session(None, None)
        assert strip._recording_label.isHidden()
        strip.set_session(mock_session, mock_controller)
        assert strip._recording_label.text() == "Not recording"


class TestElision:
    def test_long_text_is_elided_with_full_tooltip(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        label = strip._session_label
        label.resize(60, 20)
        full = "Error: something went very wrong with the session start"
        strip.set_session_status(full, True)
        assert label.text() != full
        assert label.text().endswith("…")
        assert label.toolTip() == full

    def test_short_text_has_no_tooltip(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        strip._session_label.resize(400, 20)
        strip.set_session_status("Session ready", False)
        assert strip._session_label.text() == "Session ready"
        assert strip._session_label.toolTip() == ""


class TestStartupNotice:
    def test_notice_shown_in_warning_style_then_restores_status(
        self, qapp: QApplication,
    ) -> None:
        strip = StatusStrip()
        strip.set_session_status("Starting session…", False)
        assert strip._session_label.full_text() == "Starting session…"  # noqa: SLF001
        strip.set_startup_notice("Keep hands clear")
        label = strip._session_label  # noqa: SLF001
        assert label.full_text() == "Keep hands clear"
        assert "#FFA500" in label.styleSheet()
        strip.set_startup_notice("")
        assert label.full_text() == "Starting session…"
        assert "#FFA500" not in label.styleSheet()

    def test_notice_beats_bound_session_status(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        strip = StatusStrip()
        strip.set_session(mock_session, mock_controller)
        strip.set_session_status("Session ready", False)
        strip.set_startup_notice("notice")
        assert strip._session_label.full_text() == "notice"  # noqa: SLF001
        strip.set_startup_notice("")
        assert strip._session_label.full_text() == "Session ready"  # noqa: SLF001
