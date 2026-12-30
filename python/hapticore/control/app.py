"""Main window and entry point for the Hapticore Control Center."""

from __future__ import annotations

import logging
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import cast

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QScrollArea,
    QScrollBar,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from hapticore.control.config_panel import ConfigPanel
from hapticore.control.notes_panel import NotesPanel
from hapticore.control.params_panel import ParamsPanel
from hapticore.control.recording_panel import RecordingPanel
from hapticore.control.session_panel import SessionPanel
from hapticore.control.status_strip import ElidedLabel, StatusStrip
from hapticore.core.config import ExperimentConfig

logger = logging.getLogger(__name__)

_DEFAULT_WIDTH = 1200
_UNEXPECTED_ERROR_TEXT = "Error: unexpected error (see log)"


class ControlCenterWindow(QMainWindow):
    """Main window for the Hapticore Control Center."""

    def __init__(self, configs_root: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle("Hapticore Control Center")

        central = QWidget()
        self.setCentralWidget(central)
        central_layout = QVBoxLayout(central)
        central_layout.setContentsMargins(0, 0, 0, 0)
        central_layout.setSpacing(0)

        self.status_strip = StatusStrip()
        central_layout.addWidget(self.status_strip)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        central_layout.addWidget(self.splitter, 1)

        # Left pane: scrollable column of session-level groups
        self.left_scroll = QScrollArea()
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        container = QWidget()
        layout = QVBoxLayout(container)
        self.left_scroll.setWidget(container)
        self.splitter.addWidget(self.left_scroll)

        # Configuration panel, with a header that shows a summary when collapsed
        config_box = QGroupBox("Configuration")
        config_box_layout = QVBoxLayout(config_box)
        header_row = QHBoxLayout()
        self.config_toggle = QToolButton()
        self.config_toggle.setCheckable(True)
        self.config_toggle.setChecked(True)
        header_row.addWidget(self.config_toggle)
        self.config_summary = ElidedLabel()
        header_row.addWidget(self.config_summary, 1)
        config_box_layout.addLayout(header_row)
        self.config_panel = ConfigPanel(configs_root=configs_root)
        config_box_layout.addWidget(self.config_panel)
        layout.addWidget(config_box)
        self.config_toggle.toggled.connect(self._set_config_expanded)
        self._set_config_expanded(True)

        # Session Controls panel
        self.session_group = QGroupBox("Session Controls")
        session_layout = QVBoxLayout(self.session_group)
        self.session_panel = SessionPanel()
        session_layout.addWidget(self.session_panel)
        layout.addWidget(self.session_group)

        # Recording panel
        self.recording_group = QGroupBox("Recording")
        self.recording_group.setEnabled(False)
        recording_layout = QVBoxLayout(self.recording_group)
        self.recording_panel = RecordingPanel()
        recording_layout.addWidget(self.recording_panel)
        layout.addWidget(self.recording_group)

        # Epochs placeholder
        self.epochs_group = QGroupBox("Epochs (reserved)")
        self.epochs_group.setEnabled(False)
        epochs_layout = QVBoxLayout(self.epochs_group)
        epochs_layout.addWidget(QLabel("Epoch controls will go here."))
        layout.addWidget(self.epochs_group)

        # Notes panel; takes any leftover height
        self.notes_group = QGroupBox("Notes")
        self.notes_group.setEnabled(False)
        notes_layout = QVBoxLayout(self.notes_group)
        self.notes_panel = NotesPanel()
        notes_layout.addWidget(self.notes_panel)
        layout.addWidget(self.notes_group, 1)

        # Right pane: Parameters at full height
        self.params_group = QGroupBox("Parameters")
        self.params_group.setEnabled(False)
        params_layout = QVBoxLayout(self.params_group)
        self.params_panel = ParamsPanel()
        params_layout.addWidget(self.params_panel)
        self.splitter.addWidget(self.params_group)

        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)

        # Size the left pane to its contents: the container's minimum width plus
        # the vertical scrollbar (showing or not) and the frame.
        left_width = (
            container.minimumSizeHint().width()
            + cast(QScrollBar, self.left_scroll.verticalScrollBar()).sizeHint().width()
            + 2 * self.left_scroll.frameWidth()
        )
        self.left_scroll.setMinimumWidth(left_width)
        self.splitter.setSizes([left_width, _DEFAULT_WIDTH - left_width])
        self.resize(_DEFAULT_WIDTH, 900)

        # Wire config panel signals
        self.config_panel.start_session_btn.clicked.connect(self._on_start_session)
        self.config_panel.config_validated.connect(self._on_config_validated)

        # Wire session panel signals
        self.session_panel.session_started.connect(self._on_session_started)
        self.session_panel.session_stopped.connect(self._on_session_stopped)
        self.session_panel.trials_started.connect(
            lambda: self.status_strip.set_trials_running(True)
        )
        self.session_panel.trials_stopped.connect(
            lambda: self.status_strip.set_trials_running(False)
        )

        # Wire status text to the strip
        self.session_panel.status_changed.connect(self.status_strip.set_session_status)
        self.session_panel.startup_notice.connect(self.status_strip.set_startup_notice)
        self.recording_panel.status_changed.connect(self.status_strip.set_recording_status)

    def closeEvent(self, a0: QCloseEvent | None) -> None:
        """Close directly with no session; otherwise confirm and stop it first."""
        if a0 is None:
            return
        if self.session_panel.is_starting:
            a0.ignore()  # startup cannot be cancelled; wait for it to finish
            return
        if self.session_panel.session is None:
            a0.accept()
            return
        answer = QMessageBox.question(
            self,
            "Session running",
            "A session is running. Stop it and quit?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.session_panel.stop_session()
            a0.accept()
        else:
            a0.ignore()

    def _on_config_validated(self, config: ExperimentConfig) -> None:
        """Enable the Start Session button when a config is validated."""
        self.config_panel.start_session_btn.setEnabled(True)

    def _on_start_session(self) -> None:
        """Kick off a new session using the currently validated config."""
        config = self.config_panel.validated_config
        if config is None:
            return
        self.config_panel.start_session_btn.setEnabled(False)
        self.session_panel.start_session(config)
        # Re-enable if start failed (session_started was not emitted)
        if self.session_panel.session is None:
            self.config_panel.start_session_btn.setEnabled(True)

    def _set_config_expanded(self, expanded: bool) -> None:
        """Show the full config panel, or only the one-line summary."""
        self.config_panel.setVisible(expanded)
        self.config_summary.setVisible(not expanded)
        self.config_toggle.setText("Hide" if expanded else "Show")
        if not expanded:
            self.config_summary.setText(self.config_panel.summary_text())

    def _on_session_started(self) -> None:
        """Lock the config panel, collapse it, and enable the other control groups."""
        self.config_panel.set_editable(False)
        self.config_toggle.setChecked(False)
        self._set_config_expanded(False)  # refresh summary even if already collapsed
        self.status_strip.set_session(
            self.session_panel.session, self.session_panel.controller,
        )
        self.recording_group.setEnabled(True)
        self.recording_panel.set_session(
            self.session_panel.session, self.session_panel.controller,
        )
        self.params_panel.set_controller(self.session_panel.controller)
        self.params_group.setEnabled(True)
        self.notes_panel.set_session(
            self.session_panel.session, self.session_panel.controller,
        )
        self.notes_group.setEnabled(True)

    def _on_session_stopped(self) -> None:
        """Unlock and expand the config panel; disable the other control groups."""
        self.config_panel.set_editable(True)
        self.config_toggle.setChecked(True)
        self.status_strip.set_session(None, None)
        self.config_panel.start_session_btn.setEnabled(True)
        self.recording_group.setEnabled(False)
        self.recording_panel.set_session(None, None)
        self.params_panel.set_controller(None)
        self.params_group.setEnabled(False)
        self.notes_panel.set_session(None, None)
        self.notes_group.setEnabled(False)


def make_excepthook(
    window: ControlCenterWindow,
) -> Callable[[type[BaseException], BaseException, TracebackType | None], None]:
    """Build a ``sys.excepthook`` that keeps the Control Center alive.

    ``KeyboardInterrupt`` and ``SystemExit`` stop the session (if any) and quit.
    Any other exception is logged once per distinct origin and shown in the
    status strip; the session keeps running.
    """
    seen: set[tuple[type[BaseException], str, int]] = set()

    def hook(
        exc_type: type[BaseException],
        exc: BaseException,
        tb: TracebackType | None,
    ) -> None:
        if issubclass(exc_type, (KeyboardInterrupt, SystemExit)):
            # Teardown can take seconds; ignore further Ctrl+C so it can't be
            # interrupted halfway. The app is quitting, so don't restore it.
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            if window.session_panel.session is not None:
                window.session_panel.stop_session()
            QApplication.quit()
            return
        innermost = tb
        while innermost is not None and innermost.tb_next is not None:
            innermost = innermost.tb_next
        if innermost is not None:
            key = (
                exc_type,
                innermost.tb_frame.f_code.co_filename,
                innermost.tb_lineno,
            )
        else:
            key = (exc_type, "", 0)
        if key not in seen:
            seen.add(key)
            logger.error(
                "Unexpected exception in Control Center",
                exc_info=(exc_type, exc, tb),
            )
        window.status_strip.set_session_status(_UNEXPECTED_ERROR_TEXT, True)

    return hook


def run_control_center(configs_root: Path | None = None) -> int:
    """Launch the Hapticore Control Center and block until closed."""
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Hapticore Control Center")
    window = ControlCenterWindow(configs_root=configs_root)
    window.show()
    previous_hook = sys.excepthook
    sys.excepthook = make_excepthook(window)
    try:
        return app.exec()
    finally:
        sys.excepthook = previous_hook
