"""End-to-end hardware test of the path a session uses to drive the Teensy.

``SyncInterface`` (the ``TeensySync`` shim) → event bus → ``SyncProcess`` →
serial port → Teensy, with the Ripple Scout as the measuring instrument. The
firmware tests in ``test_teensy_firmware.py`` write to the serial port directly;
this one starts ``SyncProcess`` the way ``SessionManager`` does and drives it
only through the ``SyncInterface`` that ``make_sync_interface()`` yields.

Prerequisites are those of ``test_teensy_firmware.py``: the bench wired per
docs/teensy-bringup.md, Trellis running, xipppy installed, and nothing else
holding the Teensy's serial port. ``SyncProcess`` owns the port for the whole
test, so this module must not use the ``teensy`` or ``bench`` fixtures.

Run with ``pixi run test-hardware -k teensy``.
"""

from __future__ import annotations

import math
import time
from itertools import pairwise
from typing import Any

import msgpack
import pytest
import zmq

from hapticore.core.config import EventCodeByte, SyncConfig, TeensyConfig, ZMQConfig
from hapticore.core.messages import TOPIC_EVENT
from hapticore.core.messaging import EventPublisher, make_ipc_address
from hapticore.recording.event_codes import decode_ripple_event_code
from hapticore.sync import protocol
from hapticore.sync.factory import make_sync_interface

from .ripple_digin import (
    DIGIN_SAMPLE_PERIOD_S,
    DiginRecorder,
    Edge,
    Pulse,
    parallel_codes,
    sma_edges,
    sma_pulses,
)

pytestmark = pytest.mark.hardware

# Same tolerances as test_teensy_firmware.py: two Scout samples, plus 100 ppm of the
# interval measured for the mismatch between the Teensy's clock and Ripple's.
EDGE_TOL_S = 2 * DIGIN_SAMPLE_PERIOD_S
CLOCK_TOL = 100e-6
SYNC_HALF_PERIOD_S = 0.5
CAMERA_RATE_HZ = 60
CAMERA_PERIOD_S = (1_000_000 // CAMERA_RATE_HZ) * 1e-6
CAMERA_MAX_WIDTH_S = 0.3e-3
REWARD_MS = 100

N_CODES = 20
FIRST_CODE = 11
CODE_STEP = 12  # codes 11, 23, ..., 239: distinct and nonzero
FINAL_CODE = 250  # a value none of the 20 uses

RUN_S = 3.0  # sync, camera, and reward run this long before the final code
SHUTDOWN_CAPTURE_S = 2.0  # keep capturing at least this long after the factory exits
QUIET_AFTER_FINAL_S = 1.0  # no sync or camera edge later than this after the final code
HEARTBEAT_TIMEOUT_S = 5.0
RECORDS_TIMEOUT_S = 5.0
POLL_CHUNK_S = 0.1


def _tol(interval_s: float = 0.0) -> float:
    """Edge-time tolerance for a measurement over ``interval_s``."""
    return EDGE_TOL_S + CLOCK_TOL * interval_s


def _line(command: bytes) -> str:
    """A protocol command as ``TeensyCommand.command`` records it: no line ending."""
    return command.decode("ascii").rstrip("\r\n")


class _SyncEventLog:
    """SUB on ``sync_event_address``: ``SyncHeartbeat`` count and ``TeensyCommand`` records."""

    def __init__(self, ctx: zmq.Context[Any], address: str) -> None:
        self._sub: zmq.Socket[bytes] = ctx.socket(zmq.SUB)
        self._sub.setsockopt(zmq.LINGER, 0)
        self._sub.connect(address)
        self._sub.setsockopt(zmq.SUBSCRIBE, TOPIC_EVENT)
        self.heartbeats = 0
        self.commands: list[dict[str, Any]] = []

    def drain(self) -> None:
        """Read every message that has arrived, without blocking."""
        while True:
            try:
                _, payload = self._sub.recv_multipart(zmq.NOBLOCK)
            except zmq.Again:
                return
            msg: dict[str, Any] = msgpack.unpackb(payload, raw=False)
            kind = msg.get("__msg_type__")
            if kind == "SyncHeartbeat":
                self.heartbeats += 1
            elif kind == "TeensyCommand":
                self.commands.append(msg)

    def close(self) -> None:
        self._sub.close()


def _run_for(seconds: float, ripple: DiginRecorder, log: _SyncEventLog) -> None:
    """Wait ``seconds``, polling Ripple and the sync event log throughout."""
    deadline = time.monotonic() + seconds
    while True:
        ripple.wait(min(max(deadline - time.monotonic(), 0.0), POLL_CHUNK_S))
        log.drain()
        if time.monotonic() >= deadline:
            return


def _wait_until(
    condition: Any, timeout_s: float, ripple: DiginRecorder, log: _SyncEventLog
) -> bool:
    """Poll until ``condition()`` is true or ``timeout_s`` passes; returns the final result."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            return False
        _run_for(POLL_CHUNK_S, ripple, log)
    return True


def _decoded_code_times(events: list[Any], byte: EventCodeByte) -> list[tuple[int, float]]:
    """``(value, t_s)`` of every code in arrival order; fails on a word that does not decode."""
    out = []
    for position, code in enumerate(parallel_codes(events)):
        try:
            out.append((decode_ripple_event_code(code.value, byte), code.t_s))
        except ValueError as exc:
            pytest.fail(
                f"Code at position {position} has raw word 0x{code.value:04X} that does not "
                f"decode with --event-code-byte {byte}: {exc}",
                pytrace=False,
            )
    return out


def _check_records(commands: list[dict[str, Any]], expected: list[str]) -> None:
    """One ``TeensyCommand`` per issued command, in order, numbered from 0.

    Records from ``SyncProcess``'s shutdown (its final stop commands) may not
    arrive, so only the first ``len(expected)`` are checked.
    """
    got = commands[: len(expected)]
    if len(got) < len(expected):
        pytest.fail(
            f"Only {len(got)} TeensyCommand records arrived for {len(expected)} commands "
            f"issued. Records seen: {[c['command'] for c in got]}. Missing from the end: "
            f"{expected[len(got):]}. Early commands lost after the port opened would show up "
            "here.",
            pytrace=False,
        )
    for position, (record, want) in enumerate(zip(got, expected, strict=True)):
        if record["sequence"] != position or record["command"] != want:
            pytest.fail(
                f"TeensyCommand record {position} has sequence {record['sequence']} and "
                f"command {record['command']!r}; expected sequence {position} and command "
                f"{want!r}.",
                pytrace=False,
            )


def _check_codes(
    codes: list[tuple[int, float]], expected_values: list[int], records: list[dict[str, Any]]
) -> None:
    """Ripple's codes pair one to one, in order, with the ``E`` records."""
    sent = [int(r["command"][1:]) for r in records if r["command"].startswith("E")]
    if sent != expected_values:
        pytest.fail(
            f"The E records are {sent}, not the codes the test sent: {expected_values}.",
            pytrace=False,
        )
    values = [value for value, _ in codes]
    if values != sent:
        first = next(
            (i for i, (got, want) in enumerate(zip(values, sent, strict=False)) if got != want),
            min(len(values), len(sent)),
        )
        got_value = values[first] if first < len(values) else "nothing"
        want_value = sent[first] if first < len(sent) else "nothing"
        pytest.fail(
            f"{len(values)} codes arrived at Ripple for {len(sent)} E records; they must pair "
            f"one to one, in order. First difference at position {first}: expected "
            f"{want_value}, got {got_value}.",
            pytrace=False,
        )


def _check_sync(edges: list[Edge], end_s: float) -> None:
    """Sync edges up to ``end_s`` alternate and are 0.5 s apart, with none missing."""
    # A fall before the first rise comes from S1 stopping a sync that was left running,
    # because start_sync() calls stop_sync() first. It is not part of the sync output.
    rises = [i for i, e in enumerate(edges) if e.level == 1]
    if not rises:
        pytest.fail("No rising sync edge arrived on SMA1.", pytrace=False)
    mine = [e for e in edges[rises[0] :] if e.t_s <= end_s]
    levels = [e.level for e in mine]
    if any(a == b for a, b in pairwise(levels)):
        pytest.fail(f"Sync edges do not alternate rise and fall: levels {levels}.", pytrace=False)
    bad = [
        (i, later.t_s - earlier.t_s)
        for i, (earlier, later) in enumerate(pairwise(mine))
        if abs(later.t_s - earlier.t_s - SYNC_HALF_PERIOD_S) > _tol(SYNC_HALF_PERIOD_S)
    ]
    if bad:
        pytest.fail(
            f"{len(bad)} of {len(mine) - 1} sync half periods are not 0.5 s ± "
            f"{_tol(SYNC_HALF_PERIOD_S) * 1e3:.2f} ms. First: interval {bad[0][0]} was "
            f"{bad[0][1]:.4f} s (about 1.0 s means an edge is missing).",
            pytrace=False,
        )
    minimum = math.floor((end_s - mine[0].t_s - _tol(1.0)) / SYNC_HALF_PERIOD_S)
    if len(mine) < minimum:
        pytest.fail(
            f"Only {len(mine)} sync edges arrived in {end_s - mine[0].t_s:.2f} s; at least "
            f"{minimum} were expected, so edges are missing at the end of the run.",
            pytrace=False,
        )


def _check_camera(pulses: list[Pulse], end_s: float) -> None:
    """Camera pulses up to ``end_s`` are one period apart, at most 0.3 ms wide, none missing."""
    mine = [p for p in pulses if p.rise_s <= end_s]
    if not mine:
        pytest.fail("No camera pulses arrived on SMA2.", pytrace=False)
    wide = [p for p in mine if p.width_s is None or p.width_s > CAMERA_MAX_WIDTH_S]
    if wide:
        width = "no fall" if wide[0].width_s is None else f"{wide[0].width_s * 1e3:.3f} ms"
        pytest.fail(
            f"{len(wide)} camera pulses are wider than {CAMERA_MAX_WIDTH_S * 1e3:.1f} ms or "
            f"never fell; the first has {width}.",
            pytrace=False,
        )
    for i, (earlier, later) in enumerate(pairwise(mine)):
        dt = later.rise_s - earlier.rise_s
        if abs(dt - CAMERA_PERIOD_S) > _tol(CAMERA_PERIOD_S):
            pytest.fail(
                f"Camera interval {i} is {dt * 1e3:.3f} ms; expected {CAMERA_PERIOD_S * 1e3:.3f} "
                f"ms ± {_tol(CAMERA_PERIOD_S) * 1e3:.2f} ms. A double-length interval means a "
                "pulse is missing from the capture or was skipped.",
                pytrace=False,
            )
    minimum = math.floor((end_s - mine[0].rise_s - _tol(CAMERA_PERIOD_S)) / CAMERA_PERIOD_S)
    if len(mine) < minimum:
        pytest.fail(
            f"Only {len(mine)} camera pulses arrived in {end_s - mine[0].rise_s:.3f} s at "
            f"{CAMERA_RATE_HZ} Hz; at least {minimum} were expected.",
            pytrace=False,
        )


def _check_reward(pulses: list[Pulse]) -> None:
    """One reward pulse, ``REWARD_MS`` wide."""
    if len(pulses) != 1:
        pytest.fail(f"{len(pulses)} reward pulses arrived for one R{REWARD_MS}.", pytrace=False)
    width_s = REWARD_MS / 1000
    pulse = pulses[0]
    if pulse.width_s is None or abs(pulse.width_s - width_s) > _tol(width_s):
        got = "never fell" if pulse.width_s is None else f"{pulse.width_s * 1e3:.2f} ms"
        pytest.fail(
            f"The reward pulse was commanded for {REWARD_MS} ms ± {_tol(width_s) * 1e3:.2f} ms "
            f"and measured {got}.",
            pytrace=False,
        )


def _check_quiet_after(edges: list[Edge], final_s: float, what: str) -> None:
    """After the final code, ``what`` has no late edge, and its last edge is a fall."""
    late = [e for e in edges if e.t_s > final_s + QUIET_AFTER_FINAL_S]
    if late:
        pytest.fail(
            f"{what} kept running after SyncProcess shut down: {len(late)} edges later than "
            f"{QUIET_AFTER_FINAL_S:g} s after the final code, the first {late[0].t_s - final_s:.3f}"
            " s after it.",
            pytrace=False,
        )
    if not edges or edges[-1].level != 0:
        pytest.fail(
            f"{what}: the last edge in the capture is not a fall, so the pin was left high "
            "after shutdown.",
            pytrace=False,
        )


def test_teensy_through_sync_process(
    request: pytest.FixtureRequest,
    ripple: DiginRecorder,
    event_code_byte: EventCodeByte,
) -> None:
    """A session's sync path drives sync, camera, codes, and reward, and shuts down quiet.

    No wait follows the port opening: ``SyncProcess`` does not wait either, so a
    command lost right after the port opens is a production bug.
    """
    port: str = request.config.getoption("--teensy-port")
    sync_cfg = SyncConfig(backend="teensy", teensy=TeensyConfig(port=port))
    zmq_cfg = ZMQConfig(
        event_pub_address=make_ipc_address("hw_sync_ev"),
        sync_event_address=make_ipc_address("hw_sync_out"),
    )
    codes_sent = [FIRST_CODE + CODE_STEP * i for i in range(N_CODES)]
    expected = [
        _line(protocol.format_set_camera_rate(CAMERA_RATE_HZ)),
        _line(protocol.format_start_camera_trigger()),
        _line(protocol.format_start_sync()),
        *(_line(protocol.format_event_code(code)) for code in codes_sent),
        _line(protocol.format_reward_ms(REWARD_MS)),
        _line(protocol.format_event_code(FINAL_CODE)),
    ]

    ctx: zmq.Context[Any] = zmq.Context()
    publisher = EventPublisher(ctx, zmq_cfg.event_pub_address)
    log: _SyncEventLog | None = None
    try:
        ripple.clear()
        with make_sync_interface(sync_cfg, zmq_cfg, publisher=publisher) as sync:
            log = _SyncEventLog(ctx, zmq_cfg.sync_event_address)
            # A heartbeat proves the subscription is live, so no TeensyCommand is missed.
            if not _wait_until(lambda: log.heartbeats > 0, HEARTBEAT_TIMEOUT_S, ripple, log):
                pytest.fail(
                    f"No SyncHeartbeat arrived in {HEARTBEAT_TIMEOUT_S:g} s on "
                    f"{zmq_cfg.sync_event_address}.",
                    pytrace=False,
                )

            sync.set_camera_trigger_rate(CAMERA_RATE_HZ)
            sync.start_camera_trigger()
            sync.start_sync_pulses()
            for code in codes_sent:
                sync.send_event_code(code)
            sync.deliver_reward(REWARD_MS)
            _run_for(RUN_S, ripple, log)
            sync.send_event_code(FINAL_CODE)
            # Wait for the final code's record: otherwise SyncProcess can see the
            # shutdown before it writes that code.
            if not _wait_until(
                lambda: len(log.commands) >= len(expected), RECORDS_TIMEOUT_S, ripple, log
            ):
                pytest.fail(
                    f"Only {len(log.commands)} of {len(expected)} TeensyCommand records "
                    f"arrived within {RECORDS_TIMEOUT_S:g} s: "
                    f"{[c['command'] for c in log.commands]}.",
                    pytrace=False,
                )
            # Leave the factory's context with sync and the camera still running.

        _run_for(SHUTDOWN_CAPTURE_S, ripple, log)
        events = ripple.events()
    finally:
        if log is not None:
            log.close()
        publisher.close()
        ctx.term()

    assert log is not None
    _check_records(log.commands, expected)
    codes = _decoded_code_times(events, event_code_byte)
    _check_codes(codes, [*codes_sent, FINAL_CODE], log.commands[: len(expected)])
    final_s = codes[-1][1]

    sync_edges = sma_edges(events, 1)
    camera_edges = sma_edges(events, 2)
    _check_sync(sync_edges, final_s)
    _check_camera(sma_pulses(events, 2), final_s)
    _check_reward(sma_pulses(events, 3))
    _check_quiet_after(sync_edges, final_s, "Sync")
    _check_quiet_after(camera_edges, final_s, "The camera trigger")
