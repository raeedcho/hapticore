"""SessionManager — recording orchestration and session lifecycle.

Owns all session infrastructure: ZMQ context, EventPublisher,
session-specific ZMQ addresses, mouse queue, hardware factories
(haptic, display, sync), recording subprocess lifecycle, session
directory, and session receipt.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime
import logging
import multiprocessing
import multiprocessing.queues
import multiprocessing.synchronize
import random
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import numpy as np
import zmq

from hapticore.audio import make_audio_interface
from hapticore.core.config import ExperimentConfig, ZMQConfig
from hapticore.core.interfaces import (
    AudioInterface,
    DisplayInterface,
    HapticInterface,
    SyncInterface,
)
from hapticore.core.log_setup import attach_file_handler, detach_handler
from hapticore.core.messages import TOPIC_SESSION, SessionControl, serialize
from hapticore.core.messaging import EventPublisher
from hapticore.dashboard import _spawn_ctx
from hapticore.dashboard.status_dashboard import StatusDashboardProcess
from hapticore.dashboard.workspace_mirror import WorkspaceMirrorProcess
from hapticore.data_format import DATA_FORMAT_VERSION
from hapticore.datalog import DataLoggerProcess
from hapticore.display import make_display_interface
from hapticore.haptic import make_haptic_interface
from hapticore.recording.ripple_process import RippleProcess
from hapticore.session.receipt_io import (
    clock_pair,
    clock_pair_json,
    write_json_atomic,
)
from hapticore.software import collect_software_info
from hapticore.sync import make_sync_interface
from hapticore.tasks.base import ParamSpec
from hapticore.tasks.trial_manager import TrialManager

logger = logging.getLogger(__name__)

# Time to wait for RippleProcess to open the xipppy connection and subscribe
# to ZMQ before declaring it ready.
_RIPPLE_READY_TIMEOUT_S = 10.0

# Polling interval when waiting for RippleProcess to become ready.
_RIPPLE_READY_POLL_INTERVAL_S = 0.1

# Brief grace period after readiness for ZMQ subscription propagation.
_RIPPLE_SUBSCRIPTION_GRACE_S = 0.05

# Session-level experimenter notes file, written by SessionManager.add_note().
_NOTES_FILE_NAME = "notes.tsv"
_NOTES_HEADER = "timestamp_s\ttime_utc\ttrial_number\tsegment\ttext\n"

# Shutdown timeouts.
_RIPPLE_SHUTDOWN_TIMEOUT_S = 5.0
_RIPPLE_TERMINATE_JOIN_TIMEOUT_S = 2.0

# DataLoggerProcess timeouts.
_DATA_LOGGER_READY_TIMEOUT_S = 5.0
_DATA_LOGGER_READY_POLL_INTERVAL_S = 0.1
_DATA_LOGGER_HANDSHAKE_INTERVAL_S = 0.01
_DATA_LOGGER_SHUTDOWN_TIMEOUT_S = 3.0
_DATA_LOGGER_TERMINATE_JOIN_TIMEOUT_S = 2.0

# WorkspaceMirrorProcess timeouts.
_WORKSPACE_MIRROR_READY_TIMEOUT_S = 10.0  # PsychoPy window creation can be slow
_WORKSPACE_MIRROR_READY_POLL_INTERVAL_S = 0.1
_WORKSPACE_MIRROR_SUBSCRIPTION_GRACE_S = 0.05
_WORKSPACE_MIRROR_SHUTDOWN_TIMEOUT_S = 5.0
_WORKSPACE_MIRROR_TERMINATE_JOIN_TIMEOUT_S = 2.0

# StatusDashboardProcess timeouts.
_STATUS_DASHBOARD_READY_TIMEOUT_S = 10.0
_STATUS_DASHBOARD_READY_POLL_INTERVAL_S = 0.1
_STATUS_DASHBOARD_SUBSCRIPTION_GRACE_S = 0.05
_STATUS_DASHBOARD_SHUTDOWN_TIMEOUT_S = 5.0
_STATUS_DASHBOARD_TERMINATE_JOIN_TIMEOUT_S = 2.0


# Random stream indices derived from the session seed (ADR-018).
_TRIAL_ORDER_STREAM = 0
_PARAM_STREAM = 1


def _stream_seed(seed: int, stream: int) -> int:
    """Derive the seed for random stream ``stream`` from the session seed."""
    seq = np.random.SeedSequence(seed, spawn_key=(stream,))
    return int(seq.generate_state(1, np.uint64)[0])


@dataclasses.dataclass
class RecordingSegment:
    """State for an active recording segment.

    Created by ``SessionManager.start_recording()``, read by
    ``stop_recording()`` and ``_write_segment_receipt()``, then
    discarded (set to None).
    """

    label: str
    directory: Path
    active_params: dict[str, Any]
    start_utc: datetime.datetime
    start_trial: int
    start_monotonic_s: float
    trellis_file_name_base: str | None = None

    def to_metadata(
        self,
        end_utc: datetime.datetime | None = None,
        end_trial: int | None = None,
    ) -> dict[str, Any]:
        """Build metadata dict for the receipts.

        Without ``end_utc`` and ``end_trial`` (the segment is still
        recording), the fields known only at stop are ``None``.
        """
        return {
            "label": self.label,
            "path": str(self.directory),
            "timing": {
                "start_utc": self.start_utc.isoformat(),
                "end_utc": end_utc.isoformat() if end_utc is not None else None,
                "duration_s": (
                    (end_utc - self.start_utc).total_seconds()
                    if end_utc is not None else None
                ),
            },
            "trial_range": [self.start_trial, end_trial],
            "active_params": self.active_params,
        }


class SessionManager:
    """Orchestrates all session infrastructure and lifecycle.

    Lifecycle methods map to distinct phases:

    - ``start()`` / ``__enter__``: Create ZMQ infrastructure, launch
      hardware interfaces (haptic, display, sync) via ExitStack, launch
      recording subprocesses (RippleProcess if configured), create session
      directory, wait for process readiness.
    - ``start_recording()``: Publish start_sync, start_camera_trigger,
      start_recording to the event bus. SyncProcess and RippleProcess
      act on these.
    - ``stop_recording()``: Publish stops in reverse order.
    - ``stop()`` / ``__exit__``: Shut down recording subprocesses,
      close hardware interfaces, clean up ZMQ infrastructure, write
      session receipt JSON.

    Separating process lifecycle from recording lifecycle supports
    test-before-record workflows: start() launches everything, the
    experimenter runs test trials, then start_recording() begins the
    real session.

    Args:
        config: The full ExperimentConfig (needed for subject info,
            recording config, and config snapshot in the receipt).
        xipppy_module: Optional fake xipppy module for testing.
    """

    def __init__(
        self,
        config: ExperimentConfig,
        *,
        xipppy_module: ModuleType | None = None,
    ) -> None:
        # Resolve the effective seed and keep a copy of the config that
        # carries it, so receipts record it. The caller's config is never
        # mutated: the control center reuses one config across sessions.
        seed = config.task.seed
        if seed is None:
            seed = secrets.randbits(32)
        self._config = config.model_copy(
            update={"task": config.task.model_copy(update={"seed": seed})},
        )
        self._xipppy_module = xipppy_module

        try:
            self._trial_manager = TrialManager(
                conditions=self._config.task.conditions,
                block_size=self._config.task.block_size,
                num_blocks=self._config.task.num_blocks,
                randomization=self._config.task.randomization,
                seed=_stream_seed(seed, _TRIAL_ORDER_STREAM),
            )
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Invalid task config for TrialManager: {exc}") from exc

        self._param_rng = random.Random(_stream_seed(seed, _PARAM_STREAM))

        # Infrastructure — created in start()
        self._zmq_config: ZMQConfig | None = None
        self._ctx: zmq.Context[Any] | None = None
        self._publisher: EventPublisher | None = None
        self._mouse_queue: multiprocessing.queues.Queue[tuple[float, float]] | None = None
        self._exit_stack: contextlib.ExitStack | None = None

        # Interfaces — available after start()
        self._haptic: HapticInterface | None = None
        self._display: DisplayInterface | None = None
        self._sync: SyncInterface | None = None
        self._audio: AudioInterface | None = None

        self._session_id: str | None = None
        self._session_dir: Path | None = None
        self._log_stack: contextlib.ExitStack | None = None
        self._start_utc: datetime.datetime | None = None
        self._start_monotonic_s: float | None = None
        self._stop_clock: tuple[float, datetime.datetime] | None = None
        self._software: dict[str, Any] | None = None
        self._running: bool = False

        self._segments: list[dict[str, Any]] = []
        self._segment_counter: int = 0
        self._current_segment: RecordingSegment | None = None

        self._ripple_proc: RippleProcess | None = None
        self._ripple_proc_started: bool = False

        self._data_logger_proc: DataLoggerProcess | None = None
        self._data_logger_started: bool = False

        self._workspace_mirror_proc: WorkspaceMirrorProcess | None = None
        self._workspace_mirror_started: bool = False

        self._status_dashboard_proc: StatusDashboardProcess | None = None
        self._status_dashboard_started: bool = False

        # Startup-progress callback, set only while start() runs.
        self._on_progress: Callable[[str | None], None] | None = None

    # -- Process lifecycle --------------------------------------------------

    def start(
        self, *, on_progress: Callable[[str | None], None] | None = None,
    ) -> None:
        """Start all session infrastructure and recording subprocesses.

        1. Validate backend compatibility.
        2. Generate session_id and create session directory tree.
        3. Create ZMQ context and EventPublisher.
        4. Create mouse queue if dhd.mouse_input is enabled.
        5. Enter hardware factories (haptic, display, sync) via ExitStack.
        6. If config.recording.ripple is not None: start RippleProcess
           with ready_event, wait with polling loop, ZMQ grace period.
        7. (Data logging has no session-long process: each recording
           segment starts its own DataLoggerProcess in start_recording(),
           and stop_recording() stops it.)
        8. Record session start time.

        ``on_progress`` is called with a notice string or ``None`` ("still
        starting") at least every 0.5 s during startup waits. It is held
        only for the duration of this call and passed to each factory.
        """
        self._on_progress = on_progress
        try:
            self._start(on_progress)
        finally:
            self._on_progress = None

    def _start(self, on_progress: Callable[[str | None], None] | None) -> None:
        # Validate backend compatibility before launching anything.
        if (
            self._config.haptic.backend == "dhd"
            and self._config.haptic.dhd is not None
            and self._config.haptic.dhd.mouse_input
            and self._config.display.backend != "psychopy"
        ):
            raise ValueError(
                "haptic.dhd.mouse_input=True requires display.backend='psychopy' "
                "(mouse position comes from the PsychoPy window)."
            )

        self._software = collect_software_info()
        self._stop_clock = None
        self._session_id = self._build_session_id()
        self._session_dir = self._create_session_dirs()
        (self._session_dir / _NOTES_FILE_NAME).write_text(_NOTES_HEADER, encoding="utf-8")

        # Per-session main.log, attached before any child process starts.
        # Held in its own ExitStack so it is released after everything else,
        # including the teardown and start-failure paths below.
        self._log_stack = contextlib.ExitStack()
        log_handler = attach_file_handler(self._session_dir / "logs", "main")
        if log_handler is not None:
            self._log_stack.callback(detach_handler, log_handler)

        # Hardware factories via ExitStack (exits in reverse on stop)
        self._exit_stack = contextlib.ExitStack()
        try:
            # ZMQ infrastructure
            self._zmq_config = self._build_zmq_config()
            self._ctx = zmq.Context()
            self._publisher = EventPublisher(
                self._ctx, self._zmq_config.event_pub_address,
            )

            # Mouse queue for dhd.mouse_input
            self._mouse_queue = self._create_mouse_queue()

            self._haptic = self._exit_stack.enter_context(
                make_haptic_interface(
                    self._config.haptic, self._zmq_config,
                    context=self._ctx, mouse_queue=self._mouse_queue,
                    log_dir=self._session_dir / "logs",
                    on_progress=on_progress,
                )
            )
            self._display = self._exit_stack.enter_context(
                make_display_interface(
                    self._config.display, self._zmq_config,
                    publisher=self._publisher, mouse_queue=self._mouse_queue,
                    log_dir=self._session_dir / "logs",
                    on_progress=on_progress,
                )
            )

            # Warn if dashboard screen collides with rig display screen.
            if (
                self._config.dashboard is not None
                and self._config.display.backend == "psychopy"
                and self._config.dashboard.screen == self._config.display.screen
            ):
                logger.warning(
                    "Dashboard and display are both on screen %d. "
                    "Both PsychoPy windows will fight for the same X screen.",
                    self._config.dashboard.screen,
                )

            # Start workspace mirror after rig display is up, so both
            # PsychoPy windows don't race to create X11 contexts simultaneously.
            if (
                self._config.dashboard is not None
                and self._config.display.backend == "psychopy"
            ):
                self._start_workspace_mirror()

            # Start status dashboard (Qt only — no PsychoPy, works with mock backend).
            if (
                self._config.dashboard is not None
                and self._config.dashboard.status_enabled
            ):
                self._start_status_dashboard()

            self._sync = self._exit_stack.enter_context(
                make_sync_interface(
                    self._config.sync, self._zmq_config,
                    publisher=self._publisher,
                    log_dir=self._session_dir / "logs",
                    on_progress=on_progress,
                )
            )

            self._audio = self._exit_stack.enter_context(
                make_audio_interface(
                    self._config.audio, publisher=self._publisher,
                )
            )

            if self._config.recording.ripple is not None:
                self._start_ripple_process()

            self._start_monotonic_s, self._start_utc = clock_pair()
            self._write_session_receipt(complete=False)

        except Exception:
            logger.exception("Session start failed")
            try:
                if self._exit_stack is not None:
                    self._exit_stack.close()
                    self._exit_stack = None
            finally:
                self._haptic = None
                self._display = None
                self._sync = None
                self._audio = None
                try:
                    self._stop_workspace_mirror()
                    self._stop_status_dashboard()
                    self._cleanup_zmq()
                finally:
                    self._close_log_stack()
            raise

        self._running = True
        logger.info("Session started: %s -> %s", self._session_id, self._session_dir)

    def stop(self) -> None:
        """Shut down hardware interfaces, recording subprocesses, and ZMQ.

        1. If recording is active, call stop_recording() first.
        2. Shut down DataLoggerProcess.
        3. Shut down RippleProcess.
        4. Close hardware interface ExitStack (haptic, display, sync).
        5. Rewrite the session receipt as complete.
        6. Clean up interface refs, ZMQ publisher and context.

        Uses try/finally so that interface refs and ZMQ infrastructure are
        always cleared even if ExitStack.close() or receipt writing raises.
        """
        try:
            if self._current_segment is not None:
                self.stop_recording()

            self._stop_workspace_mirror()
            self._stop_status_dashboard()
            self._stop_data_logger()
            self._stop_ripple_process()

            if self._exit_stack is not None:
                self._exit_stack.close()
                self._exit_stack = None

            if self._session_dir is not None:
                self._stop_clock = clock_pair()
                self._write_session_receipt(complete=True)
        finally:
            self._running = False
            self._haptic = None
            self._display = None
            self._sync = None
            self._audio = None
            try:
                self._cleanup_zmq()
            finally:
                self._close_log_stack()

    def add_note(self, text: str, *, trial_number: int) -> None:
        """Append a timestamped experimenter note to ``notes.tsv``.

        The file is opened, written and closed per call, so the note is on
        disk before this returns. ``trial_number`` uses the numbering of
        ``trials.tsv`` (-1 before the first trial). The segment column holds
        the active recording segment's label, blank when not recording.

        Raises:
            ValueError: ``text`` is blank after stripping.
            RuntimeError: no session is running.
            OSError: the write failed.
        """
        if not text.strip():
            raise ValueError("Note text is empty")
        if not self._running or self._session_dir is None:
            raise RuntimeError("Cannot add a note: no session is running")
        flat = text.strip().replace("\t", " ").replace("\r", " ").replace("\n", " ")
        segment = self.current_segment_label or ""
        time_utc = datetime.datetime.now(datetime.UTC).isoformat()
        row = f"{time.monotonic()}\t{time_utc}\t{trial_number}\t{segment}\t{flat}\n"
        with (self._session_dir / _NOTES_FILE_NAME).open(
            "a", encoding="utf-8", newline="",
        ) as f:
            f.write(row)
        logger.info("Note (trial %d, segment %r): %s", trial_number, segment, flat)

    def _close_log_stack(self) -> None:
        """Detach and close this session's main.log handler."""
        if self._log_stack is not None:
            self._log_stack.close()
            self._log_stack = None

    def __enter__(self) -> SessionManager:
        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.stop()

    # -- Recording lifecycle ------------------------------------------------

    def start_recording(
        self,
        segment_label: str | None = None,
        *,
        active_params: dict[str, Any] | None = None,
    ) -> None:
        """Begin a recording segment.

        Creates a segment directory with behavior/ and (if Ripple
        is configured) neural/ripple/ subdirectories. Starts
        DataLoggerProcess with segment-specific paths, then publishes
        session control messages to start sync, camera trigger, and
        recording.

        Args:
            segment_label: Label for this segment directory (e.g.,
                "seg-001", "baseline"). If None, auto-generates
                "seg-001", "seg-002", etc.
            active_params: Task parameter values at segment start. Used
                to populate the segment receipt so the segment can be
                analyzed in isolation even when params were changed in a
                prior segment. Defaults to None (written as {} in receipt).

        Raises:
            RuntimeError: If start() has not been called, or if
                recording is already active.
            ValueError: If a segment with this label already exists
                in this session (overwrite protection) or if the label is
                invalid (must be a simple directory name with no path)
            NotImplementedError: If granularity is 'block' or 'trial'.
        """
        if self._session_id is None or self._session_dir is None:
            raise RuntimeError(
                "SessionManager.start() must be called before start_recording()"
            )
        if self._current_segment is not None:
            raise RuntimeError(
                "Recording is already active. Call stop_recording() first."
            )
        granularity = self._config.recording.granularity
        if granularity != "session":
            raise NotImplementedError(
                f"Recording granularity {granularity!r} is not yet supported. "
                "Only 'session' granularity is currently implemented."
            )

        if segment_label is not None:
            if (
                "/" in segment_label
                or "\\" in segment_label
                or segment_label in (".", "..")
                or segment_label.startswith(".")
            ):
                raise ValueError(
                    f"Invalid segment label {segment_label!r}: must be a simple "
                    "directory name with no path separators or leading dots."
                )
        else:
            # Auto-generate segment label
            while True:
                self._segment_counter += 1
                segment_label = f"seg-{self._segment_counter:03d}"
                if not (self._session_dir / segment_label).exists():
                    break

        # Overwrite protection
        segment_dir = self._session_dir / segment_label
        if segment_dir.exists():
            raise ValueError(
                f"Segment directory already exists: {segment_dir}. "
                "Choose a different segment label."
            )

        # Create segment directory tree
        (segment_dir / "behavior").mkdir(parents=True)
        if self._config.recording.ripple is not None:
            (segment_dir / "neural" / "ripple").mkdir(parents=True)

        # Build Trellis file name pointing into segment's neural/ripple/
        trellis_file_name_base = self._build_trellis_file_name_base(
            segment_label=segment_label,
        )

        start_monotonic_s, start_utc = clock_pair()
        seg = RecordingSegment(
            label=segment_label,
            directory=segment_dir,
            active_params=dict(active_params) if active_params is not None else {},
            start_utc=start_utc,
            start_trial=self._trial_manager.current_trial,
            start_monotonic_s=start_monotonic_s,
            trellis_file_name_base=trellis_file_name_base,
        )

        # Write the receipt first, so a crash leaves the config snapshot and
        # event codes needed to decode the segment's files.
        self._write_segment_receipt(seg)

        # Start DataLoggerProcess for this segment
        segment_file_prefix = f"{self._session_id}_{segment_label}"
        if self._config.recording.data_logging_enabled:
            self._start_data_logger_for_segment(segment_dir, segment_file_prefix)

        self._current_segment = seg

        self._publish_session("start_sync")
        self._publish_session("start_camera_trigger")
        self._publish_session(
            "start_recording",
            {"file_name_base": trellis_file_name_base},
        )

        logger.info(
            "Recording started: segment=%s, file_name_base=%s",
            segment_label, trellis_file_name_base,
        )

    def stop_recording(self) -> None:
        """Stop the current recording segment.

        Publishes session control stop messages, records segment
        metadata, and stops DataLoggerProcess so files are flushed
        and closed.

        No-op if recording is not active (idempotent).
        """
        if self._current_segment is None:
            return

        seg = self._current_segment

        # Capture the logger's state before stopping it, so a logger that
        # died mid-segment is recorded in the receipt.
        logger_alive = self.data_logger_alive
        logger_exit_code: int | None = None
        if logger_alive is False and self._data_logger_proc is not None:
            logger_exit_code = self._data_logger_proc.exitcode
            logger.error(
                "DataLoggerProcess exited during segment %s (exit code: %s); "
                "behavior files for this segment may be incomplete.",
                seg.label, logger_exit_code,
            )

        self._publish_session("stop_recording")
        self._publish_session("stop_camera_trigger")
        self._publish_session("stop_sync")

        # Capture end state once — shared by receipt and metadata
        end_clock = clock_pair()
        end_utc = end_clock[1]
        end_trial = self._trial_manager.current_trial

        # Write segment receipt before stopping DataLoggerProcess
        try:
            self._write_segment_receipt(
                seg, end_clock, end_trial, logger_alive, logger_exit_code,
            )
        except Exception:
            logger.exception("Failed to write segment receipt")

        # Record segment metadata for the session receipt
        self._segments.append(seg.to_metadata(end_utc, end_trial))
        try:
            self._write_session_receipt(complete=False)
        except Exception:
            logger.exception("Failed to update session receipt")

        # Wait for DataLoggerProcess to exit after stop_recording so its
        # queued messages are written; shutdown is the fallback.
        self._stop_data_logger(wait_for_stop=True)

        logger.info("Recording stopped: segment=%s", seg.label)
        self._current_segment = None

    # -- Properties ---------------------------------------------------------

    @property
    def session_id(self) -> str | None:
        """The current session ID, or None if start() hasn't been called."""
        return self._session_id

    @property
    def session_dir(self) -> Path | None:
        """The current session directory, or None if start() hasn't been called."""
        return self._session_dir

    @property
    def data_logger_alive(self) -> bool | None:
        """Whether the current segment's logger process is still running.

        ``None`` when no segment is recording or data logging is disabled.
        """
        if self._current_segment is None:
            return None
        if not self._config.recording.data_logging_enabled:
            return None
        proc = self._data_logger_proc
        if proc is None or not self._data_logger_started:
            return None
        return proc.is_alive()

    @property
    def is_recording(self) -> bool:
        """Whether recording is currently active."""
        return self._current_segment is not None

    @property
    def segments(self) -> list[dict[str, Any]]:
        """List of completed segment metadata dicts."""
        return list(self._segments)

    @property
    def current_segment_label(self) -> str | None:
        """Label of the active recording segment, or None."""
        return self._current_segment.label if self._current_segment else None

    @property
    def current_segment_dir(self) -> Path | None:
        """Directory of the active recording segment, or None."""
        return self._current_segment.directory if self._current_segment else None

    @property
    def param_rng(self) -> random.Random:
        """Random stream for per-trial parameter draws (ADR-018 stream 1)."""
        return self._param_rng

    @property
    def trial_manager(self) -> TrialManager:
        """The session's TrialManager."""
        return self._trial_manager

    @property
    def haptic(self) -> HapticInterface:
        """The haptic interface. Available after start()."""
        if self._haptic is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._haptic

    @property
    def display(self) -> DisplayInterface:
        """The display interface. Available after start()."""
        if self._display is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._display

    @property
    def sync(self) -> SyncInterface:
        """The sync interface. Available after start()."""
        if self._sync is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._sync

    @property
    def audio(self) -> AudioInterface:
        """The audio interface. Available after start()."""
        if self._audio is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._audio

    @property
    def publisher(self) -> EventPublisher:
        """The event publisher. Available after start()."""
        if self._publisher is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._publisher

    @property
    def zmq_context(self) -> zmq.Context[Any]:
        """The ZMQ context. Available after start()."""
        if self._ctx is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._ctx

    @property
    def event_pub_address(self) -> str:
        """The ZMQ event publisher address. Available after start()."""
        if self._zmq_config is None:
            raise RuntimeError("SessionManager.start() must be called first")
        return self._zmq_config.event_pub_address

    # -- Internal -----------------------------------------------------------

    def _build_session_id(self) -> str:
        """Generate ses-{YYYYMMDD}_{NNN} by scanning existing dirs."""
        today = datetime.date.today().strftime("%Y%m%d")
        subject_dir = (
            self._config.recording.save_dir
            / f"sub-{self._config.subject.subject_id}"
        )
        pattern = re.compile(rf"^ses-{today}_(\d+)$")
        max_num = 0
        if subject_dir.exists():
            for entry in subject_dir.iterdir():
                m = pattern.match(entry.name)
                if m:
                    max_num = max(max_num, int(m.group(1)))
        return f"ses-{today}_{max_num + 1:03d}"

    def _build_zmq_config(self) -> ZMQConfig:
        """Create session-specific ZMQ addresses.

        Generates random IPC addresses so parallel sessions don't
        collide. For backend="dhd", overrides haptic addresses from
        the user's ZMQ config so the client finds an externally
        launched haptic server.
        """
        from hapticore.core.messaging import make_ipc_address
        zmq_cfg = ZMQConfig(
            event_pub_address=make_ipc_address("hc_evt"),
            haptic_state_address=make_ipc_address("hc_state"),
            haptic_command_address=make_ipc_address("hc_cmd"),
            display_event_address=make_ipc_address("hc_disp"),
            sync_event_address=make_ipc_address("hc_sync"),
        )
        if self._config.haptic.backend == "dhd":
            zmq_cfg = zmq_cfg.model_copy(update={
                "haptic_state_address": self._config.zmq.haptic_state_address,
                "haptic_command_address": self._config.zmq.haptic_command_address,
            })
        return zmq_cfg

    def _create_mouse_queue(
        self,
    ) -> multiprocessing.queues.Queue[tuple[float, float]] | None:
        """Create mouse queue if dhd.mouse_input is enabled."""
        if (
            self._config.haptic.backend == "dhd"
            and self._config.haptic.dhd is not None
            and self._config.haptic.dhd.mouse_input
        ):
            from multiprocessing import Queue as MpQueue
            return MpQueue(maxsize=4)
        return None

    def _cleanup_zmq(self) -> None:
        """Close publisher and ZMQ context."""
        if self._publisher is not None:
            self._publisher.close()
            self._publisher = None
        if self._ctx is not None:
            self._ctx.term()
            self._ctx = None
        self._zmq_config = None

    def _log_dir(self) -> Path | None:
        """Return ``{session_dir}/logs``, or None before the session dir exists."""
        if self._session_dir is None:
            return None
        return self._session_dir / "logs"

    def _create_session_dirs(self) -> Path:
        """Create the session directory. Returns the session_dir.

        Subdirectories (behavior/, neural/) are created per-segment
        in start_recording(), not at session level.
        """
        if self._session_id is None:
            raise RuntimeError("_create_session_dirs called before _build_session_id")
        session_dir = (
            self._config.recording.save_dir
            / f"sub-{self._config.subject.subject_id}"
            / self._session_id
        )
        session_dir.mkdir(parents=True, exist_ok=True)
        return session_dir

    def _build_trellis_file_name_base(
        self, *, segment_label: str | None = None,
    ) -> str:
        """Construct the file_name_base for xipppy.trial().

        Routes through the segment's neural/ripple/ directory so
        Trellis files are colocated with behavioral data in the
        standalone segment folder.
        """
        if self._session_id is None:
            raise RuntimeError("Cannot build Trellis path before start()")
        subject_id = self._config.subject.subject_id

        file_name = self._session_id
        segment_path = ""
        if segment_label is not None:
            file_name = f"{self._session_id}_{segment_label}"
            segment_path = f"{segment_label}/"

        session_relative = (
            f"sub-{subject_id}/{self._session_id}/"
            f"{segment_path}neural/ripple/{file_name}"
        )
        if self._config.recording.ripple is not None:
            trellis_data_dir = self._config.recording.ripple.trellis_data_dir
        else:
            trellis_data_dir = str(self._config.recording.save_dir)
        return f"{trellis_data_dir}/{session_relative}"

    def _start_ripple_process(self) -> None:
        """Start RippleProcess with readiness polling loop."""
        assert self._config.recording.ripple is not None
        assert self._zmq_config is not None
        ready_event = multiprocessing.Event()
        proc = RippleProcess(
            self._config.recording.ripple,
            self._zmq_config,
            xipppy_module=self._xipppy_module,
            ready_event=ready_event,
            log_dir=self._log_dir(),
        )
        self._ripple_proc = proc
        self._ripple_proc_started = False

        proc.start()
        self._ripple_proc_started = True

        try:
            deadline = time.monotonic() + _RIPPLE_READY_TIMEOUT_S
            while not ready_event.is_set():
                if self._on_progress is not None:
                    self._on_progress(None)
                if not proc.is_alive():
                    raise RuntimeError(
                        f"RippleProcess died during startup "
                        f"(exit code: {proc.exitcode}). Check that the "
                        f"Ripple Grapevine is reachable."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"RippleProcess started but did not become ready "
                        f"within {_RIPPLE_READY_TIMEOUT_S}s. The Ripple "
                        f"Grapevine may be unresponsive."
                    )
                ready_event.wait(timeout=min(_RIPPLE_READY_POLL_INTERVAL_S, remaining))
        except Exception:
            self._stop_ripple_process()
            raise

        # Brief grace period for ZMQ subscription propagation.
        time.sleep(_RIPPLE_SUBSCRIPTION_GRACE_S)
        logger.info("RippleProcess ready (pid=%d)", proc.pid)

    def _stop_ripple_process(self) -> None:
        """Shut down RippleProcess with the standard shutdown sequence."""
        if self._ripple_proc is None or not self._ripple_proc_started:
            return
        proc = self._ripple_proc
        proc.request_shutdown()
        proc.join(timeout=_RIPPLE_SHUTDOWN_TIMEOUT_S)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=_RIPPLE_TERMINATE_JOIN_TIMEOUT_S)
            if proc.is_alive():
                logger.warning(
                    "RippleProcess (pid=%d) still alive after "
                    "terminate(); may leak.",
                    proc.pid,
                )

    def _start_data_logger_for_segment(
        self, segment_dir: Path, file_prefix: str,
    ) -> None:
        """Start a DataLoggerProcess for a specific recording segment.

        Passes segment_dir as session_dir and file_prefix as session_id,
        so files land in segment_dir/behavior/{file_prefix}_events.tsv,
        etc.

        This method generalizes to any recording unit directory — manual
        segments, future automatic block/trial sub-units, etc.

        Stops any existing DataLoggerProcess from a previous segment first.
        """
        assert self._zmq_config is not None

        # Stop any leftover DataLoggerProcess from a previous segment
        self._stop_data_logger()

        ready_event: multiprocessing.synchronize.Event = multiprocessing.Event()
        subscribed_event: multiprocessing.synchronize.Event = multiprocessing.Event()
        proc = DataLoggerProcess(
            session_dir=segment_dir,
            session_id=file_prefix,
            zmq_config=self._zmq_config,
            ready_event=ready_event,
            subscribed_event=subscribed_event,
            log_dir=self._log_dir(),
            display_expected=self._config.display.backend == "psychopy",
            sync_expected=self._config.sync.backend == "teensy",
        )
        self._data_logger_proc = proc
        self._data_logger_started = False

        proc.start()
        self._data_logger_started = True

        try:
            deadline = time.monotonic() + _DATA_LOGGER_READY_TIMEOUT_S
            while not ready_event.is_set():
                if not proc.is_alive():
                    raise RuntimeError(
                        f"DataLoggerProcess died during startup "
                        f"(exit code: {proc.exitcode})."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"DataLoggerProcess started but did not become ready "
                        f"within {_DATA_LOGGER_READY_TIMEOUT_S}s."
                    )
                ready_event.wait(
                    timeout=min(_DATA_LOGGER_READY_POLL_INTERVAL_S, remaining),
                )

            # Files are open, but the logger's SUB may not have reached the
            # publisher yet. Publish a handshake until it receives one.
            while not subscribed_event.is_set():
                if not proc.is_alive():
                    raise RuntimeError(
                        f"DataLoggerProcess died during startup "
                        f"(exit code: {proc.exitcode})."
                    )
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        f"DataLoggerProcess became ready but did not receive "
                        f"messages within {_DATA_LOGGER_READY_TIMEOUT_S}s."
                    )
                self._publish_session("logger_handshake")
                subscribed_event.wait(timeout=_DATA_LOGGER_HANDSHAKE_INTERVAL_S)
        except Exception:
            self._stop_data_logger()
            raise

        logger.info(
            "DataLoggerProcess ready for segment (pid=%d)", proc.pid,
        )

    def _stop_data_logger(self, *, wait_for_stop: bool = False) -> None:
        """Shut down DataLoggerProcess with the standard shutdown sequence.

        With ``wait_for_stop=True``, first wait for the logger to exit on
        its own after handling ``stop_recording``; only if it is still
        alive request shutdown, then terminate.
        """
        if self._data_logger_proc is None or not self._data_logger_started:
            return
        proc = self._data_logger_proc
        if wait_for_stop:
            proc.join(timeout=_DATA_LOGGER_SHUTDOWN_TIMEOUT_S)
        if proc.is_alive():
            proc.request_shutdown()
            proc.join(timeout=_DATA_LOGGER_SHUTDOWN_TIMEOUT_S)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=_DATA_LOGGER_TERMINATE_JOIN_TIMEOUT_S)
            if proc.is_alive():
                logger.warning(
                    "DataLoggerProcess (pid=%d) still alive after "
                    "terminate(); may leak.",
                    proc.pid,
                )
        self._data_logger_started = False

    def _start_workspace_mirror(self) -> None:
        """Start WorkspaceMirrorProcess with readiness polling loop."""
        assert self._config.dashboard is not None
        assert self._zmq_config is not None
        ready_event = _spawn_ctx.Event()
        proc = WorkspaceMirrorProcess(
            dashboard_config=self._config.dashboard,
            display_config=self._config.display,
            zmq_config=self._zmq_config,
            ready_event=ready_event,
            log_dir=self._log_dir(),
        )
        self._workspace_mirror_proc = proc
        self._workspace_mirror_started = False

        proc.start()
        self._workspace_mirror_started = True

        try:
            deadline = time.monotonic() + _WORKSPACE_MIRROR_READY_TIMEOUT_S
            while not ready_event.is_set():
                if self._on_progress is not None:
                    self._on_progress(None)
                if not proc.is_alive():
                    raise RuntimeError(
                        f"WorkspaceMirrorProcess died during startup "
                        f"(exit code: {proc.exitcode})."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"WorkspaceMirrorProcess started but did not become ready "
                        f"within {_WORKSPACE_MIRROR_READY_TIMEOUT_S}s."
                    )
                ready_event.wait(
                    timeout=min(_WORKSPACE_MIRROR_READY_POLL_INTERVAL_S, remaining),
                )
        except Exception:
            self._stop_workspace_mirror()
            raise

        time.sleep(_WORKSPACE_MIRROR_SUBSCRIPTION_GRACE_S)
        logger.info("WorkspaceMirrorProcess ready (pid=%d)", proc.pid)

    def _stop_workspace_mirror(self) -> None:
        """Shut down WorkspaceMirrorProcess with the standard shutdown sequence."""
        if self._workspace_mirror_proc is None or not self._workspace_mirror_started:
            return
        proc = self._workspace_mirror_proc
        proc.request_shutdown()
        proc.join(timeout=_WORKSPACE_MIRROR_SHUTDOWN_TIMEOUT_S)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=_WORKSPACE_MIRROR_TERMINATE_JOIN_TIMEOUT_S)
            if proc.is_alive():
                logger.warning(
                    "WorkspaceMirrorProcess (pid=%d) still alive after "
                    "terminate(); may leak.",
                    proc.pid,
                )

    def _start_status_dashboard(self) -> None:
        """Start StatusDashboardProcess with readiness polling loop."""
        assert self._config.dashboard is not None
        assert self._zmq_config is not None

        task_cls = self._task_class()

        ready_event = _spawn_ctx.Event()
        proc = StatusDashboardProcess(
            dashboard_config=self._config.dashboard,
            zmq_config=self._zmq_config,
            task_states=task_cls.STATES,
            task_initial_state=task_cls.INITIAL_STATE,
            block_size=self._config.task.block_size,
            num_blocks=self._config.task.num_blocks,
            num_conditions=len(self._config.task.conditions),
            ready_event=ready_event,
            log_dir=self._log_dir(),
        )
        self._status_dashboard_proc = proc
        self._status_dashboard_started = False

        proc.start()
        self._status_dashboard_started = True

        try:
            deadline = time.monotonic() + _STATUS_DASHBOARD_READY_TIMEOUT_S
            while not ready_event.is_set():
                if self._on_progress is not None:
                    self._on_progress(None)
                if not proc.is_alive():
                    raise RuntimeError(
                        f"StatusDashboardProcess died during startup "
                        f"(exit code: {proc.exitcode})."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(
                        f"StatusDashboardProcess started but did not become ready "
                        f"within {_STATUS_DASHBOARD_READY_TIMEOUT_S}s."
                    )
                ready_event.wait(
                    timeout=min(_STATUS_DASHBOARD_READY_POLL_INTERVAL_S, remaining),
                )
        except Exception:
            self._stop_status_dashboard()
            raise

        time.sleep(_STATUS_DASHBOARD_SUBSCRIPTION_GRACE_S)
        logger.info("StatusDashboardProcess ready (pid=%d)", proc.pid)

    def _stop_status_dashboard(self) -> None:
        """Shut down StatusDashboardProcess with the standard shutdown sequence."""
        if self._status_dashboard_proc is None or not self._status_dashboard_started:
            return
        proc = self._status_dashboard_proc
        proc.request_shutdown()
        proc.join(timeout=_STATUS_DASHBOARD_SHUTDOWN_TIMEOUT_S)
        if proc.is_alive():
            proc.terminate()
            proc.join(timeout=_STATUS_DASHBOARD_TERMINATE_JOIN_TIMEOUT_S)
            if proc.is_alive():
                logger.warning(
                    "StatusDashboardProcess (pid=%d) still alive after "
                    "terminate(); may leak.",
                    proc.pid,
                )

    def _publish_session(self, action: str, params: dict[str, Any] | None = None) -> None:
        """Publish a SessionControl message on TOPIC_SESSION."""
        msg = SessionControl(
            timestamp=time.monotonic(),
            action=action,
            params=params or {},
        )
        # Use the property here to get a clear RuntimeError if called before
        # start() — though in practice start_recording/stop_recording both
        # guard this themselves.
        self.publisher.publish(TOPIC_SESSION, serialize(msg))

    def _task_class(self) -> Any:
        """Import and return the configured task class."""
        import importlib

        module_path, class_name = self._config.task.task_class.rsplit(".", 1)
        return getattr(importlib.import_module(module_path), class_name)

    def _build_event_codes(self) -> list[dict[str, Any]]:
        """List what each state code means, sorted by code, for receipts."""
        codes: dict[str, int] = self._task_class().STATE_CODES
        return [
            {"code": code, "kind": "state", "name": name}
            for name, code in sorted(codes.items(), key=lambda item: item[1])
        ]

    def _build_param_specs(self) -> list[dict[str, Any]]:
        """Describe each task parameter, sorted by name, for receipts.

        ``default`` is left out: ``config_snapshot`` and the recorded
        parameter values already say what was used.
        """
        specs: dict[str, ParamSpec] = self._task_class().PARAMS
        return [
            {
                "name": name,
                "type": spec.type.__name__,
                "unit": spec.unit,
                "description": spec.description,
                "min": spec.min,
                "max": spec.max,
                "randomizable": spec.randomizable,
                "editable": spec.editable,
            }
            for name, spec in sorted(specs.items())
        ]

    def _build_hardware_info(self) -> dict[str, Any]:
        """Build hardware and recording systems dict for receipts.

        Shared by _write_session_receipt() and _write_segment_receipt().
        """
        recording_systems: list[str] = []
        if self._config.recording.ripple is not None:
            recording_systems.append("ripple")
        if self._config.recording.data_logging_enabled:
            recording_systems.append("data_logger")
        return {
            "haptic_backend": self._config.haptic.backend,
            "display_backend": self._config.display.backend,
            "sync_backend": self._config.sync.backend,
            "recording_systems": recording_systems,
        }

    def _write_segment_receipt(
        self,
        seg: RecordingSegment,
        end_clock: tuple[float, datetime.datetime] | None = None,
        end_trial: int | None = None,
        data_logger_alive: bool | None = None,
        data_logger_exit_code: int | None = None,
    ) -> None:
        """Write segment_receipt.json to the segment's directory.

        Written at segment start with ``complete: false`` and rewritten at
        stop with ``complete: true``. Without ``end_clock``, the fields known
        only at stop (end time, duration, end trial, trial summary, logger
        status, stop clock) are ``None``.

        The segment receipt captures everything needed to understand this
        segment in isolation:
        - Config snapshot (full resolved config at session start, with
          the effective seed; later parameter changes are not reflected)
        - active_params (task parameter values at segment start — critical
          for standalone analysis when params were changed in a prior segment)
        - Trial summary (session-wide count and outcomes)
        - Recording systems and hardware info
        - Segment timing and trial range
        - Format version, software identity, and clock pairs

        Per-trial parameter values are in the ``trials.tsv`` ``params``
        column. ``params.tsv`` records when configured values changed,
        and is not duplicated here. To reconstruct the parameter history
        of the segment: start with active_params, then apply the
        params.tsv rows in order.

        ``data_logger_alive`` is the logger's state captured before it was
        stopped: it becomes ``recording.data_logger_complete`` (``None``
        if data logging is disabled), and ``data_logger_exit_code`` is
        recorded only if the logger had already exited.
        """
        if self._session_id is None:
            raise RuntimeError("Cannot write segment receipt before start()")

        complete = end_clock is not None
        receipt = seg.to_metadata(
            end_clock[1] if end_clock is not None else None, end_trial,
        )
        receipt.update({
            "complete": complete,
            "data_format_version": DATA_FORMAT_VERSION,
            "software": self._software,
            "clocks": {
                "start": clock_pair_json((seg.start_monotonic_s, seg.start_utc)),
                "stop": clock_pair_json(end_clock) if end_clock is not None else None,
            },
            "session_id": self._session_id,
            "subject_id": self._config.subject.subject_id,
            "experiment_name": self._config.experiment_name,
            "config_snapshot": self._config.model_dump(mode="json"),
            "trial_summary": self._trial_manager.get_summary() if complete else None,
            "recording": {
                "data_logging_enabled": self._config.recording.data_logging_enabled,
                "trellis_file_name_base": seg.trellis_file_name_base,
                "data_logger_complete": data_logger_alive if complete else None,
                "data_logger_exit_code": data_logger_exit_code if complete else None,
            },
            "hardware": self._build_hardware_info(),
            "event_codes": self._build_event_codes(),
            "param_specs": self._build_param_specs(),
        })

        receipt_path = seg.directory / "segment_receipt.json"
        write_json_atomic(receipt_path, receipt)
        logger.info("Segment receipt written: %s (complete=%s)", receipt_path, complete)

    def _write_session_receipt(self, *, complete: bool) -> None:
        """Write session_receipt.json to session_dir.

        Written at start and after each segment with ``complete: false``,
        and at stop with ``complete: true``. Fields known only at stop (end
        time, duration, trial summary, stop clock) are ``None`` until then.
        """
        if (
            self._session_dir is None
            or self._session_id is None
            or self._start_utc is None
            or self._start_monotonic_s is None
        ):
            raise RuntimeError("Cannot write receipt before start()")

        stop_clock = self._stop_clock if complete else None
        end_utc = stop_clock[1] if stop_clock is not None else None

        ripple_info: dict[str, Any] | None = None
        if self._config.recording.ripple is not None:
            rc = self._config.recording.ripple
            ripple_info = {
                "file_name_base": None,
                "use_tcp": rc.use_tcp,
                "operator_id": rc.operator_id,
                "auto_stop_time_s": rc.auto_stop_time_s,
                "trellis_data_dir": rc.trellis_data_dir,
            }

        receipt: dict[str, Any] = {
            "complete": complete,
            "data_format_version": DATA_FORMAT_VERSION,
            "software": self._software,
            "clocks": {
                "start": clock_pair_json((self._start_monotonic_s, self._start_utc)),
                "stop": clock_pair_json(stop_clock) if stop_clock is not None else None,
            },
            "session_id": self._session_id,
            "subject_id": self._config.subject.subject_id,
            "experiment_name": self._config.experiment_name,
            "timing": {
                "start_utc": self._start_utc.isoformat(),
                "end_utc": end_utc.isoformat() if end_utc is not None else None,
                "duration_s": (
                    (end_utc - self._start_utc).total_seconds()
                    if end_utc is not None else None
                ),
            },
            "config_snapshot": self._config.model_dump(mode="json"),
            "initial_params": (
                dict(self._config.task.params) if self._config.task.params else {}
            ),
            "segments": self._segments,
            "recording": {
                "session_dir": str(self._session_dir),
                "granularity": self._config.recording.granularity,
                "ripple": ripple_info,
                "data_logging_enabled": self._config.recording.data_logging_enabled,
            },
            "trial_summary": self._trial_manager.get_summary() if complete else None,
            "hardware": self._build_hardware_info(),
            "event_codes": self._build_event_codes(),
            "param_specs": self._build_param_specs(),
        }

        receipt_path = self._session_dir / "session_receipt.json"
        write_json_atomic(receipt_path, receipt)
        logger.info("Session receipt written: %s (complete=%s)", receipt_path, complete)
