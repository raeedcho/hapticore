"""Message dataclasses and serialization for inter-process communication.

All message types are dataclasses optimized for high-frequency messaging.
Serialization uses msgpack for speed. Numpy arrays are automatically
converted to lists during serialization.
"""

from __future__ import annotations

import dataclasses
import time
from typing import Any

import msgpack
import numpy as np

# Topic constants for ZeroMQ PUB-SUB
TOPIC_STATE = b"state"
TOPIC_EVENT = b"event"
TOPIC_DISPLAY = b"display"
TOPIC_TRIAL = b"trial"  # Reserved. Not currently used for publishing.
TOPIC_SESSION = b"session"
TOPIC_SYNC = b"sync"


def _msgpack_default(obj: object) -> Any:
    """Handle numpy types for msgpack serialization."""
    if isinstance(obj, np.ndarray):
        return obj.tolist()
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return float(obj)
    raise TypeError(f"Object of type {type(obj)} is not msgpack serializable")


@dataclasses.dataclass(slots=True)
class HapticState:
    """State broadcast from the haptic server at 100-500 Hz."""

    timestamp: float
    sequence: int
    position: list[float]
    velocity: list[float]
    force: list[float]
    active_field: str
    field_state: dict[str, Any]


@dataclasses.dataclass(slots=True)
class StateTransition:
    """Published when the task state machine changes state."""

    timestamp: float
    previous_state: str
    new_state: str
    trigger: str
    trial_number: int
    event_code: int


@dataclasses.dataclass(slots=True)
class TrialEvent:
    """Arbitrary event within a trial (stimulus onset, response detected, etc.)."""

    timestamp: float
    event_name: str
    event_code: int
    trial_number: int
    data: dict[str, Any]


@dataclasses.dataclass(slots=True)
class Command:
    """Command sent from task controller to a hardware server."""

    command_id: str
    method: str
    params: dict[str, Any]


@dataclasses.dataclass(slots=True)
class CommandResponse:
    """Response from hardware server to a command."""

    command_id: str
    success: bool
    result: dict[str, Any]
    error: str | None = None
    #: True when the client built this response because no valid reply
    #: arrived (timeout, socket error, malformed reply). The server never sets it.
    no_reply: bool = False


@dataclasses.dataclass(slots=True)
class SessionControl:
    """Request to start/stop recording, sync pulses, or camera trigger.

    Published by ``SessionManager`` (future) and consumed by ``SyncProcess``
    and recording processes. ``action`` is one of ``"start_recording"``,
    ``"stop_recording"``, ``"start_sync"``, ``"stop_sync"``,
    ``"start_camera_trigger"``, or ``"stop_camera_trigger"``. ``params``
    carries action-specific data such as ``file_name_base`` on
    ``start_recording``.
    """

    timestamp: float
    action: str
    params: dict[str, Any]


@dataclasses.dataclass(slots=True)
class ParamUpdate:
    """Record of a parameter change that has taken effect.

    TaskController publishes one on TOPIC_EVENT for each parameter it changes
    at a trial start. It is not a request format; requests go through
    ``TaskController.request_param_updates()`` (ADR-021).

    ``trial_number`` is the first trial that uses the new value.
    DataLoggerProcess writes these to ``{session_id}_params.tsv``.
    """

    timestamp: float
    trial_number: int
    param: str
    old_value: Any
    new_value: Any


@dataclasses.dataclass(slots=True)
class TrialResult:
    """Structured trial log entry, published on TOPIC_EVENT.

    Published by BaseTask.log_trial() after each completed trial.
    DataLoggerProcess routes these to a ``{session_id}_trials.tsv``
    file. Each row is flushed to the OS as it is written, so a crash of
    a hapticore process loses no logged rows. Power loss can still lose
    rows the OS has not yet written to disk.

    The ``condition``, ``params`` (the task parameter values the trial
    used), and ``extra_data`` fields are JSON-encoded when written to TSV.
    """

    timestamp: float
    trial_number: int
    block_number: int
    outcome: str
    condition: dict[str, Any]
    params: dict[str, Any]
    extra_data: dict[str, Any]


@dataclasses.dataclass(slots=True)
class FieldCommand:
    """A ``set_force_field`` command and the server's response.

    Published on ``TOPIC_EVENT`` by ``BaseTask.set_field()`` after
    ``send_command()`` returns. ``field`` is the spec exactly as sent
    (composite wrapper and background fields included). ``timestamp`` is
    ``time.monotonic()`` read when the response returned. ``success``,
    ``no_reply`` and ``error`` come from the ``CommandResponse``.
    DataLoggerProcess writes each one to ``{prefix}_fields.tsv``.
    """

    timestamp: float
    trial_number: int
    field: dict[str, Any]
    success: bool
    no_reply: bool
    error: str | None


@dataclasses.dataclass(slots=True)
class AudioCue:
    """An audio cue submitted to the sound device.

    Published on ``TOPIC_EVENT`` by ``AudioPlayer`` after ``sd.play()``
    returns without error. ``timestamp`` is ``time.monotonic()`` read then.
    DataLoggerProcess writes each one to ``{prefix}_audio.tsv``.
    """

    timestamp: float
    name: str


@dataclasses.dataclass(slots=True)
class DisplayFlip:
    """One changed display frame, published by DisplayProcess after the flip.

    Published on ``display_event_address`` with ``TOPIC_EVENT``. Every
    frame in which at least one display command was applied without
    raising produces exactly one ``DisplayFlip`` and one photodiode edge.
    DataLoggerProcess writes each one to ``{prefix}_display.tsv``.

    ``timestamp`` is the flip time (``time.monotonic()``, same clock as
    ``events.tsv``). ``sequence`` counts DisplayFlip messages since the
    display process started, from 0, so gaps reveal dropped messages.
    ``command_timestamp`` is the earliest send timestamp among the
    frame's applied commands. ``photodiode`` is the patch state drawn in
    that frame (1 white, 0 black) or ``None`` when the patch is disabled.
    ``changes`` lists the applied commands in order, each
    ``{"action": ..., "stim_id": ...}``.
    """

    timestamp: float
    sequence: int
    command_timestamp: float
    photodiode: int | None
    changes: list[dict[str, Any]]


@dataclasses.dataclass(slots=True)
class DisplayHeartbeat:
    """Published by DisplayProcess every 100 ms on ``display_event_address``.

    Lets DataLoggerProcess prove its display subscription is live without
    waiting for a scene change. Never written to disk.
    """

    timestamp: float


@dataclasses.dataclass(slots=True)
class TeensyCommand:
    """One line written to the Teensy serial port, published by SyncProcess.

    Published on ``sync_event_address`` with ``TOPIC_EVENT`` right after
    the write returns. DataLoggerProcess writes each one to
    ``{prefix}_teensy_commands.tsv``.

    ``timestamp`` is ``time.monotonic()`` read as soon as the write
    returned (same clock as ``events.tsv``). ``sequence`` counts
    ``TeensyCommand`` messages since the process started, from 0, so gaps
    reveal dropped messages. ``command`` is the line without its newline,
    such as ``"E20"``, ``"R100"``, or ``"S1"``.
    """

    timestamp: float
    sequence: int
    command: str


@dataclasses.dataclass(slots=True)
class SyncHeartbeat:
    """Published by SyncProcess every 100 ms on ``sync_event_address``.

    Lets DataLoggerProcess prove its sync subscription is live without
    waiting for a command. Never written to disk.
    """

    timestamp: float


# Type alias for all message types
MessageType = (
    HapticState
    | StateTransition
    | TrialEvent
    | Command
    | CommandResponse
    | SessionControl
    | ParamUpdate
    | TrialResult
    | FieldCommand
    | AudioCue
    | DisplayFlip
    | DisplayHeartbeat
    | TeensyCommand
    | SyncHeartbeat
)

# Map class names to classes for deserialization
_MSG_TYPE_KEY = "__msg_type__"


def serialize(msg: MessageType) -> bytes:
    """Serialize a message dataclass to msgpack bytes."""
    data = dataclasses.asdict(msg)
    data[_MSG_TYPE_KEY] = type(msg).__name__
    result: bytes = msgpack.packb(data, default=_msgpack_default, use_bin_type=True)
    return result


def deserialize(
    data: bytes,
    msg_type: type[HapticState]
    | type[StateTransition]
    | type[TrialEvent]
    | type[Command]
    | type[CommandResponse]
    | type[SessionControl]
    | type[ParamUpdate]
    | type[TrialResult]
    | type[FieldCommand]
    | type[AudioCue]
    | type[DisplayFlip]
    | type[DisplayHeartbeat]
    | type[TeensyCommand]
    | type[SyncHeartbeat],
) -> MessageType:
    """Deserialize msgpack bytes to a message dataclass."""
    unpacked = msgpack.unpackb(data, raw=False)
    unpacked.pop(_MSG_TYPE_KEY, None)
    return msg_type(**unpacked)


def make_haptic_state(
    position: list[float] | None = None,
    velocity: list[float] | None = None,
    force: list[float] | None = None,
    active_field: str = "null",
    field_state: dict[str, Any] | None = None,
    sequence: int = 0,
) -> HapticState:
    """Factory for creating HapticState with sensible defaults."""
    return HapticState(
        timestamp=time.monotonic(),
        sequence=sequence,
        position=position or [0.0, 0.0, 0.0],
        velocity=velocity or [0.0, 0.0, 0.0],
        force=force or [0.0, 0.0, 0.0],
        active_field=active_field,
        field_state=field_state or {},
    )
