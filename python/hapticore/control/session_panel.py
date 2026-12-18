"""Session controls panel for the Hapticore Control Center."""

from __future__ import annotations

import importlib
import logging

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from hapticore.core.config import ExperimentConfig
from hapticore.session import SessionManager
from hapticore.tasks.base import BaseTask
from hapticore.tasks.controller import TaskController

logger = logging.getLogger(__name__)

STARTING_STATUS = "Starting session…"

_INPUT_EVENT_TYPES = frozenset({
    QEvent.Type.MouseButtonPress,
    QEvent.Type.MouseButtonRelease,
    QEvent.Type.MouseButtonDblClick,
    QEvent.Type.MouseMove,
    QEvent.Type.KeyPress,
    QEvent.Type.KeyRelease,
    QEvent.Type.Wheel,
    QEvent.Type.TouchBegin,
    QEvent.Type.TouchUpdate,
    QEvent.Type.TouchEnd,
    QEvent.Type.TouchCancel,
})


class _InputBlocker(QObject):
    """Application-wide event filter that discards user input events."""

    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:  # noqa: N802
        return a1 is not None and a1.type() in _INPUT_EVENT_TYPES


class SessionPanel(QWidget):
    """Widget for managing session and trial lifecycle."""

    session_started = pyqtSignal()
    session_stopped = pyqtSignal()
    trials_started = pyqtSignal()
    trials_stopped = pyqtSignal()
    status_changed = pyqtSignal(str, bool)  # text, is_error
    startup_notice = pyqtSignal(str)  # "" when there is no notice

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._session: SessionManager | None = None
        self._controller: TaskController | None = None
        self._task: BaseTask | None = None
        self._tick_timer: QTimer | None = None
        self._is_starting = False
        self._last_notice = ""

        layout = QVBoxLayout(self)

        # Button row
        btn_row = QHBoxLayout()
        self._start_trials_btn = QPushButton("Start Trials")
        self._start_trials_btn.setEnabled(False)
        btn_row.addWidget(self._start_trials_btn)

        self._stop_block_btn = QPushButton("Stop After Block")
        self._stop_block_btn.setEnabled(False)
        btn_row.addWidget(self._stop_block_btn)

        self._stop_trial_btn = QPushButton("Stop After Trial")
        self._stop_trial_btn.setEnabled(False)
        btn_row.addWidget(self._stop_trial_btn)

        self._stop_session_btn = QPushButton("Stop Session")
        self._stop_session_btn.setEnabled(False)
        btn_row.addWidget(self._stop_session_btn)

        layout.addLayout(btn_row)

        # Connect buttons
        self._start_trials_btn.clicked.connect(self._on_start_trials)
        self._stop_block_btn.clicked.connect(self._on_stop_after_block)
        self._stop_trial_btn.clicked.connect(self._on_stop_after_trial)
        self._stop_session_btn.clicked.connect(self.stop_session)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def start_session(self, config: ExperimentConfig) -> None:
        """Create the session infrastructure but do NOT start trials.

        Replicates the setup portion of ``_run()`` in ``cli/__init__.py``.
        """
        if self._session is not None:
            logger.warning("start_session() called while session already active — ignoring")
            return

        # Import the task class
        task_class_path = config.task.task_class
        if "." not in task_class_path:
            message = f"Error: task_class must be a dotted path, got {task_class_path!r}"
            logger.error(message)
            self._set_status(message, is_error=True)
            return

        try:
            module_path, class_name = task_class_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            task_cls = getattr(module, class_name)
            task: BaseTask = task_cls()
        except Exception as exc:
            logger.exception("Error importing or constructing task %s", task_class_path)
            self._set_status(f"Error: {exc}", is_error=True)
            return

        self._is_starting = True
        self._last_notice = ""
        app = QApplication.instance()
        blocker = _InputBlocker()
        if app is not None:
            app.installEventFilter(blocker)
        try:
            self._start_session(config, task)
        finally:
            if app is not None:
                # Flush input queued since the last progress callback so the
                # filter drops it instead of delivering it after removal.
                QApplication.processEvents()
                app.removeEventFilter(blocker)
            self.startup_notice.emit("")
            self._is_starting = False

    def _on_startup_progress(self, notice: str | None) -> None:
        """Emit changed notices, then repaint.

        User input delivered here is discarded by the ``_InputBlocker`` filter.
        """
        text = notice or ""
        if text != self._last_notice:
            self._last_notice = text
            self.startup_notice.emit(text)
        QApplication.processEvents()

    def _start_session(self, config: ExperimentConfig, task: BaseTask) -> None:
        session: SessionManager | None = None
        controller: TaskController | None = None
        try:
            self._set_status(STARTING_STATUS)
            session = SessionManager(config)
            session.start(on_progress=self._on_startup_progress)

            controller = TaskController(
                task=task,
                haptic=session.haptic,
                display=session.display,
                sync=session.sync,
                audio=session.audio,
                event_publisher=session.publisher,
                trial_manager=session.trial_manager,
                params=dict(config.task.params) if config.task.params else None,
                poll_rate_hz=1000.0,
                param_rng=session.param_rng,
            )
            controller.setup()
        except Exception as exc:
            logger.exception("Error during session start")
            if controller is not None:
                try:
                    controller.teardown()
                except Exception:
                    logger.exception("Error during controller teardown in cleanup")
            if session is not None:
                try:
                    session.stop()
                except Exception:
                    logger.exception("Error during session stop in cleanup")
            self._session = None
            self._controller = None
            self._task = None
            self._set_status(f"Error: {exc}", is_error=True)
            return

        self._session = session
        self._controller = controller
        self._task = task

        self._start_trials_btn.setEnabled(True)
        self._stop_block_btn.setEnabled(False)
        self._stop_trial_btn.setEnabled(False)
        self._stop_session_btn.setEnabled(True)
        self._set_status("Session ready")
        self.session_started.emit()

    @property
    def is_starting(self) -> bool:
        """True from just before ``session.start()`` until ``start_session`` returns."""
        return self._is_starting

    @property
    def session(self) -> SessionManager | None:
        """The active SessionManager, or None."""
        return self._session

    @property
    def controller(self) -> TaskController | None:
        """The active TaskController, or None."""
        return self._controller

    @property
    def task(self) -> BaseTask | None:
        """The active task instance, or None."""
        return self._task

    def _set_status(self, text: str, *, is_error: bool = False) -> None:
        self.status_changed.emit(text, is_error)

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def _on_start_trials(self) -> None:
        """Start (or restart) trials within the current session."""
        if self._controller is None:
            return
        self._controller.trial_manager.clear_stop_request()
        try:
            started = self._controller.start_first_trial()
        except Exception:
            logger.exception("Error starting first trial — stopping session")
            self.stop_session()
            self._set_status("Error: could not start trials (see log)", is_error=True)
            return
        if not started:
            self._set_status("No more trials to run")
            return
        self._tick_timer = QTimer(self)
        self._tick_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start(max(1, round(1000 / self._controller.poll_rate_hz)))
        self._start_trials_btn.setEnabled(False)
        self._stop_block_btn.setEnabled(True)
        self._stop_trial_btn.setEnabled(True)
        self._stop_session_btn.setEnabled(True)
        self._set_status("Trials running")
        self.trials_started.emit()

    def _on_tick(self) -> None:
        """Called by QTimer at poll_rate_hz."""
        if self._controller is None:
            return
        try:
            still_running = self._controller.tick()
        except Exception:
            logger.exception("Error during tick — stopping session")
            self.stop_session()
            self._set_status("Error: tick failed (see log)", is_error=True)
            return
        if not still_running:
            stop_reason = self._controller.stop_reason
            if stop_reason is not None:
                self._stop_trials(stop_reason, is_error=True)
            else:
                self._stop_trials("Complete")

    def _on_stop_after_block(self) -> None:
        if self._controller is not None:
            self._controller.trial_manager.request_stop(after="block")
            self._stop_block_btn.setEnabled(False)
            self._stop_trial_btn.setEnabled(False)
            self._set_status("Stopping (after block)…")

    def _on_stop_after_trial(self) -> None:
        if self._controller is not None:
            self._controller.trial_manager.request_stop(after="trial")
            self._stop_block_btn.setEnabled(False)
            self._stop_trial_btn.setEnabled(False)
            self._set_status("Stopping (after trial)…")

    def _stop_trials(self, reason: str, *, is_error: bool = False) -> None:
        """Stop the tick timer and update UI. Session stays alive."""
        if self._tick_timer is not None:
            self._tick_timer.stop()
            self._tick_timer = None
        self._start_trials_btn.setEnabled(True)
        self._stop_block_btn.setEnabled(False)
        self._stop_trial_btn.setEnabled(False)
        self._stop_session_btn.setEnabled(True)
        self._set_status(reason, is_error=is_error)
        self.trials_stopped.emit()

    def stop_session(self) -> None:
        """Tear down everything: stop trials if running, then end the session."""
        # Stop tick timer if trials are running
        trials_were_running = self._tick_timer is not None
        if self._tick_timer is not None:
            self._tick_timer.stop()
            self._tick_timer = None

        # Stop recording if active (CC-C.3 may have started it)
        if self._session is not None and self._session.is_recording:
            try:
                self._session.stop_recording()
            except Exception:
                logger.exception("Error stopping recording during session stop")

        # Teardown controller
        if self._controller is not None:
            try:
                self._controller.teardown()
            except Exception:
                logger.exception("Error during controller teardown")

        # Stop session
        if self._session is not None:
            try:
                self._session.stop()
            except Exception:
                logger.exception("Error during session stop")

        # Clear all refs
        self._controller = None
        self._session = None
        self._task = None

        # Update UI
        self._start_trials_btn.setEnabled(False)
        self._stop_block_btn.setEnabled(False)
        self._stop_trial_btn.setEnabled(False)
        self._stop_session_btn.setEnabled(False)
        self._set_status("Stopped")
        if trials_were_running:
            self.trials_stopped.emit()
        self.session_stopped.emit()
