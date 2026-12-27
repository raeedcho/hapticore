"""Readers for the behavior TSVs and ``notes.tsv``.

Each reader takes a path and returns a pandas DataFrame. Numbers are parsed
(integer columns use the nullable ``Int64``), ``success`` and ``no_reply``
become booleans, empty cells become missing values, and JSON columns become
Python objects. The header must equal the columns that the format version's
snapshot lists for the file.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

import pandas as pd

from hapticore.data_format import snapshot
from hapticore.io.errors import FormatMismatchError, check_supported_version

_FLOAT = "float"
_INT = "int"
_BOOL = "bool"
_STR = "str"
_JSON = "json"

_SCHEMAS: dict[str, dict[str, str]] = {
    "events.tsv": {
        "timestamp_s": _FLOAT, "trial_number": _INT, "msg_type": _STR, "name": _STR,
        "event_code": _INT, "trigger": _STR, "data": _JSON,
    },
    "trials.tsv": {
        "timestamp_s": _FLOAT, "trial_number": _INT, "block_number": _INT, "outcome": _STR,
        "condition": _JSON, "params": _JSON, "extra_data": _JSON,
    },
    "params.tsv": {
        "timestamp_s": _FLOAT, "trial_number": _INT, "param": _STR,
        "old_value": _JSON, "new_value": _JSON,
    },
    "display.tsv": {
        "flip_time_s": _FLOAT, "sequence": _INT, "command_time_s": _FLOAT,
        "photodiode": _INT, "changes": _JSON,
    },
    "fields.tsv": {
        "timestamp_s": _FLOAT, "trial_number": _INT, "success": _BOOL, "no_reply": _BOOL,
        "error": _STR, "field": _JSON,
    },
    "audio.tsv": {"timestamp_s": _FLOAT, "cue": _STR},
    "teensy_commands.tsv": {"timestamp_s": _FLOAT, "sequence": _INT, "command": _STR},
    "notes.tsv": {
        "timestamp_s": _FLOAT, "time_utc": _STR, "trial_number": _INT,
        "segment": _STR, "text": _STR,
    },
}


def _parse_json(text: str) -> Any:
    return json.loads(text) if text else None


def _parse_bool(text: str) -> Any:
    if text == "":
        return pd.NA
    if text in ("1", "True", "true"):
        return True
    if text in ("0", "False", "false"):
        return False
    raise ValueError(f"not a boolean: {text!r}")


def _convert(column: pd.Series, kind: str) -> pd.Series:
    """Convert a column of raw strings to its parsed type."""
    if kind == _FLOAT:
        return pd.to_numeric(column.replace("", pd.NA)).astype("float64")
    if kind == _INT:
        return pd.to_numeric(column.replace("", pd.NA)).astype("Int64")
    if kind == _BOOL:
        return pd.Series([_parse_bool(v) for v in column], index=column.index, dtype="boolean")
    if kind == _JSON:
        return pd.Series([_parse_json(v) for v in column], index=column.index, dtype=object)
    return column.replace("", pd.NA).astype(object)


def _read_table(
    path: str | Path, name: str, data_format_version: int,
) -> pd.DataFrame:
    path = Path(path)
    check_supported_version(data_format_version)
    expected = list(snapshot(data_format_version)["tsv_headers"][name])
    if not path.is_file():
        raise FormatMismatchError(
            f"Missing file {path}: format version {data_format_version} lists {name} "
            f"(columns {expected})"
        )
    with path.open(encoding="utf-8", newline="") as f:
        header_line = f.readline().rstrip("\r\n")
    header = header_line.split("\t") if header_line else []
    if header != expected:
        raise FormatMismatchError(
            f"{path} does not match format version {data_format_version}: "
            f"header is {header}, expected {expected}"
        )
    raw = pd.read_csv(
        path, sep="\t", dtype=str, keep_default_na=False, na_filter=False,
        quoting=csv.QUOTE_NONE, encoding="utf-8",
    )
    schema = _SCHEMAS[name]
    try:
        for column, kind in schema.items():
            raw[column] = _convert(raw[column], kind)
    except (ValueError, TypeError) as exc:
        raise FormatMismatchError(f"{path} has a value that can't be parsed: {exc}") from exc
    return raw


def read_events(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``events.tsv``: state transitions and trial events (``data`` is JSON)."""
    return _read_table(path, "events.tsv", data_format_version)


def read_trials(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``trials.tsv`` (``condition``, ``params`` and ``extra_data`` are JSON)."""
    return _read_table(path, "trials.tsv", data_format_version)


def read_params(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``params.tsv`` (``old_value`` and ``new_value`` are JSON)."""
    return _read_table(path, "params.tsv", data_format_version)


def read_display(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``display.tsv`` (``changes`` is JSON; ``photodiode`` is missing when off)."""
    return _read_table(path, "display.tsv", data_format_version)


def read_fields(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``fields.tsv`` (``success``, ``no_reply`` are booleans; ``field`` is JSON)."""
    return _read_table(path, "fields.tsv", data_format_version)


def read_audio(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``audio.tsv``: one row per audio cue played."""
    return _read_table(path, "audio.tsv", data_format_version)


def read_teensy_commands(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``teensy_commands.tsv``: one row per line written to the Teensy."""
    return _read_table(path, "teensy_commands.tsv", data_format_version)


def read_notes(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read a session's ``notes.tsv``."""
    return _read_table(path, "notes.tsv", data_format_version)
