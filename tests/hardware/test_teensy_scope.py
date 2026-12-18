"""Teensy checks that only an oscilloscope can make.

The Ripple Scout samples its inputs at 10 kS/s, which is too coarse for a 100 µs
pulse's width or an ISR's jitter. These checks need a scope and an operator, so
they are marked ``interactive`` as well as ``hardware`` and run with
``pixi run test-interactive -k teensy`` (``-s`` is required; without it they skip).

Each check starts with a setup prompt, before it drives any output. The ``teensy``
fixture is requested only after the operator answers, so a run without ``-s``
skips each check without opening the serial port. Pin names are the constants in
``firmware/teensy/src/pins.h``.
"""

from __future__ import annotations

import time

import pytest

from hapticore.sync import protocol
from hapticore.sync.teensy_serial import TeensySerialClient

from .conftest import user_confirms

pytestmark = [pytest.mark.hardware, pytest.mark.interactive]

CAMERA_RATE_HZ = 60
LOAD_CODE_PERIOD_S = 0.05
LOAD_REWARD_PERIOD_S = 2.0
LOAD_REWARD_MS = 100
CAMERA_PULSE_US = 100


def _stop_outputs(teensy: TeensySerialClient) -> None:
    """Stop sync and the camera trigger."""
    teensy.write(protocol.format_stop_sync())
    teensy.write(protocol.format_stop_camera_trigger())


def _confirm_setup(prompt: str) -> None:
    """Ask the operator to set up the scope; skip the check if they are not ready."""
    if not user_confirms(prompt):
        pytest.skip("Operator is not ready to run the scope check")


def test_teensy_scope_camera_pulse_width(request: pytest.FixtureRequest) -> None:
    """At 60 Hz each CAMERA_TRIGGER pulse is 100 µs ± 1 µs wide, as the scope measures it."""
    _confirm_setup(
        "Scope setup: probe the Teensy CAMERA_TRIGGER pin (firmware/teensy/src/pins.h) with "
        "the ground clip on a Teensy GND. Trigger on the rising edge, about 20 µs/div, and "
        "enable a pulse-width measurement. The check will run the camera at "
        f"{CAMERA_RATE_HZ} Hz. Is the scope ready?"
    )
    teensy: TeensySerialClient = request.getfixturevalue("teensy")
    try:
        teensy.write(protocol.format_set_camera_rate(CAMERA_RATE_HZ))
        teensy.write(protocol.format_start_camera_trigger())
        confirmed = user_confirms(
            f"The camera trigger is running at {CAMERA_RATE_HZ} Hz. Is each pulse "
            f"{CAMERA_PULSE_US} µs ± 1 µs wide?"
        )
    finally:
        teensy.write(protocol.format_stop_camera_trigger())
    assert confirmed, f"Operator measured a camera pulse width outside {CAMERA_PULSE_US} µs ± 1 µs"


def test_teensy_scope_sync_jitter_under_load(request: pytest.FixtureRequest) -> None:
    """Under the soak's load, the SYNC_PULSE edge 500 ms after a rising edge jitters < 1 µs (ADR-013).

    The scope triggers on a rising edge and displays the falling edge 500 ms later, so
    the trace measures that edge's jitter against the trigger, not the rising edge itself.

    The load runs for ``--soak-minutes``: sync, the camera at 60 Hz, a 100 ms
    reward every 2 s, and a code every 50 ms. It is written directly with
    ``protocol.format_*`` so this check does not depend on ``test_soak``.
    """
    minutes: float = request.config.getoption("--soak-minutes")
    _confirm_setup(
        "Scope setup: probe the Teensy SYNC_PULSE pin (firmware/teensy/src/pins.h) with the "
        "ground clip on a Teensy GND. Trigger on the rising edge and set a 500 ms horizontal "
        "(trigger) delay, about 1 µs/div, with infinite persistence. The edge in view must be a "
        "falling edge; a rising edge means you are looking at the trigger itself, which has no "
        "jitter. The load runs for "
        f"{minutes:g} min: sync, a {CAMERA_RATE_HZ} Hz camera, a {LOAD_REWARD_MS} ms reward "
        f"every {LOAD_REWARD_PERIOD_S:g} s, and a code every {LOAD_CODE_PERIOD_S * 1e3:.0f} ms. "
        "Is the scope ready?"
    )
    teensy: TeensySerialClient = request.getfixturevalue("teensy")
    run_s = minutes * 60
    try:
        teensy.write(
            protocol.format_start_sync()
            + protocol.format_set_camera_rate(CAMERA_RATE_HZ)
            + protocol.format_start_camera_trigger()
        )
        print(f"\nLoad running for {minutes:g} min. Watch the trace build up on the scope.")
        begin = time.monotonic()
        next_code = begin + LOAD_CODE_PERIOD_S
        next_reward = begin + LOAD_REWARD_PERIOD_S
        sent = 0
        while next_code - begin < run_s:
            time.sleep(max(next_code - time.monotonic(), 0.0))
            data = protocol.format_event_code(1 + sent % 255)
            if next_code >= next_reward and run_s - (next_code - begin) > 0.5:
                data += protocol.format_reward_ms(LOAD_REWARD_MS)
                next_reward += LOAD_REWARD_PERIOD_S
            teensy.write(data)
            sent += 1
            next_code += LOAD_CODE_PERIOD_S
    finally:
        _stop_outputs(teensy)
    confirmed = user_confirms(
        "The load has stopped; the scope's infinite persistence keeps the trace. Is the trace "
        "narrower than 1 µs (ADR-013's figure for ISR jitter)? Measure its width and record "
        "it in the PR description: it is the before figure for ADR-023's step 1."
    )
    assert confirmed, "Operator measured sync jitter of 1 µs or more"
