"""Teensy firmware tests, with the Ripple Scout as the measuring instrument.

The Teensy's outputs are wired to the Scout's digital inputs, and the tests read
what the Scout captured through ``xipppy.digin()`` (see ``ripple_digin.py``).

Prerequisites:
    1. The bench is wired per docs/teensy-bringup.md: the Teensy's SYNC_PULSE pin
       to Scout DIO BNC Input 1; the EVENT_CODE_BIT0-7 pins to the Scout inputs
       that ``--event-code-byte`` names, and EVENT_CODE_STROBE to Strobe A (SA);
       grounds shared. Pin numbers are in firmware/teensy/src/pins.h. By default
       the data inputs are D9-D16 in the Grapevine manual's labels, which are
       bits 8-15 of the parallel word (ADR-020).
    2. Trellis is running, with the parallel port in its default
       capture-on-strobe mode (ADR-014).
    3. xipppy is installed (``pixi run check-xipppy``).
    4. Nothing else has the Teensy's serial port open.

Run (takes about 3 minutes at the default 2-minute soak; ``--soak-minutes`` changes that):

    pixi run test-hardware -k teensy

Add ``--teensy-port /dev/ttyACM1`` if the Teensy is not on the default port, and
``--event-code-byte low`` if the data wires go to inputs D1-D8.
The ``bench`` fixture runs first. If the Scout cannot see the Teensy's sync
output, it fails every test in this module at once, with the likely cause.
"""

from __future__ import annotations

import contextlib
import math
import statistics
import time
from collections.abc import Iterator, Sequence
from itertools import pairwise

import pytest

from hapticore.core.config import EventCodeByte
from hapticore.recording.event_codes import decode_ripple_event_code
from hapticore.sync import protocol
from hapticore.sync.teensy_serial import TeensySerialClient

from .ripple_digin import (
    DIGIN_SAMPLE_PERIOD_S,
    DiginRecorder,
    Edge,
    Pulse,
    parallel_codes,
    sma_edges,
    sma_pulses,
)

pytestmark = [pytest.mark.hardware, pytest.mark.usefixtures("bench")]

N_BITS = 8
N_CODES = 1 << N_BITS

# Each code takes 2 ms (ADR-014: 0.5 ms settle, 1 ms strobe, 0.5 ms clear). The Scout
# samples at 10 kS/s, so measured spacings can be off by one 0.1 ms sample.
MIN_CODE_SPACING_S = 1.8e-3
MEDIAN_CODE_SPACING_S = (1.9e-3, 2.2e-3)


def _hex(values: Sequence[int], limit: int = 16) -> str:
    """Format 16-bit words as hex, or "none" if there are none; long lists are cut off."""
    if not values:
        return "none"
    text = ", ".join(f"0x{value:04X}" for value in values[:limit])
    return text if len(values) <= limit else f"{text}, … ({len(values) - limit} more)"


# Keep the event-code tests first in this module: later tests use event codes as
# timing markers.


def _decode(value: int, byte: EventCodeByte) -> str:
    """Decoded code of a raw word as text, or the decode error."""
    try:
        return str(decode_ripple_event_code(value, byte))
    except ValueError as exc:
        return f"decode error: {exc}"


@pytest.fixture
def event_code_byte(request: pytest.FixtureRequest) -> EventCodeByte:
    """The ``--event-code-byte`` option (ADR-020)."""
    byte: EventCodeByte = request.config.getoption("--event-code-byte")
    return byte


def test_event_code_walking_bits(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """Each data line arrives as exactly one code, with only its own bit set.

    The failure message lists all eight bits, so a single run shows the whole
    wiring map of the D-sub cable.
    """
    received: dict[int, list[int]] = {}
    for bit in range(N_BITS):
        sent = 1 << bit
        ripple.clear()
        teensy.write(protocol.format_event_code(sent))
        ripple.wait(0.1)
        received[sent] = [code.value for code in parallel_codes(ripple.events())]

    def decoded_ok(sent: int, values: list[int]) -> bool:
        if len(values) != 1:
            return False
        try:
            return decode_ripple_event_code(values[0], event_code_byte) == sent
        except ValueError:
            return False

    if not all(decoded_ok(sent, values) for sent, values in received.items()):
        rows = []
        for sent, values in received.items():
            row = f"  bit {sent.bit_length() - 1}: 0x{sent:04X} → {_hex(values)}"
            if not decoded_ok(sent, values):
                decoded = ", ".join(_decode(value, event_code_byte) for value in values[:4])
                row += f"   ← wrong (decoded: {decoded or 'nothing'})"
            rows.append(row)
        shifted = all(v == [s << 8] for s, v in received.items()) or all(
            v == [s] for s, v in received.items()
        )
        if shifted:
            hint = (
                "Every bit arrives shifted by 8: the cable and --event-code-byte "
                f"(currently '{event_code_byte}') disagree. Pass the other value, or "
                "move the data wires to the other byte (ADR-020). "
            )
        else:
            hint = (
                "A wrong value means a swapped, open, or shorted data wire, or a nonzero "
                "unused byte. 'none' means no code arrived at all: check the strobe wire "
                "(Teensy EVENT_CODE_STROBE, firmware/teensy/src/pins.h → Strobe A) and "
                "that Trellis captures on the strobe. "
            )
        table = "\n".join(rows)
        pytest.fail(
            "Each walking-bit event code must arrive as exactly one code that decodes "
            f"(--event-code-byte {event_code_byte}) to what was sent (sent → received raw "
            f"16-bit word):\n{table}\n{hint}"
            "Data pins are EVENT_CODE_BIT0-7 in firmware/teensy/src/pins.h. "
            "D-sub pinout: docs/teensy-bringup.md, Step 5.",
            pytrace=False,
        )


def test_event_code_all_values(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """Codes 0-255 sent in one write arrive once each, in order, 2 ms apart (ADR-014)."""
    ripple.clear()
    teensy.write(b"".join(protocol.format_event_code(value) for value in range(N_CODES)))
    ripple.wait(1.0)
    codes = parallel_codes(ripple.events())
    values = []
    for position, code in enumerate(codes):
        try:
            values.append(decode_ripple_event_code(code.value, event_code_byte))
        except ValueError as exc:
            pytest.fail(
                f"Code at position {position} has raw word 0x{code.value:04X} that does not "
                f"decode with --event-code-byte {event_code_byte}: {exc}",
                pytrace=False,
            )
    expected = list(range(N_CODES))

    if len(codes) > N_CODES:
        pytest.fail(
            f"{len(codes)} codes arrived for the {N_CODES} sent. The Scout is probably "
            "capturing on data-line changes rather than on the strobe; set Trellis back to "
            "capture on the strobe (ADR-014).",
            pytrace=False,
        )
    if values != expected:
        missing = sorted(set(expected) - set(values))
        unexpected = sorted(set(values) - set(expected))
        first = next(
            (i for i, (got, want) in enumerate(zip(values, expected, strict=False)) if got != want),
            len(values),
        )
        got = str(values[first]) if first < len(values) else "nothing"
        pytest.fail(
            f"{len(codes)} codes arrived for the {N_CODES} sent, and they are not 0-255 in "
            f"order. First difference at position {first}: expected {expected[first]}, "
            f"got {got}. Missing: {missing[:16]}. Unexpected: {unexpected[:16]}.",
            pytrace=False,
        )

    spacings = [later.t_s - earlier.t_s for earlier, later in pairwise(codes)]
    median = statistics.median(spacings)
    low, high = MEDIAN_CODE_SPACING_S
    if min(spacings) < MIN_CODE_SPACING_S or not low <= median <= high:
        pytest.fail(
            "Event codes are not spaced as the 2 ms strobe sequence should leave them: "
            f"smallest spacing {min(spacings) * 1e3:.2f} ms (at least "
            f"{MIN_CODE_SPACING_S * 1e3:.1f} ms), median {median * 1e3:.2f} ms (between "
            f"{low * 1e3:.1f} and {high * 1e3:.1f} ms).",
            pytrace=False,
        )


# ---------------------------------------------------------------------------
# Sync, camera, reward, and soak tests
#
# These use event codes as markers: each command is written in the same
# ``teensy.write()`` as an ``E<marker>`` code. The firmware runs one command per
# loop() pass, so a command takes effect 0.5-2 ms after its marker's timestamp.
# Assertions use Ripple timestamps only, never host time.
# ---------------------------------------------------------------------------

# Two Scout samples (10 kS/s), plus 100 ppm of the interval measured for the mismatch
# between the Teensy's clock and Ripple's.
EDGE_TOL_S = 2 * DIGIN_SAMPLE_PERIOD_S
CLOCK_TOL = 100e-6
MARKER_WINDOW_S = 4e-3  # a command takes effect 0 to +4 ms after its marker, plus tolerance
SYNC_HALF_PERIOD_S = 0.5
CAMERA_MAX_WIDTH_S = 0.3e-3
CAPTURE_MISS_HINT = (
    "A pulse missing from the capture is one possible cause: the Scout may not capture every "
    "100 µs pulse (part 3's scope check can tell a missed capture from a skipped pulse)."
)


def _tol(interval_s: float = 0.0) -> float:
    """Edge-time tolerance for a measurement over ``interval_s``."""
    return EDGE_TOL_S + CLOCK_TOL * interval_s


def _in_window(t_s: float, marker_s: float, delay_s: float = 0.0) -> bool:
    """Whether ``t_s`` is ``delay_s`` after a command's marker window."""
    tol = _tol(delay_s)
    return -tol <= t_s - marker_s - delay_s <= MARKER_WINDOW_S + tol


def _send(teensy: TeensySerialClient, marker: int, *commands: bytes) -> None:
    """Write marker ``E<marker>`` and the commands in one ``write()``."""
    teensy.write(protocol.format_event_code(marker) + b"".join(commands))


@contextlib.contextmanager
def _stopping_outputs(teensy: TeensySerialClient) -> Iterator[None]:
    """Stop sync and the camera trigger on exit, pass or fail."""
    try:
        yield
    finally:
        teensy.write(protocol.format_stop_sync())
        teensy.write(protocol.format_stop_camera_trigger())


def _decoded_codes(
    events: Sequence[object], byte: EventCodeByte
) -> list[tuple[int, float]]:
    """``(value, t_s)`` of every code, in arrival order; fails on one that does not decode."""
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


def _marker_times(
    events: Sequence[object], byte: EventCodeByte, markers: Sequence[int]
) -> dict[int, float]:
    """Ripple time of each marker; a marker that is missing or arrives twice fails."""
    codes = _decoded_codes(events, byte)
    times: dict[int, float] = {}
    for marker in markers:
        found = [t for value, t in codes if value == marker]
        if len(found) != 1:
            pytest.fail(
                f"Marker code {marker} arrived {len(found)} times, not once (codes seen: "
                f"{[value for value, _ in codes][:16]}). Without its timestamp the command "
                "timing cannot be measured: check the event-code tests first.",
                pytrace=False,
            )
        times[marker] = found[0]
    return times


def _check_sync_edges(edges: Sequence[Edge], start_s: float, end_s: float) -> list[Edge]:
    """Check SMA1 edges for a sync started in the marker window at ``start_s``.

    Edges are the run's, up to ``end_s``: the first is rising, 0.5 s after the
    window, every half period is 0.5 s, and none is missing. Returns the edges used.
    """
    mine = [e for e in edges if start_s - _tol() <= e.t_s <= end_s]
    if not mine:
        pytest.fail("No SMA1 edges arrived after the sync start.", pytrace=False)
    first = mine[0]
    if first.level != 1 or not _in_window(first.t_s, start_s, SYNC_HALF_PERIOD_S):
        pytest.fail(
            f"The first sync edge after S1 must be rising, {SYNC_HALF_PERIOD_S} s after the "
            f"marker window; got a {'rising' if first.level else 'falling'} edge "
            f"{first.t_s - start_s:.4f} s after the marker. A late first edge means the toggle "
            "level was stale after the last stop (start_sync() in firmware/teensy/src/main.cpp).",
            pytrace=False,
        )
    intervals = [later.t_s - earlier.t_s for earlier, later in pairwise(mine)]
    bad = [
        (i, dt) for i, dt in enumerate(intervals) if abs(dt - SYNC_HALF_PERIOD_S) > _tol(0.5)
    ]
    if bad:
        pytest.fail(
            f"{len(bad)} of {len(intervals)} sync half periods are not 0.5 s ± "
            f"{_tol(0.5) * 1e3:.2f} ms. First: interval {bad[0][0]} was {bad[0][1]:.4f} s "
            "(about 1.0 s means an edge is missing).",
            pytrace=False,
        )
    minimum = math.floor((end_s - start_s - MARKER_WINDOW_S - _tol(1.0)) / SYNC_HALF_PERIOD_S)
    if len(mine) < minimum:
        pytest.fail(
            f"Only {len(mine)} sync edges arrived in {end_s - start_s:.2f} s; at least {minimum} "
            "were expected, so edges are missing at the end of the run.",
            pytrace=False,
        )
    return mine


def _check_stopped(edges: Sequence[Edge], stop_s: float, what: str) -> None:
    """After a stop command's marker at ``stop_s``, only a pulse in flight may remain.

    Inside the marker window the edges may be one falling edge, or a rise and
    its fall (a pulse already under way); after the window there are none, and
    the pin ends low.
    """
    after = [e for e in edges if e.t_s >= stop_s - _tol()]
    late = [e for e in after if e.t_s > stop_s + MARKER_WINDOW_S + _tol()]
    if late:
        pytest.fail(
            f"{what} kept running after its stop: {len(late)} edges later than the marker "
            f"window, the first {late[0].t_s - stop_s:.4f} s after the marker.",
            pytrace=False,
        )
    levels = [e.level for e in after]
    if levels not in ([], [0], [1, 0]):
        pytest.fail(
            f"{what}: edges in the stop window have levels {levels}; expected nothing, one "
            "falling edge, or a rise and its fall. A pin left high means the stop did not drive "
            "it low.",
            pytrace=False,
        )
    if edges and edges[-1].level == 1:
        pytest.fail(
            f"{what}: the last edge in the capture is a rise, so the pin was left high after "
            "the stop.",
            pytrace=False,
        )


def _check_camera_pulses(
    pulses: Sequence[Pulse], start_s: float, end_s: float, rate_hz: int
) -> list[Pulse]:
    """Check SMA2 pulses of a camera trigger started in the marker window at ``start_s``."""
    period_s = (1_000_000 // rate_hz) * 1e-6
    mine = [p for p in pulses if start_s - _tol() <= p.rise_s <= end_s]
    minimum = math.floor((end_s - start_s - MARKER_WINDOW_S - _tol(period_s)) / period_s)
    if not mine or len(mine) < minimum:
        pytest.fail(
            f"Only {len(mine)} camera pulses arrived at {rate_hz} Hz; at least {minimum} were "
            f"expected in {end_s - start_s:.3f} s. {CAPTURE_MISS_HINT}",
            pytrace=False,
        )
    if not _in_window(mine[0].rise_s, start_s, period_s):
        pytest.fail(
            f"At {rate_hz} Hz the first camera pulse came {mine[0].rise_s - start_s:.5f} s after "
            f"the marker; expected one period ({period_s:.6f} s) after the marker window.",
            pytrace=False,
        )
    wide = [p for p in mine if p.width_s is None or p.width_s > CAMERA_MAX_WIDTH_S]
    if wide:
        width = "no fall" if wide[0].width_s is None else f"{wide[0].width_s * 1e3:.3f} ms"
        pytest.fail(
            f"{len(wide)} camera pulses at {rate_hz} Hz are wider than "
            f"{CAMERA_MAX_WIDTH_S * 1e3:.1f} ms or never fell; the first has {width}. "
            "A pin stuck high or an inverted duty cycle looks like this.",
            pytrace=False,
        )
    _check_camera_intervals(mine, [period_s])
    return mine


def _check_camera_intervals(pulses: Sequence[Pulse], periods_s: Sequence[float]) -> list[int]:
    """Every rise-to-rise interval is one of ``periods_s``; returns each one's index."""
    matched = []
    for i, (earlier, later) in enumerate(pairwise(pulses)):
        dt = later.rise_s - earlier.rise_s
        near = [k for k, p in enumerate(periods_s) if abs(dt - p) <= _tol(p)]
        if not near:
            doubled = any(abs(dt - 2 * p) <= _tol(2 * p) for p in periods_s)
            hint = f" A double-length interval: {CAPTURE_MISS_HINT}" if doubled else ""
            pytest.fail(
                f"Camera interval {i} is {dt * 1e3:.3f} ms; expected one of "
                f"{[round(p * 1e3, 3) for p in periods_s]} ms ± {_tol(periods_s[0]) * 1e3:.2f}"
                f" ms.{hint}",
                pytrace=False,
            )
        matched.append(near[0])
    return matched


def _check_reward_pulse(pulse: Pulse, marker_s: float, duration_ms: int) -> None:
    """The reward pulse starts in the marker window and is ``duration_ms`` wide."""
    width_s = duration_ms / 1000
    if not _in_window(pulse.rise_s, marker_s):
        pytest.fail(
            f"The {duration_ms} ms reward started {pulse.rise_s - marker_s:.4f} s after its "
            "marker; it must start inside the marker window.",
            pytrace=False,
        )
    if pulse.width_s is None or abs(pulse.width_s - width_s) > _tol(width_s):
        got = "never fell" if pulse.width_s is None else f"{pulse.width_s * 1e3:.2f} ms"
        pytest.fail(
            f"The reward pulse was commanded for {duration_ms} ms ± "
            f"{_tol(width_s) * 1e3:.2f} ms and measured {got}.",
            pytrace=False,
        )


# ---- Sync (SMA1) -------------------------------------------------------------


def test_sync_cadence(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """Over 10 s every sync half period is 0.5 s, with no missing edges."""
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(teensy, 1, protocol.format_start_sync())
        ripple.wait(10.25)
        events = ripple.events()
    start = _marker_times(events, event_code_byte, [1])[1]
    edges = _check_sync_edges(sma_edges(events, 1), start, start + 10.2)
    assert len(edges) >= 19


def test_sync_first_edge_is_rising(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """The first edge after S1 is rising, 0.5 s after the marker window."""
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(teensy, 1, protocol.format_start_sync())
        ripple.wait(1.2)
        events = ripple.events()
    start = _marker_times(events, event_code_byte, [1])[1]
    _check_sync_edges(sma_edges(events, 1), start, start + 1.15)


def test_sync_restart_starts_rising(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """After a stop with the pin high, S1 again starts with a rising edge 0.5 s later."""
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(teensy, 1, protocol.format_start_sync())
        ripple.wait(0.7)  # rises at 0.5 s, falls at 1.0 s: the pin is high now
        events = ripple.events()
        edges = sma_edges(events, 1)
        if not edges or edges[-1].level != 1:
            pytest.fail(
                "The sync pin should be high 0.7 s after S1 but the last SMA1 edge is not "
                "rising; the restart case cannot be set up.",
                pytrace=False,
            )
        _send(teensy, 2, protocol.format_stop_sync())
        ripple.wait(0.1)
        _send(teensy, 3, protocol.format_start_sync())
        ripple.wait(1.2)
        events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2, 3])
    _check_sync_edges(sma_edges(events, 1), markers[3], markers[3] + 1.15)


def test_sync_stop(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """After S0 at most one falling edge appears, in the marker window, then none for 1.5 s."""
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(teensy, 1, protocol.format_start_sync())
        ripple.wait(0.7)  # rises at 0.5 s, falls at 1.0 s: the pin is high now
        edges = sma_edges(ripple.events(), 1)
        if not edges or edges[-1].level != 1:
            pytest.fail(
                "The sync pin should be high 0.7 s after S1 but the last SMA1 edge is not "
                "rising; the stop case cannot be set up.",
                pytrace=False,
            )
        _send(teensy, 2, protocol.format_stop_sync())
        ripple.wait(1.5)
        events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2])
    _check_stopped(sma_edges(events, 1), markers[2], "Sync")


# ---- Camera trigger (SMA2) ---------------------------------------------------


@pytest.mark.parametrize("rate_hz", [1, 30, 60, 120, 500])
def test_camera_pulses(
    teensy: TeensySerialClient,
    ripple: DiginRecorder,
    event_code_byte: EventCodeByte,
    rate_hz: int,
) -> None:
    """Rising edges are one period apart; every pulse is present and at most 0.3 ms wide."""
    run_s = 5.5 if rate_hz == 1 else max(1.0, 20.5 / rate_hz)
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(
            teensy,
            1,
            protocol.format_set_camera_rate(rate_hz),
            protocol.format_start_camera_trigger(),
        )
        ripple.wait(run_s)
        _send(teensy, 2, protocol.format_stop_camera_trigger())
        ripple.wait(0.1)
        events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2])
    _check_camera_pulses(sma_pulses(events, 2), markers[1], markers[2], rate_hz)


def test_camera_rate_changes_while_running(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """Changing 60 → 120 → 30 Hz leaves only those periods, with no wide or missing pulse."""
    rates = [60, 120, 30]
    periods = [(1_000_000 // rate) * 1e-6 for rate in rates]
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(
            teensy, 1, protocol.format_set_camera_rate(60), protocol.format_start_camera_trigger()
        )
        ripple.wait(0.5)
        _send(teensy, 2, protocol.format_set_camera_rate(120))
        ripple.wait(0.5)
        _send(teensy, 3, protocol.format_set_camera_rate(30))
        ripple.wait(1.0)
        _send(teensy, 4, protocol.format_stop_camera_trigger())
        ripple.wait(0.1)
        events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2, 3, 4])
    pulses = [
        p
        for p in sma_pulses(events, 2)
        if markers[1] - _tol() <= p.rise_s <= markers[4]
    ]
    if not pulses:
        pytest.fail(
            f"No camera pulses arrived between the T1 and T4 markers. {CAPTURE_MISS_HINT}",
            pytrace=False,
        )
    wide = [p for p in pulses if p.width_s is None or p.width_s > CAMERA_MAX_WIDTH_S]
    if wide:
        pytest.fail(
            f"{len(wide)} camera pulses are wider than {CAMERA_MAX_WIDTH_S * 1e3:.1f} ms or "
            "never fell.",
            pytrace=False,
        )
    if not _in_window(pulses[0].rise_s, markers[1], periods[0]):
        pytest.fail(
            "The first 60 Hz camera pulse is not one period after the T1 marker.", pytrace=False
        )
    stages = _check_camera_intervals(pulses, periods)
    if sorted(stages) != stages or set(stages) != {0, 1, 2}:
        pytest.fail(
            f"Camera intervals should step through 60, 120, then 30 Hz; their stages were "
            f"{stages}.",
            pytrace=False,
        )


def test_camera_stop(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """After T0 at 60 Hz no pulse follows the marker window, for 0.5 s."""
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(
            teensy, 1, protocol.format_set_camera_rate(60), protocol.format_start_camera_trigger()
        )
        ripple.wait(0.3)
        _send(teensy, 2, protocol.format_stop_camera_trigger())
        ripple.wait(0.5)
        events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2])
    _check_stopped(sma_edges(events, 2), markers[2], "The camera trigger")


# ---- Reward (SMA3) -----------------------------------------------------------


@pytest.mark.parametrize("duration_ms", [50, 100, 300, 1000, protocol.REWARD_MS_MAX])
def test_reward_width(
    teensy: TeensySerialClient,
    ripple: DiginRecorder,
    event_code_byte: EventCodeByte,
    duration_ms: int,
) -> None:
    """One reward gives one pulse of the commanded width, starting in the marker window."""
    ripple.clear()
    _send(teensy, 1, protocol.format_reward_ms(duration_ms))
    ripple.wait(duration_ms / 1000 + 0.3)
    events = ripple.events()
    marker = _marker_times(events, event_code_byte, [1])[1]
    pulses = sma_pulses(events, 3)
    if len(pulses) != 1:
        pytest.fail(f"{len(pulses)} reward pulses arrived for one R{duration_ms}.", pytrace=False)
    _check_reward_pulse(pulses[0], marker, duration_ms)


def test_reward_overlap(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """A code mid-reward lands inside the pulse; a second R mid-reward is dropped."""
    ripple.clear()
    _send(teensy, 1, protocol.format_reward_ms(1000))
    ripple.wait(0.3)
    _send(teensy, 2)
    ripple.wait(0.2)
    _send(teensy, 3, protocol.format_reward_ms(100))
    ripple.wait(1.3)
    events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2, 3])
    pulses = sma_pulses(events, 3)
    if len(pulses) != 1:
        pytest.fail(
            f"{len(pulses)} reward pulses arrived; the second R sent mid-reward must produce none.",
            pytrace=False,
        )
    _check_reward_pulse(pulses[0], markers[1], 1000)
    assert pulses[0].width_s is not None
    for marker in (2, 3):
        if not pulses[0].rise_s < markers[marker] < pulses[0].rise_s + pulses[0].width_s:
            pytest.fail(
                f"Marker {marker}, sent mid-reward, is not inside the reward pulse: serial "
                "handling stalled or the pulse ended early.",
                pytrace=False,
            )


def test_reward_back_to_back(
    teensy: TeensySerialClient, ripple: DiginRecorder, event_code_byte: EventCodeByte
) -> None:
    """Two 100 ms rewards 150 ms apart give two pulses, each in its own marker window."""
    ripple.clear()
    _send(teensy, 1, protocol.format_reward_ms(100))
    ripple.wait(0.15)
    _send(teensy, 2, protocol.format_reward_ms(100))
    ripple.wait(0.5)
    events = ripple.events()
    markers = _marker_times(events, event_code_byte, [1, 2])
    pulses = sma_pulses(events, 3)
    if len(pulses) != 2:
        pytest.fail(f"{len(pulses)} reward pulses arrived for two rewards.", pytrace=False)
    _check_reward_pulse(pulses[0], markers[1], 100)
    _check_reward_pulse(pulses[1], markers[2], 100)


# ---- Soak --------------------------------------------------------------------

SOAK_CODE_PERIOD_S = 0.05
SOAK_REWARD_PERIOD_S = 2.0
SOAK_REWARD_MS = 100
SOAK_CAMERA_HZ = 60
MAX_CLOCK_MISMATCH_PPM = 100.0


def test_soak(
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    teensy: TeensySerialClient,
    ripple: DiginRecorder,
    event_code_byte: EventCodeByte,
) -> None:
    """Sync, 60 Hz camera, a reward every 2 s, and a code every 50 ms, all accounted for.

    Duration is ``--soak-minutes``. Codes must arrive once each, in order, and
    decode strictly (ADR-020). The Teensy-vs-Ripple clock mismatch comes from the
    sync edges; it is printed even when the test passes.
    """
    minutes: float = request.config.getoption("--soak-minutes")
    run_s = minutes * 60
    sent: list[int] = [0]  # code 0 is the start marker; 1-255 follow, cycling
    rewarded: list[int] = []  # index in ``sent`` of each code that carried a reward
    ripple.clear()
    with _stopping_outputs(teensy):
        _send(
            teensy,
            0,
            protocol.format_start_sync(),
            protocol.format_set_camera_rate(SOAK_CAMERA_HZ),
            protocol.format_start_camera_trigger(),
        )
        begin = time.monotonic()
        next_code = begin + SOAK_CODE_PERIOD_S
        next_reward = begin + SOAK_REWARD_PERIOD_S
        while next_code - begin < run_s:
            ripple.wait(max(next_code - time.monotonic(), 0.0))
            code = 1 + (len(sent) - 1) % 255
            reward = next_code >= next_reward and run_s - (next_code - begin) > 0.5
            if reward:
                rewarded.append(len(sent))
                next_reward += SOAK_REWARD_PERIOD_S
                _send(teensy, code, protocol.format_reward_ms(SOAK_REWARD_MS))
            else:
                _send(teensy, code)
            sent.append(code)
            next_code += SOAK_CODE_PERIOD_S
        ripple.wait(0.3)  # the last reward ends, and the last codes land
        events = ripple.events()

    codes = _decoded_codes(events, event_code_byte)
    values = [value for value, _ in codes]
    if values != sent:
        first = next(
            (i for i, (got, want) in enumerate(zip(values, sent, strict=False)) if got != want),
            min(len(values), len(sent)),
        )
        got = values[first] if first < len(values) else "nothing"
        want = sent[first] if first < len(sent) else "nothing"
        pytest.fail(
            f"{len(values)} codes arrived for the {len(sent)} sent; they must arrive once each, "
            f"in order. First difference at position {first}: expected {want}, got {got}.",
            pytrace=False,
        )
    times = [t for _, t in codes]
    start_s, end_s = times[0], times[-1]

    edges = _check_sync_edges(sma_edges(events, 1), start_s, end_s)
    _check_camera_pulses(sma_pulses(events, 2), start_s, end_s, SOAK_CAMERA_HZ)
    reward_pulses = sma_pulses(events, 3)
    if len(reward_pulses) != len(rewarded):
        pytest.fail(
            f"{len(reward_pulses)} reward pulses arrived for {len(rewarded)} rewards sent.",
            pytrace=False,
        )
    for pulse, index in zip(reward_pulses, rewarded, strict=True):
        _check_reward_pulse(pulse, times[index], SOAK_REWARD_MS)

    intervals = len(edges) - 1
    ppm = ((edges[-1].t_s - edges[0].t_s) / (SYNC_HALF_PERIOD_S * intervals) - 1) * 1e6
    with capsys.disabled():
        print(
            f"\nSoak {minutes:g} min: {len(sent)} codes, {len(edges)} sync edges, "
            f"{len(reward_pulses)} rewards; Teensy-vs-Ripple clock mismatch {ppm:+.1f} ppm "
            f"(limit ±{MAX_CLOCK_MISMATCH_PPM:g})"
        )
    assert abs(ppm) < MAX_CLOCK_MISMATCH_PPM, f"clock mismatch {ppm:+.1f} ppm"
