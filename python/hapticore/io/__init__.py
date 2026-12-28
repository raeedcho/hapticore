"""Read Hapticore session directories.

Layers, each depending only on earlier ones (ADR-025): table and receipt
readers, then ``Segment`` and ``Session``, then the NWB export. Nothing here imports rig-only
modules (PyQt6, sounddevice, PsychoPy, zmq), and nothing writes into a
session directory. Needs the ``io`` extra (pandas).
"""

from __future__ import annotations

from pathlib import Path

from hapticore.io.errors import (
    SUPPORTED_FORMAT_VERSIONS,
    FormatMismatchError,
    IncompleteSegmentWarning,
    TruncatedStreamWarning,
    UnsupportedFormatError,
)
from hapticore.io.haptic import read_haptic
from hapticore.io.receipts import read_receipt
from hapticore.io.session import Segment, Session
from hapticore.io.tables import (
    read_audio,
    read_display,
    read_events,
    read_fields,
    read_notes,
    read_params,
    read_teensy_commands,
    read_trials,
)


def load_session(path: str | Path) -> Session:
    """Open the session directory at ``path``."""
    return Session(path)


def load_segment(path: str | Path) -> Segment:
    """Open the segment directory at ``path``."""
    return Segment(path)


def export_nwb(session_dir: str | Path, out_path: str | Path, *, overwrite: bool = False) -> Path:
    """Export the session at ``session_dir`` to one NWB file at ``out_path``.

    pynwb loads on first use, so reading sessions stays light. See
    ``hapticore.io.nwb.export_nwb``.
    """
    from hapticore.io.nwb import export_nwb as _export_nwb

    return _export_nwb(session_dir, out_path, overwrite=overwrite)


__all__ = [
    "SUPPORTED_FORMAT_VERSIONS",
    "FormatMismatchError",
    "IncompleteSegmentWarning",
    "Segment",
    "Session",
    "TruncatedStreamWarning",
    "UnsupportedFormatError",
    "export_nwb",
    "load_segment",
    "load_session",
    "read_audio",
    "read_display",
    "read_events",
    "read_fields",
    "read_haptic",
    "read_notes",
    "read_params",
    "read_receipt",
    "read_teensy_commands",
    "read_trials",
]
