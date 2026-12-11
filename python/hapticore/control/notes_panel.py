"""Session notes panel for the Hapticore Control Center."""

from __future__ import annotations

import datetime
import logging

from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hapticore.session import SessionManager
from hapticore.tasks.controller import TaskController

logger = logging.getLogger(__name__)

_ERROR_STYLE = "color: red;"


class NotesPanel(QWidget):
    """Free-text session notes, written to the session's ``notes.tsv``."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._session: SessionManager | None = None
        self._controller: TaskController | None = None

        layout = QVBoxLayout(self)

        input_row = QHBoxLayout()
        self._input = QLineEdit()
        self._input.setPlaceholderText("Type a note and press Enter")
        self._input.setEnabled(False)
        input_row.addWidget(self._input, 1)
        self._add_btn = QPushButton("Add")
        self._add_btn.setEnabled(False)
        input_row.addWidget(self._add_btn)
        layout.addLayout(input_row)

        self._error_label = QLabel("")
        self._error_label.setStyleSheet(_ERROR_STYLE)
        self._error_label.setWordWrap(True)
        self._error_label.setHidden(True)
        layout.addWidget(self._error_label)

        self._history = QListWidget()
        self._history.setWordWrap(True)
        layout.addWidget(self._history, 1)

        self._input.returnPressed.connect(self._on_submit)
        self._add_btn.clicked.connect(self._on_submit)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_session(
        self, session: SessionManager | None, controller: TaskController | None,
    ) -> None:
        """Bind or unbind the active session and task controller."""
        self._session = session
        self._controller = controller
        self._history.clear()
        self._input.clear()
        self._clear_error()
        enabled = session is not None
        self._input.setEnabled(enabled)
        self._add_btn.setEnabled(enabled)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _clear_error(self) -> None:
        self._error_label.clear()
        self._error_label.setHidden(True)

    def _on_submit(self) -> None:
        if self._session is None:
            return
        text = self._input.text()
        if not text.strip():
            return
        trial_number = self._controller.task.trial_number if self._controller else -1
        try:
            self._session.add_note(text, trial_number=trial_number)
        except (OSError, RuntimeError, ValueError) as exc:
            logger.error("Failed to add note: %s", exc)
            self._error_label.setText(f"Error: {exc}")
            self._error_label.setHidden(False)
            return
        self._clear_error()
        self._add_history_entry(text.strip(), trial_number)
        self._input.clear()
        self._input.setFocus()

    def _add_history_entry(self, text: str, trial_number: int) -> None:
        now = datetime.datetime.now(datetime.UTC)
        local = now.astimezone().strftime("%H:%M:%S")
        trial = "no trial yet" if trial_number < 0 else f"trial {trial_number + 1}"
        segment = (self._session.current_segment_label if self._session else None) or ""
        item = QListWidgetItem(f"{local}  {trial}  {text}")
        item.setToolTip(
            f"{now.isoformat()}\nSegment: {segment or 'not recording'}"
        )
        self._history.insertItem(0, item)
