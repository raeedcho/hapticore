"""SyncProcess — subprocess owning the Teensy serial connection.

Subscribes to three topics:
- TOPIC_SYNC: direct commands from the TeensySync shim (event codes,
  reward pulses, camera rate).
- TOPIC_EVENT: StateTransition messages, for auto-emission of event
  codes per the config's state_codes map.
- TOPIC_SESSION: SessionControl messages, for session-level start/stop
  of sync pulses and camera trigger.

The Teensy runs the 1 Hz sync pulse and camera frame trigger on its own
hardware timers (ADR-013). This process only sends on/off commands.

Every line written to the serial port goes through ``_write_command``,
which publishes a ``TeensyCommand`` on ``sync_event_address`` right after
the write returns; ``DataLoggerProcess`` records them in ``teensy_commands.tsv``.
A ``SyncHeartbeat`` is published every 100 ms on the same socket.
"""

from __future__ import annotations

import logging
import multiprocessing
import signal
import time
from pathlib import Path
from types import ModuleType
from typing import Any

import msgpack
import zmq

from hapticore.core.config import SyncConfig, ZMQConfig
from hapticore.core.log_setup import setup_child_logging
from hapticore.core.messages import (
    TOPIC_EVENT,
    TOPIC_SESSION,
    TOPIC_SYNC,
    SyncHeartbeat,
    TeensyCommand,
    serialize,
)
from hapticore.core.messaging import EventPublisher
from hapticore.core.process_watchdog import start_parent_watchdog

logger = logging.getLogger(__name__)


class SyncProcess(multiprocessing.Process):
    """Subprocess that owns the Teensy USB serial connection.

    Auto-emits event codes on state transitions, forwards explicit
    commands from the ``TeensySync`` shim, and handles session-level
    start/stop of sync pulses and camera trigger via ``SessionControl``.
    """

    # Main poll loop block duration; short enough for responsive shutdown.
    _POLL_TIMEOUT_MS: int = 50

    # Error-log throttle: don't spam if the port has died mid-session.
    _ERROR_LOG_INTERVAL_S: float = 5.0

    # Period of SyncHeartbeat messages on sync_event_address.
    _HEARTBEAT_INTERVAL_S: float = 0.1

    def __init__(
        self,
        sync_config: SyncConfig,
        zmq_config: ZMQConfig,
        *,
        serial_module: ModuleType | None = None,
        ready_event: multiprocessing.Event | None = None,
        log_dir: Path | None = None,
    ) -> None:
        super().__init__(name="SyncProcess", daemon=True)
        self._log_dir = log_dir
        if sync_config.backend != "teensy":
            raise ValueError(
                f"SyncProcess requires sync_config.backend='teensy', "
                f"got {sync_config.backend!r}"
            )
        if sync_config.teensy is None:
            raise ValueError(
                "SyncProcess requires sync_config.teensy to be populated. "
                "Set sync.backend='teensy' to auto-populate."
            )
        self._sync_config = sync_config
        self._zmq_config = zmq_config
        self._serial_module = serial_module
        self._shutdown = multiprocessing.Event()
        self._ready_event = ready_event
        self._command_sequence = 0

    def request_shutdown(self) -> None:
        """Signal the process to exit and close the serial connection."""
        self._shutdown.set()

    def run(self) -> None:
        """Entry point executed in the child process."""
        start_parent_watchdog(self._shutdown)
        setup_child_logging("sync", self._log_dir)

        from hapticore.sync import protocol
        from hapticore.sync.teensy_serial import TeensySerialClient

        signal.signal(signal.SIGINT, signal.SIG_IGN)

        assert self._sync_config.teensy is not None

        client = TeensySerialClient(
            port=self._sync_config.teensy.port,
            baud=self._sync_config.teensy.baud,
            serial_module=self._serial_module,
        )
        client.open()

        ctx = zmq.Context()
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        sub.connect(self._zmq_config.event_pub_address)
        for topic in (TOPIC_SYNC, TOPIC_EVENT, TOPIC_SESSION):
            sub.subscribe(topic)
        sub.setsockopt(zmq.RCVHWM, 1000)

        # Bind before signaling ready so subscribers can connect as soon as
        # the process is reported ready.
        publisher = EventPublisher(ctx, self._zmq_config.sync_event_address)

        poller = zmq.Poller()
        poller.register(sub, zmq.POLLIN)

        if self._ready_event is not None:
            self._ready_event.set()

        last_error_log_time = 0.0
        next_heartbeat = time.monotonic()

        try:
            while not self._shutdown.is_set():
                now = time.monotonic()
                if now >= next_heartbeat:
                    publisher.publish(
                        TOPIC_EVENT, serialize(SyncHeartbeat(timestamp=now)),
                    )
                    next_heartbeat = now + self._HEARTBEAT_INTERVAL_S

                socks = dict(poller.poll(self._POLL_TIMEOUT_MS))
                if sub not in socks:
                    continue

                topic, payload = sub.recv_multipart(zmq.NOBLOCK)
                msg = msgpack.unpackb(payload, raw=False)

                try:
                    if topic == TOPIC_SYNC:
                        self._handle_sync_command(client, publisher, protocol, msg)
                    elif topic == TOPIC_EVENT:
                        self._handle_event(client, publisher, protocol, msg)
                    elif topic == TOPIC_SESSION:
                        self._handle_session_control(client, publisher, protocol, msg)
                except Exception:
                    now = time.monotonic()
                    if now - last_error_log_time > self._ERROR_LOG_INTERVAL_S:
                        logger.exception(
                            "Error handling topic=%r message=%r", topic, msg,
                        )
                        last_error_log_time = now
        finally:
            # Best-effort stop everything so we leave the Teensy quiet on shutdown.
            try:
                self._write_command(client, publisher, protocol.format_stop_sync())
                self._write_command(
                    client, publisher, protocol.format_stop_camera_trigger(),
                )
            except Exception:
                logger.exception("Error sending stop commands on shutdown")
            sub.close()
            publisher.close()
            ctx.term()
            client.close()

    def _write_command(self, client: Any, publisher: Any, data: bytes) -> None:
        """Write one line to the Teensy and publish a ``TeensyCommand``.

        The only place this process writes to the serial port. The
        timestamp is read as soon as the write returns, and publishing
        happens after, so it never delays a write. A write that raises
        propagates and produces no record.
        """
        client.write(data)
        timestamp = time.monotonic()
        sequence = self._command_sequence
        self._command_sequence += 1
        try:
            publisher.publish(
                TOPIC_EVENT,
                serialize(TeensyCommand(
                    timestamp=timestamp,
                    sequence=sequence,
                    command=data.decode("ascii").rstrip("\r\n"),
                )),
            )
        except Exception:
            logger.exception("Error publishing TeensyCommand %d", sequence)

    def _handle_sync_command(
        self, client: Any, publisher: Any, protocol: Any, msg: dict[str, Any],
    ) -> None:
        """Dispatch an explicit command from the TeensySync shim."""
        action = msg.get("action")
        if action == "send_event_code":
            self._write_command(client, publisher, protocol.format_event_code(int(msg["code"])))
        elif action == "deliver_reward":
            self._write_command(
                client, publisher, protocol.format_reward_ms(int(msg["duration_ms"])),
            )
        elif action == "set_camera_trigger_rate":
            self._write_command(
                client, publisher,
                protocol.format_set_camera_rate(float(msg["rate_hz"])),
            )
        else:
            logger.warning("Unknown TOPIC_SYNC action: %r", action)

    def _handle_event(
        self, client: Any, publisher: Any, protocol: Any, msg: dict[str, Any],
    ) -> None:
        """Auto-emit event codes on StateTransition messages per code_map."""
        if msg.get("__msg_type__") != "StateTransition":
            return
        new_state = msg.get("new_state")
        if new_state is None:
            return
        code = self._sync_config.code_map.state_codes.get(new_state)
        if code is None:
            return
        self._write_command(client, publisher, protocol.format_event_code(code))

    def _handle_session_control(
        self, client: Any, publisher: Any, protocol: Any, msg: dict[str, Any],
    ) -> None:
        """Dispatch a SessionControl action."""
        if msg.get("__msg_type__") != "SessionControl":
            return
        action = msg.get("action")
        if action == "start_sync":
            self._write_command(client, publisher, protocol.format_start_sync())
        elif action == "stop_sync":
            self._write_command(client, publisher, protocol.format_stop_sync())
        elif action == "start_camera_trigger":
            self._write_command(client, publisher, protocol.format_start_camera_trigger())
        elif action == "stop_camera_trigger":
            self._write_command(client, publisher, protocol.format_stop_camera_trigger())
        # start_recording / stop_recording are for the recording process, not us.
