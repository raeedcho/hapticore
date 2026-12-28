"""Unit tests for NotesPanel."""

from __future__ import annotations

import logging
import os
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication, QListWidgetItem  # noqa: E402

from hapticore.control.notes_panel import NotesPanel  # noqa: E402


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
    session.current_segment_label = None
    return session


@pytest.fixture()
def mock_controller() -> MagicMock:
    controller = MagicMock()
    controller.task.trial_number = 12
    return controller


def _history_item(panel: NotesPanel, row: int) -> QListWidgetItem:
    item = panel._history.item(row)
    assert item is not None
    return item


def _texts(panel: NotesPanel) -> list[str]:
    return [_history_item(panel, i).text() for i in range(panel._history.count())]


class TestNotesPanel:
    def test_disabled_without_session(self, qapp: QApplication) -> None:
        panel = NotesPanel()
        assert not panel._input.isEnabled()
        assert not panel._add_btn.isEnabled()

    def test_enter_submits_and_shows_newest_first(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        panel = NotesPanel()
        panel.set_session(mock_session, mock_controller)
        panel._input.setText("first note")
        panel._input.returnPressed.emit()
        mock_controller.task.trial_number = -1
        panel._input.setText("second note")
        panel._add_btn.click()

        assert mock_session.add_note.call_args_list[0].args == ("first note",)
        assert mock_session.add_note.call_args_list[0].kwargs == {"trial_number": 12}
        assert mock_session.add_note.call_args_list[1].kwargs == {"trial_number": -1}
        assert panel._input.text() == ""
        texts = _texts(panel)
        assert "second note" in texts[0] and "no trial yet" in texts[0]
        assert "first note" in texts[1] and "trial 13" in texts[1]
        assert "not recording" in _history_item(panel, 0).toolTip()

    def test_tooltip_shows_segment(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        mock_session.current_segment_label = "seg-001"
        panel = NotesPanel()
        panel.set_session(mock_session, mock_controller)
        panel._input.setText("x")
        panel._add_btn.click()
        assert "seg-001" in _history_item(panel, 0).toolTip()

    def test_blank_input_does_nothing(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        panel = NotesPanel()
        panel.set_session(mock_session, mock_controller)
        panel._input.setText("   ")
        panel._add_btn.click()
        mock_session.add_note.assert_not_called()
        assert panel._history.count() == 0

    def test_failure_keeps_text_shows_error_and_logs(
        self,
        qapp: QApplication,
        mock_session: MagicMock,
        mock_controller: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        mock_session.add_note.side_effect = OSError("disk full")
        panel = NotesPanel()
        panel.set_session(mock_session, mock_controller)
        panel._input.setText("keep me")
        with caplog.at_level(logging.ERROR):
            panel._add_btn.click()
        assert panel._input.text() == "keep me"
        assert not panel._error_label.isHidden()
        assert "disk full" in panel._error_label.text()
        assert panel._history.count() == 0
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(errors) == 1

    def test_success_clears_previous_error(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        mock_session.add_note.side_effect = [OSError("boom"), None]
        panel = NotesPanel()
        panel.set_session(mock_session, mock_controller)
        panel._input.setText("n")
        panel._add_btn.click()
        assert not panel._error_label.isHidden()
        panel._add_btn.click()
        assert panel._error_label.isHidden()

    def test_unbind_clears_history_and_disables(
        self, qapp: QApplication, mock_session: MagicMock, mock_controller: MagicMock,
    ) -> None:
        panel = NotesPanel()
        panel.set_session(mock_session, mock_controller)
        panel._input.setText("n")
        panel._add_btn.click()
        assert panel._history.count() == 1
        panel.set_session(None, None)
        assert panel._history.count() == 0
        assert not panel._input.isEnabled()
