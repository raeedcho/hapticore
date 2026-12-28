"""``Segment`` and ``Session``: lazy views of a session directory.

Nothing here writes into a session directory. A ``Segment`` reads its receipt
when created and each table on first access; a ``Session`` reads its receipt
and finds its segments the same way.
"""

from __future__ import annotations

import warnings
from functools import cached_property
from pathlib import Path
from typing import Any

import pandas as pd

from hapticore.io.errors import (
    FormatMismatchError,
    IncompleteSegmentWarning,
    check_supported_version,
)
from hapticore.io.haptic import read_haptic
from hapticore.io.receipts import read_receipt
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

_SEGMENT_RECEIPT = "segment_receipt.json"
_SESSION_RECEIPT = "session_receipt.json"
_NOTES = "notes.tsv"


def _load_receipt(directory: Path, file_name: str, what: str) -> dict[str, Any]:
    if not directory.is_dir():
        raise FileNotFoundError(f"{what} directory not found: {directory}")
    path = directory / file_name
    if not path.is_file():
        raise FormatMismatchError(f"Missing file {path}: not a {what} directory")
    receipt = read_receipt(path)
    if "data_format_version" not in receipt:
        raise FormatMismatchError(f"{path} has no data_format_version")
    check_supported_version(receipt["data_format_version"])
    return receipt


def _param_specs(receipt: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    """The receipt's ``param_specs`` keyed by name; ``None`` for version 1."""
    entries = receipt.get("param_specs")
    if entries is None:
        return None
    return {str(entry["name"]): dict(entry) for entry in entries}


class Segment:
    """One recording segment, from its directory (``seg-001``, …).

    The receipt is read at creation. Tables are read on first access and
    cached. A segment whose receipt says ``complete: false`` still loads, with
    an ``IncompleteSegmentWarning``.

    Raises:
        UnsupportedFormatError: the receipt's ``data_format_version`` is unknown.
        FormatMismatchError: the receipt is missing or lacks a required key.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.receipt: dict[str, Any] = _load_receipt(self.path, _SEGMENT_RECEIPT, "segment")
        for key in ("label", "complete"):
            if key not in self.receipt:
                raise FormatMismatchError(f"{self.path / _SEGMENT_RECEIPT} has no {key!r}")
        if not self.complete:
            warnings.warn(
                f"Segment {self.label!r} in {self.path} is incomplete "
                "(its receipt says complete: false)",
                IncompleteSegmentWarning,
                stacklevel=2,
            )

    def __repr__(self) -> str:
        return f"Segment({str(self.path)!r}, label={self.label!r}, complete={self.complete})"

    @property
    def label(self) -> str:
        return str(self.receipt["label"])

    @property
    def complete(self) -> bool:
        return bool(self.receipt["complete"])

    @property
    def data_format_version(self) -> int:
        return int(self.receipt["data_format_version"])

    @property
    def config(self) -> dict[str, Any]:
        """The raw ``config_snapshot`` dict from the receipt."""
        try:
            config: dict[str, Any] = self.receipt["config_snapshot"]
        except KeyError:
            raise FormatMismatchError(
                f"{self.path / _SEGMENT_RECEIPT} has no 'config_snapshot'"
            ) from None
        return config

    @cached_property
    def event_codes(self) -> dict[int, str]:
        """Each event code mapped to its state name, from the receipt."""
        try:
            entries = self.receipt["event_codes"]
        except KeyError:
            raise FormatMismatchError(
                f"{self.path / _SEGMENT_RECEIPT} has no 'event_codes'"
            ) from None
        return {int(entry["code"]): str(entry["name"]) for entry in entries}

    @cached_property
    def param_specs(self) -> dict[str, dict[str, Any]] | None:
        """Each task parameter's spec keyed by name; ``None`` for a version-1 recording."""
        return _param_specs(self.receipt)

    def _table_path(self, name: str) -> Path:
        """Find ``behavior/*_{name}.tsv``; the writer prefixes the session and label."""
        behavior = self.path / "behavior"
        matches = sorted(behavior.glob(f"*_{name}.tsv")) if behavior.is_dir() else []
        if not matches:
            raise FormatMismatchError(
                f"Missing file: no {name}.tsv under {behavior} (format version "
                f"{self.data_format_version} lists behavior/{name}.tsv)"
            )
        if len(matches) > 1:
            raise FormatMismatchError(f"Several files match {name}.tsv in {behavior}: {matches}")
        return matches[0]

    @cached_property
    def haptic(self) -> pd.DataFrame:
        """The haptic state stream from ``behavior/*_haptic.msgpack``; see ``read_haptic``."""
        behavior = self.path / "behavior"
        matches = sorted(behavior.glob("*_haptic.msgpack")) if behavior.is_dir() else []
        if not matches:
            raise FormatMismatchError(
                f"Missing file: no haptic.msgpack under {behavior} (format version "
                f"{self.data_format_version} lists behavior/haptic.msgpack)"
            )
        if len(matches) > 1:
            raise FormatMismatchError(
                f"Several files match haptic.msgpack in {behavior}: {matches}"
            )
        return read_haptic(matches[0], data_format_version=self.data_format_version)

    @cached_property
    def events(self) -> pd.DataFrame:
        return read_events(self._table_path("events"), data_format_version=self.data_format_version)

    @cached_property
    def trials(self) -> pd.DataFrame:
        return read_trials(self._table_path("trials"), data_format_version=self.data_format_version)

    @cached_property
    def params(self) -> pd.DataFrame:
        return read_params(self._table_path("params"), data_format_version=self.data_format_version)

    @cached_property
    def display(self) -> pd.DataFrame:
        return read_display(
            self._table_path("display"), data_format_version=self.data_format_version,
        )

    @cached_property
    def fields(self) -> pd.DataFrame:
        return read_fields(self._table_path("fields"), data_format_version=self.data_format_version)

    @cached_property
    def audio(self) -> pd.DataFrame:
        return read_audio(self._table_path("audio"), data_format_version=self.data_format_version)

    @cached_property
    def teensy_commands(self) -> pd.DataFrame:
        return read_teensy_commands(
            self._table_path("teensy_commands"), data_format_version=self.data_format_version,
        )


class Session:
    """One session, from its directory (``ses-{YYYYMMDD}_{NNN}``).

    The receipt is read at creation. ``notes`` and ``segments`` load on first
    access; segments come in label order.

    Raises:
        UnsupportedFormatError: the receipt's ``data_format_version`` is unknown.
        FormatMismatchError: the receipt is missing.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.receipt: dict[str, Any] = _load_receipt(self.path, _SESSION_RECEIPT, "session")

    def __repr__(self) -> str:
        return f"Session({str(self.path)!r})"

    @property
    def data_format_version(self) -> int:
        return int(self.receipt["data_format_version"])

    @property
    def complete(self) -> bool:
        return bool(self.receipt.get("complete", False))

    @cached_property
    def param_specs(self) -> dict[str, dict[str, Any]] | None:
        """Each task parameter's spec keyed by name; ``None`` for a version-1 recording."""
        return _param_specs(self.receipt)

    @cached_property
    def notes(self) -> pd.DataFrame:
        return read_notes(self.path / _NOTES, data_format_version=self.data_format_version)

    @cached_property
    def segments(self) -> list[Segment]:
        """Every segment directory (one holding a segment receipt), in label order."""
        found = [
            Segment(d)
            for d in self.path.iterdir()
            if d.is_dir() and (d / _SEGMENT_RECEIPT).is_file()
        ]
        return sorted(found, key=lambda segment: segment.label)
