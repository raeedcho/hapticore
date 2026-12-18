"""Always-visible status strip for the Hapticore Control Center."""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QSize, Qt, QTimer
from PyQt6.QtGui import QFont, QResizeEvent
from PyQt6.QtWidgets import QApplication, QHBoxLayout, QLabel, QSizePolicy, QWidget

from hapticore.control.session_panel import STARTING_STATUS
from hapticore.session import SessionManager
from hapticore.tasks.controller import TaskController

_POLL_INTERVAL_MS = 250  # a few hertz
_ERROR_STYLE = "color: #c00;"
_WARNING_STYLE = (
    "background-color: #FFA500; color: black; padding: 2px 6px; font-weight: bold;"
)
_WARNING_TEXT = "Trials running without recording"
_WARNING_SUFFIX = " · trials running without recording"
_FONT_SCALE = 1.3  # strip font size relative to the application font
_NO_SESSION = "No session"
_NO_TRIALS = "No trials yet"


class ElidedLabel(QLabel):
    """A one-line label that elides text too long for it; tooltip holds the full text."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._full_text = ""
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setText(text)

    def setText(self, a0: str | None) -> None:  # noqa: N802
        self._full_text = a0 or ""
        self._apply()

    def full_text(self) -> str:
        """The text as set, before elision."""
        return self._full_text

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self.fontMetrics().horizontalAdvance(self._full_text) + 2,
                     super().sizeHint().height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        return QSize(0, super().minimumSizeHint().height())

    def resizeEvent(self, a0: QResizeEvent | None) -> None:  # noqa: N802
        super().resizeEvent(a0)
        self._apply()

    def changeEvent(self, a0: QEvent | None) -> None:  # noqa: N802
        super().changeEvent(a0)
        if a0 is not None and a0.type() == QEvent.Type.FontChange:
            self._apply()
            self.updateGeometry()

    def _apply(self) -> None:
        elided = self.fontMetrics().elidedText(
            self._full_text, Qt.TextElideMode.ElideRight, max(self.width(), 1),
        )
        super().setText(elided)
        self.setToolTip(self._full_text if elided != self._full_text else "")


class StatusStrip(QWidget):
    """One line showing session status, session ID, trial/block, and recording state."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._session: SessionManager | None = None
        self._controller: TaskController | None = None
        self._trials_running = False
        self._session_text = _NO_SESSION
        self._session_error = False
        self._startup_notice = ""
        self._recording_text = ""
        self._recording_error = False

        font = QFont(QApplication.font())
        if font.pointSizeF() > 0:
            font.setPointSizeF(font.pointSizeF() * _FONT_SCALE)
        else:
            font.setPixelSize(round(font.pixelSize() * _FONT_SCALE))
        self.setFont(font)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        self._session_label = ElidedLabel()
        bold = QFont()
        bold.setBold(True)
        self._session_label.setFont(bold)
        self._id_label = ElidedLabel()
        self._trial_label = ElidedLabel()
        self._recording_label = ElidedLabel()
        layout.addWidget(self._session_label, 2)
        layout.addWidget(self._id_label, 3)
        layout.addWidget(self._trial_label, 2)
        layout.addWidget(self._recording_label, 3)

        self._timer = QTimer(self)
        self._timer.setInterval(_POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._poll)

        self._render()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_session(
        self, session: SessionManager | None, controller: TaskController | None,
    ) -> None:
        """Bind or unbind the active session and task controller."""
        self._timer.stop()
        self._session = session
        self._controller = controller
        self._trials_running = False
        self._recording_text = "Not recording" if session is not None else ""
        self._recording_error = False
        self._render()
        if session is not None:
            self._timer.start()

    def set_session_status(self, text: str, is_error: bool) -> None:
        """Show the session panel's latest status text."""
        self._session_text = text
        self._session_error = is_error
        self._render()

    def set_startup_notice(self, text: str) -> None:
        """Show a startup notice in the session slot; ``""`` restores the status."""
        self._startup_notice = text
        self._render()

    def set_recording_status(self, text: str, is_error: bool) -> None:
        """Show the recording panel's latest status text."""
        self._recording_text = text
        self._recording_error = is_error
        self._render()

    def set_trials_running(self, running: bool) -> None:
        """Update the trials-running state used for the recording warning."""
        self._trials_running = running
        self._render()

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _warning_active(self) -> bool:
        return (
            self._trials_running
            and self._session is not None
            and not self._session.is_recording
        )

    def _poll(self) -> None:
        self._render_trial()

    def _set_style(self, label: ElidedLabel, sheet: str) -> None:
        if label.styleSheet() == sheet:
            return
        label.setStyleSheet(sheet)
        # Qt drops the font inherited from the strip when a label's style sheet
        # is replaced, so hand the strip's font to the label explicitly.
        font = QFont(self.font())
        font.setBold(label is self._session_label)
        label.setFont(font)

    def _render_trial(self) -> None:
        if self._session is None or self._controller is None:
            self._trial_label.setText("")
            return
        manager = self._controller.trial_manager
        trial = manager.current_trial
        if trial < 0:
            self._trial_label.setText(_NO_TRIALS)
        else:
            self._trial_label.setText(
                f"Trial {trial + 1} · block {manager.current_block + 1}"
            )

    def _render(self) -> None:
        bound = self._session is not None
        # With no session bound only "No session" shows, unless the last
        # session status was an error (e.g. a failed start), which must not vanish.
        if self._startup_notice:
            self._session_label.setText(self._startup_notice)
            self._set_style(self._session_label, _WARNING_STYLE)
        elif bound or self._session_text == STARTING_STATUS:
            # Unbound "Starting session…" must show: no session is bound yet.
            self._session_label.setText(self._session_text)
            self._set_style(self._session_label, _ERROR_STYLE if self._session_error else "")
        elif self._session_error:
            self._session_label.setText(self._session_text)
            self._set_style(self._session_label, _ERROR_STYLE)
        else:
            self._session_label.setText(_NO_SESSION)
            self._set_style(self._session_label, "")
        self._id_label.setText(
            (self._session.session_id or "") if self._session is not None else ""
        )
        self._render_trial()
        for label in (self._id_label, self._trial_label, self._recording_label):
            label.setVisible(bound)
        if not bound:
            self._recording_label.setText("")
            return
        if self._warning_active():
            # Keep a failed Start Recording visible while the warning is up.
            if self._recording_error:
                self._recording_label.setText(self._recording_text + _WARNING_SUFFIX)
            else:
                self._recording_label.setText(_WARNING_TEXT)
            self._set_style(self._recording_label, _WARNING_STYLE)
        else:
            self._recording_label.setText(self._recording_text)
            self._set_style(
                self._recording_label,
                _ERROR_STYLE if self._recording_error else ""
            )
