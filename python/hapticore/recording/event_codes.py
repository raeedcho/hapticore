"""Decode Ripple parallel-port words into Teensy event codes (ADR-020).

The Scout captures a 16-bit parallel word per strobe, but the Teensy drives only
8 data lines. ``RippleRecordingConfig.event_code_byte`` declares which byte of
the word carries them. Every place that turns a parallel value into an event
code must use :func:`decode_ripple_event_code`.

This module must not import xipppy, directly or through ``xipppy_client``, so
offline tools can use it.
"""

from __future__ import annotations

from hapticore.core.config import EventCodeByte

_PARALLEL_MAX = 0xFFFF


def decode_ripple_event_code(parallel: int, byte: EventCodeByte) -> int:
    """Return the event code (0-255) held in the configured byte of ``parallel``.

    Raises:
        ValueError: if ``parallel`` is outside 0-0xFFFF, if the unused byte is
            nonzero (the setting does not match the cable, or a line is faulty),
            or if ``byte`` is not ``"low"`` or ``"high"``.
    """
    if byte not in ("low", "high"):
        raise ValueError(f"event_code_byte must be 'low' or 'high', got {byte!r}")
    if not 0 <= parallel <= _PARALLEL_MAX:
        raise ValueError(
            f"Parallel value {parallel:#x} is outside 0-0xFFFF "
            f"(event_code_byte={byte!r})"
        )
    low = parallel & 0xFF
    high = parallel >> 8
    code, unused = (low, high) if byte == "low" else (high, low)
    if unused != 0:
        raise ValueError(
            f"Parallel value 0x{parallel:04X} has a nonzero unused byte, but "
            f"event_code_byte={byte!r} expects only the {byte} byte to be set. "
            "The setting may not match the cable, or a data line is faulty (ADR-020)."
        )
    return code
