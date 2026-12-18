"""DataLoggerProcess — behavioral event and haptic state logging subprocess.

Subscribes to the ZMQ event bus and haptic state stream and writes
behavioral events (TSV) and haptic state (flat binary + JSON sidecar)
to the session's behavior/ directory.
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import signal
import time
from pathlib import Path
from typing import Any, BinaryIO, TextIO

import msgpack
import numpy as np
import zmq

from hapticore.core.config import ZMQConfig
from hapticore.core.log_setup import setup_child_logging
from hapticore.core.messages import TOPIC_EVENT, TOPIC_SESSION, TOPIC_STATE
from hapticore.core.process_watchdog import start_parent_watchdog

logger = logging.getLogger(__name__)

_JSON_COMPACT_SEPARATORS = (",", ":")


class DataLoggerProcess(multiprocessing.Process):
    """Subprocess writing behavioral events, haptic state, trial
    results, and parameter changes to disk.

    Subscribes to three ZMQ streams:
    - event_pub_address / TOPIC_EVENT: StateTransition, TrialEvent,
      ParamUpdate, and TrialResult messages.
      StateTransition and TrialEvent are appended to a TSV events
      file. TrialResult messages are routed to a separate trials TSV
      file. ParamUpdate messages are routed to a separate params TSV
      file. ``ParamUpdate.trial_number`` is the first trial that uses
      the new value.
    - haptic_state_address / TOPIC_STATE: HapticState messages →
      appended as float64 binary to a .bin file.
    - display_event_address / TOPIC_EVENT: DisplayFlip messages →
      appended to a display TSV file. DisplayHeartbeat messages are
      never written; they only prove the subscription is live.
    - sync_event_address / TOPIC_EVENT: TeensyCommand messages →
      appended to a teensy TSV file. SyncHeartbeat messages are never
      written; they only prove the subscription is live.

    Also subscribes to event_pub_address / TOPIC_SESSION for the
    stop_recording command.

    Lifecycle: one logger process serves one recording segment.
    ``SessionManager.start_recording()`` starts it; it opens all its
    files and writes their headers in ``run()`` before setting
    ``ready_event``, and records from then until ``stop_recording``.
    On ``stop_recording`` it closes its files, writes the sidecar, logs
    that it stopped, and exits its loop, so everything published before
    the stop message is written. Shutdown (``request_shutdown()``) is
    the fallback for a stop message that never arrives. If the files
    can't be opened the process exits before signaling ready.
    ``subscribed_event`` (optional) is set once, on the first
    ``logger_handshake`` session message, which tells the manager the
    event-bus subscriptions are live; handshakes are otherwise ignored.
    When ``display_expected`` is true (the session runs a
    ``DisplayProcess``), it is set only after a message has also arrived
    on the display socket, and when ``sync_expected`` is true (the
    session runs a ``SyncProcess``), also after a message has arrived on
    the sync socket. There is
    no ``start_recording`` handling: a process started for one segment
    has nothing to start.

    Flushing: the five TSV files are line-buffered, so each row reaches
    the OS as soon as it is written and a crash of a hapticore process
    loses no logged rows. ``haptic.bin`` stays block-buffered; a crash
    loses at most its last buffer (a few KB). Rows reach the OS page
    cache, not necessarily the disk, so power loss can still lose data.

    Orphans: ``start_parent_watchdog`` sets the shutdown event if the
    parent process dies, so an orphaned logger closes its files and
    writes the sidecar through the normal shutdown path.

    File layout (under session_dir/behavior/):
    - {session_id}_events.tsv: tab-separated behavioral events
    - {session_id}_trials.tsv: tab-separated trial log, including the
      parameter values each trial used
    - {session_id}_params.tsv: tab-separated log of applied parameter
      changes (when configured values changed; per-trial values are
      in trials.tsv)
    - {session_id}_display.tsv: tab-separated log of display flips, one
      row per changed frame (flip_time_s, sequence, command_time_s,
      photodiode, changes as JSON)
    - {session_id}_teensy_commands.tsv: tab-separated log of every line
      ``SyncProcess`` wrote to the Teensy (timestamp_s, sequence,
      command); header only when the session has no ``SyncProcess``
    - {session_id}_haptic.bin: flat little-endian float64 binary
    - {session_id}_haptic.json: sidecar describing columns, dtype,
      sample count
    """

    _POLL_TIMEOUT_MS: int = 50
    _ERROR_LOG_INTERVAL_S: float = 5.0

    def __init__(
        self,
        session_dir: Path,
        session_id: str,
        zmq_config: ZMQConfig,
        *,
        ready_event: multiprocessing.Event | None = None,  # type: ignore[type-arg]
        subscribed_event: multiprocessing.Event | None = None,  # type: ignore[type-arg]
        log_dir: Path | None = None,
        display_expected: bool = False,
        sync_expected: bool = False,
    ) -> None:
        super().__init__(name="DataLoggerProcess", daemon=True)
        self._sync_expected = sync_expected
        self._display_expected = display_expected
        self._log_dir = log_dir
        self._session_dir = session_dir
        self._session_id = session_id
        self._zmq_config = zmq_config
        self._ready_event = ready_event
        self._subscribed_event = subscribed_event
        self._shutdown: multiprocessing.Event = multiprocessing.Event()  # type: ignore[type-arg]

    def request_shutdown(self) -> None:
        """Signal the process to exit cleanly."""
        self._shutdown.set()

    def run(self) -> None:
        """Entry point in child process."""
        start_parent_watchdog(self._shutdown)
        setup_child_logging("data_logger", self._log_dir)
        signal.signal(signal.SIGINT, signal.SIG_IGN)

        behavior_dir = self._session_dir / "behavior"
        events_path = behavior_dir / f"{self._session_id}_events.tsv"
        haptic_bin_path = behavior_dir / f"{self._session_id}_haptic.bin"
        haptic_sidecar_path = behavior_dir / f"{self._session_id}_haptic.json"
        trials_path = behavior_dir / f"{self._session_id}_trials.tsv"
        params_path = behavior_dir / f"{self._session_id}_params.tsv"
        display_path = behavior_dir / f"{self._session_id}_display.tsv"
        teensy_path = behavior_dir / f"{self._session_id}_teensy_commands.tsv"

        # Open all files before signaling ready. On failure the process
        # exits without setting ready_event, so start_recording() raises.
        # The finally block below owns closing whatever was opened.
        events_file: TextIO | None = None
        haptic_file: BinaryIO | None = None
        trials_file: TextIO | None = None
        params_file: TextIO | None = None
        display_file: TextIO | None = None
        teensy_file: TextIO | None = None
        try:
            events_file, haptic_file = self._open_files(events_path, haptic_bin_path)
            trials_file = self._open_trials_file(trials_path)
            params_file = self._open_params_file(params_path)
            display_file = self._open_display_file(display_path)
            teensy_file = self._open_teensy_file(teensy_path)
        except Exception:
            logger.exception("DataLogger: could not open behavior files")
            self._close_all(
                events_file, haptic_file, trials_file, params_file, display_file,
                teensy_file,
            )
            raise

        # ZMQ setup: three SUB sockets
        ctx = zmq.Context()

        # Socket 1: event bus (events + session control)
        event_sub = ctx.socket(zmq.SUB)
        event_sub.setsockopt(zmq.LINGER, 0)
        event_sub.connect(self._zmq_config.event_pub_address)
        event_sub.subscribe(TOPIC_EVENT)
        event_sub.subscribe(TOPIC_SESSION)
        event_sub.setsockopt(zmq.RCVHWM, 1000)

        # Socket 2: haptic state (from C++ server)
        state_sub = ctx.socket(zmq.SUB)
        state_sub.setsockopt(zmq.LINGER, 0)
        state_sub.connect(self._zmq_config.haptic_state_address)
        state_sub.subscribe(TOPIC_STATE)
        state_sub.setsockopt(zmq.RCVHWM, 1000)

        # Socket 3: display timing (DisplayFlip + DisplayHeartbeat)
        display_sub = ctx.socket(zmq.SUB)
        display_sub.setsockopt(zmq.LINGER, 0)
        display_sub.connect(self._zmq_config.display_event_address)
        display_sub.subscribe(TOPIC_EVENT)
        display_sub.setsockopt(zmq.RCVHWM, 1000)

        # Socket 4: Teensy command log (TeensyCommand + SyncHeartbeat)
        sync_sub = ctx.socket(zmq.SUB)
        sync_sub.setsockopt(zmq.LINGER, 0)
        sync_sub.connect(self._zmq_config.sync_event_address)
        sync_sub.subscribe(TOPIC_EVENT)
        sync_sub.setsockopt(zmq.RCVHWM, 1000)

        poller = zmq.Poller()
        poller.register(event_sub, zmq.POLLIN)
        poller.register(state_sub, zmq.POLLIN)
        poller.register(display_sub, zmq.POLLIN)
        poller.register(sync_sub, zmq.POLLIN)

        if self._ready_event is not None:
            self._ready_event.set()

        recording = True
        handshake_seen = False
        event_handshake_seen = False
        display_seen = not self._display_expected
        sync_seen = not self._sync_expected
        haptic_sample_count = 0
        last_error_log_time = 0.0

        try:
            while not self._shutdown.is_set():
                socks = dict(poller.poll(self._POLL_TIMEOUT_MS))

                # Handle event bus messages
                if event_sub in socks:
                    topic, payload = event_sub.recv_multipart(zmq.NOBLOCK)
                    msg = msgpack.unpackb(payload, raw=False)
                    msg_type = msg.get("__msg_type__")

                    if msg_type == "SessionControl":
                        action = msg.get("action")
                        if action == "logger_handshake":
                            # TOPIC_SESSION is subscribed last, so receiving
                            # it proves both subscriptions are live. An
                            # earlier TOPIC_EVENT message proves only the
                            # first.
                            event_handshake_seen = True
                            if (
                                self._subscribed_event is not None
                                and not handshake_seen
                                and display_seen
                                and sync_seen
                            ):
                                self._subscribed_event.set()
                                handshake_seen = True
                            continue
                        if action == "stop_recording" and recording:
                            # The display publishes on its own socket, so a
                            # flip already queued on display_sub is not
                            # ordered against stop_recording. Write any
                            # pending flips before closing the file.
                            while display_file is not None:
                                try:
                                    _t, pending = display_sub.recv_multipart(zmq.NOBLOCK)
                                except zmq.Again:
                                    break
                                try:
                                    pmsg = msgpack.unpackb(pending, raw=False)
                                    if pmsg.get("__msg_type__") == "DisplayFlip":
                                        pline = self._format_display_flip(pmsg)
                                        if pline is not None:
                                            display_file.write(pline)
                                except Exception:
                                    logger.exception("Error writing pending display flip")
                            # Same for the sync process's own socket.
                            while teensy_file is not None:
                                try:
                                    _t, pending = sync_sub.recv_multipart(zmq.NOBLOCK)
                                except zmq.Again:
                                    break
                                try:
                                    pmsg = msgpack.unpackb(pending, raw=False)
                                    if pmsg.get("__msg_type__") == "TeensyCommand":
                                        pline = self._format_teensy_command(pmsg)
                                        if pline is not None:
                                            teensy_file.write(pline)
                                except Exception:
                                    logger.exception("Error writing pending teensy command")
                            self._close_all(
                                events_file, haptic_file,
                                trials_file, params_file, display_file, teensy_file,
                            )
                            display_file = None
                            teensy_file = None
                            events_file = None
                            haptic_file = None
                            trials_file = None
                            params_file = None
                            self._write_haptic_sidecar(
                                haptic_sidecar_path, haptic_sample_count,
                            )
                            recording = False
                            logger.info(
                                "DataLogger: recording stopped "
                                "(%d haptic samples)", haptic_sample_count,
                            )
                            # Everything published on the event bus before
                            # stop_recording has been handled (single ordered
                            # publisher); pending display flips and Teensy
                            # records were drained above.
                            break

                    elif recording and events_file is not None:
                        try:
                            if msg_type == "TrialResult" and trials_file is not None:
                                line = self._format_trial_result(msg)
                                if line is not None:
                                    trials_file.write(line)
                            elif msg_type == "ParamUpdate" and params_file is not None:
                                line = self._format_param_update(msg)
                                if line is not None:
                                    params_file.write(line)
                            else:
                                line = self._format_event(msg)
                                if line is not None:
                                    events_file.write(line)
                        except Exception:
                            now = time.monotonic()
                            if now - last_error_log_time > self._ERROR_LOG_INTERVAL_S:
                                logger.exception("Error writing event")
                                last_error_log_time = now

                # Handle display timing messages
                if display_sub in socks:
                    _topic, payload = display_sub.recv_multipart(zmq.NOBLOCK)
                    # Any message proves the display subscription is live.
                    display_seen = True
                    if (
                        event_handshake_seen
                        and self._subscribed_event is not None
                        and not handshake_seen
                        and sync_seen
                    ):
                        self._subscribed_event.set()
                        handshake_seen = True
                    try:
                        msg = msgpack.unpackb(payload, raw=False)
                        if (
                            msg.get("__msg_type__") == "DisplayFlip"
                            and recording
                            and display_file is not None
                        ):
                            line = self._format_display_flip(msg)
                            if line is not None:
                                display_file.write(line)
                    except Exception:
                        now = time.monotonic()
                        if now - last_error_log_time > self._ERROR_LOG_INTERVAL_S:
                            logger.exception("Error writing display flip")
                            last_error_log_time = now

                # Handle Teensy command messages
                if sync_sub in socks:
                    _topic, payload = sync_sub.recv_multipart(zmq.NOBLOCK)
                    # Any message proves the sync subscription is live.
                    sync_seen = True
                    if (
                        event_handshake_seen
                        and self._subscribed_event is not None
                        and not handshake_seen
                        and display_seen
                    ):
                        self._subscribed_event.set()
                        handshake_seen = True
                    try:
                        msg = msgpack.unpackb(payload, raw=False)
                        if (
                            msg.get("__msg_type__") == "TeensyCommand"
                            and recording
                            and teensy_file is not None
                        ):
                            line = self._format_teensy_command(msg)
                            if line is not None:
                                teensy_file.write(line)
                    except Exception:
                        now = time.monotonic()
                        if now - last_error_log_time > self._ERROR_LOG_INTERVAL_S:
                            logger.exception("Error writing teensy command")
                            last_error_log_time = now

                # Handle haptic state messages
                if state_sub in socks and recording and haptic_file is not None:
                    _topic, payload = state_sub.recv_multipart(zmq.NOBLOCK)
                    msg = msgpack.unpackb(payload, raw=False)
                    try:
                        self._write_haptic_sample(haptic_file, msg)
                        haptic_sample_count += 1
                    except Exception:
                        now = time.monotonic()
                        if now - last_error_log_time > self._ERROR_LOG_INTERVAL_S:
                            logger.exception("Error writing haptic sample")
                            last_error_log_time = now

        finally:
            self._close_all(
                events_file, haptic_file, trials_file, params_file, display_file,
                teensy_file,
            )
            if recording:
                self._write_haptic_sidecar(
                    haptic_sidecar_path, haptic_sample_count,
                )
            event_sub.close()
            state_sub.close()
            display_sub.close()
            sync_sub.close()
            ctx.term()

    @staticmethod
    def _open_files(
        events_path: Path, haptic_bin_path: Path,
    ) -> tuple[TextIO, BinaryIO]:
        """Open event TSV and haptic binary files for writing.

        Writes the TSV header line on open.
        """
        events_file: TextIO = events_path.open("w", newline="", buffering=1)
        events_file.write(
            "timestamp_s\ttrial_number\tmsg_type\tname\tevent_code\n"
        )
        haptic_file: BinaryIO = haptic_bin_path.open("wb")
        return events_file, haptic_file

    @classmethod
    def _close_all(cls, *files: TextIO | BinaryIO | None) -> None:
        """Flush and close every non-None file, even if one fails."""
        for f in files:
            if f is None:
                continue
            try:
                f.flush()
                f.close()
            except Exception:
                logger.exception("DataLogger: error closing %s", getattr(f, "name", f))

    @staticmethod
    def _close_files(
        events_file: TextIO | None, haptic_file: BinaryIO | None,
    ) -> None:
        """Flush and close both files."""
        if events_file is not None:
            events_file.flush()
            events_file.close()
        if haptic_file is not None:
            haptic_file.flush()
            haptic_file.close()

    @staticmethod
    def _open_display_file(display_path: Path) -> TextIO:
        """Open the display TSV file for writing.

        Writes the TSV header line on open.
        """
        display_file: TextIO = display_path.open("w", newline="", buffering=1)
        display_file.write(
            "flip_time_s\tsequence\tcommand_time_s\tphotodiode\tchanges\n"
        )
        return display_file

    @staticmethod
    def _format_display_flip(msg: dict[str, Any]) -> str | None:
        """Format a DisplayFlip message dict as a TSV line.

        Returns None if required fields are missing.

        Columns: flip_time_s, sequence, command_time_s, photodiode (empty
        when the patch is disabled), changes (compact JSON).
        """
        try:
            changes = json.dumps(msg["changes"], separators=_JSON_COMPACT_SEPARATORS)
            photodiode = "" if msg["photodiode"] is None else str(int(msg["photodiode"]))
            return (
                f"{msg['timestamp']}\t{msg['sequence']}\t"
                f"{msg['command_timestamp']}\t{photodiode}\t{changes}\n"
            )
        except (KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _open_teensy_file(teensy_path: Path) -> TextIO:
        """Open the Teensy command TSV file for writing.

        Writes the TSV header line on open.
        """
        teensy_file: TextIO = teensy_path.open("w", newline="", buffering=1)
        teensy_file.write("timestamp_s\tsequence\tcommand\n")
        return teensy_file

    @staticmethod
    def _format_teensy_command(msg: dict[str, Any]) -> str | None:
        """Format a TeensyCommand message dict as a TSV line.

        Returns None if required fields are missing.

        Columns: timestamp_s, sequence, command (the serial line without
        its newline).
        """
        try:
            command = str(msg["command"]).replace("\t", " ").replace("\r", " ").replace("\n", " ")
            return f"{msg['timestamp']}\t{msg['sequence']}\t{command}\n"
        except (KeyError, TypeError):
            return None

    @staticmethod
    def _open_params_file(params_path: Path) -> TextIO:
        """Open the params TSV file for writing.

        Writes the TSV header line on open.
        """
        params_file: TextIO = params_path.open("w", newline="", buffering=1)
        params_file.write("timestamp_s\ttrial_number\tparam\told_value\tnew_value\n")
        return params_file

    @staticmethod
    def _format_param_update(msg: dict[str, Any]) -> str | None:
        """Format a ParamUpdate message dict as a TSV line.

        Returns None if required fields are missing.

        Columns: timestamp_s, trial_number, param, old_value (JSON),
        new_value (JSON). trial_number is the first trial that uses the
        new value. JSON escapes tabs and newlines, so values stay on one row.
        """
        try:
            old_value = json.dumps(msg["old_value"], separators=_JSON_COMPACT_SEPARATORS)
            new_value = json.dumps(msg["new_value"], separators=_JSON_COMPACT_SEPARATORS)
            param = str(msg["param"]).replace("\t", " ").replace("\r", " ").replace("\n", " ")
            return (
                f"{msg['timestamp']}\t{msg['trial_number']}\t"
                f"{param}\t{old_value}\t{new_value}\n"
            )
        except (KeyError, TypeError):
            return None

    @staticmethod
    def _open_trials_file(trials_path: Path) -> TextIO:
        """Open the trials TSV file for writing.

        Writes the TSV header line on open.
        """
        trials_file: TextIO = trials_path.open("w", newline="", buffering=1)
        trials_file.write(
            "timestamp_s\ttrial_number\tblock_number\t"
            "outcome\tcondition\tparams\textra_data\n"
        )
        return trials_file

    @staticmethod
    def _format_trial_result(msg: dict[str, Any]) -> str | None:
        """Format a TrialResult message dict as a TSV line.

        Returns None if required fields are missing.

        Columns: timestamp_s, trial_number, block_number, outcome,
        condition (JSON), params (JSON), extra_data (JSON)
        """
        try:
            condition = json.dumps(msg["condition"], separators=_JSON_COMPACT_SEPARATORS)
            params = json.dumps(msg["params"], separators=_JSON_COMPACT_SEPARATORS)
            extra_data = json.dumps(
                msg.get("extra_data", {}), separators=_JSON_COMPACT_SEPARATORS,
            )
            return (
                f"{msg['timestamp']}\t{msg['trial_number']}\t"
                f"{msg['block_number']}\t{msg['outcome']}\t"
                f"{condition}\t{params}\t{extra_data}\n"
            )
        except (KeyError, TypeError):
            return None

    @staticmethod
    def _format_event(msg: dict[str, Any]) -> str | None:
        """Format a message dict as a TSV line.

        Returns None for unrecognized message types (silently skipped).

        Columns: timestamp_s, trial_number, msg_type, name, event_code
        - StateTransition: msg_type="state", name=new_state, event_code=<int>
        - TrialEvent: msg_type="event", name=event_name, event_code=<int>
        """
        msg_type = msg.get("__msg_type__")
        if msg_type == "StateTransition":
            return (
                f"{msg['timestamp']}\t{msg['trial_number']}\t"
                f"state\t{msg['new_state']}\t{msg['event_code']}\n"
            )
        if msg_type == "TrialEvent":
            return (
                f"{msg['timestamp']}\t{msg['trial_number']}\t"
                f"event\t{msg['event_name']}\t{msg['event_code']}\n"
            )
        return None

    @staticmethod
    def _write_haptic_sample(
        haptic_file: BinaryIO, msg: dict[str, Any],
    ) -> None:
        """Write one haptic state sample as 10 × little-endian float64.

        Column order: timestamp, px, py, pz, vx, vy, vz, fx, fy, fz
        """
        row = np.array(
            [msg["timestamp"]]
            + msg["position"]
            + msg["velocity"]
            + msg["force"],
            dtype="<f8",
        )
        haptic_file.write(row.tobytes())

    @staticmethod
    def _write_haptic_sidecar(
        sidecar_path: Path, sample_count: int,
    ) -> None:
        """Write the JSON sidecar describing the haptic binary file."""
        sidecar = {
            "dtype": "float64",
            "byte_order": "little",
            "columns": [
                "timestamp_s",
                "position_x", "position_y", "position_z",
                "velocity_x", "velocity_y", "velocity_z",
                "force_x", "force_y", "force_z",
            ],
            "n_columns": 10,
            "n_samples": sample_count,
            "bytes_per_sample": 80,
            "description": (
                "Haptic device state logged by DataLoggerProcess. "
                "Read with: np.fromfile(path, dtype=np.float64)"
                ".reshape(-1, 10)"
            ),
        }
        sidecar_path.write_text(json.dumps(sidecar, indent=2) + "\n")
