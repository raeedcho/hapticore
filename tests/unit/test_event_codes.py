"""Tests for the Ripple event-code decoder (ADR-020)."""

from __future__ import annotations

import pytest

from hapticore.recording.event_codes import decode_ripple_event_code


def test_december_8_bench_words_decode_with_high_byte() -> None:
    words = [0xAA00, 0x5500, 0xFF00, 0x0100, 0x8000, 0x0000]
    codes = [decode_ripple_event_code(word, "high") for word in words]
    assert codes == [170, 85, 255, 1, 128, 0]


@pytest.mark.parametrize("code", range(256))
def test_round_trip_low(code: int) -> None:
    assert decode_ripple_event_code(code, "low") == code


@pytest.mark.parametrize("code", range(256))
def test_round_trip_high(code: int) -> None:
    assert decode_ripple_event_code(code << 8, "high") == code


@pytest.mark.parametrize(
    ("word", "byte"),
    [
        (0x00AA, "high"),
        (0xAA01, "high"),
        (0xAA00, "low"),
        (0x0101, "low"),
        (-1, "low"),
        (-1, "high"),
        (0x10000, "low"),
        (0x10000, "high"),
    ],
)
def test_invalid_word_raises(word: int, byte: str) -> None:
    with pytest.raises(ValueError, match=byte):
        decode_ripple_event_code(word, byte)  # type: ignore[arg-type]


def test_error_message_gives_raw_hex_value() -> None:
    with pytest.raises(ValueError, match="0xAA01"):
        decode_ripple_event_code(0xAA01, "high")


def test_module_does_not_import_xipppy() -> None:
    import subprocess
    import sys

    code = (
        "import sys; import hapticore.recording.event_codes; "
        "assert 'xipppy' not in sys.modules; "
        "assert 'hapticore.recording.xipppy_client' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
