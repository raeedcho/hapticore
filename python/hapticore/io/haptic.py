"""Reader for ``behavior/haptic.msgpack``, the haptic server's state stream."""

from __future__ import annotations

import warnings
from pathlib import Path
from typing import Any

import msgpack
import numpy as np
import pandas as pd

from hapticore.data_format import snapshot
from hapticore.io.errors import (
    FormatMismatchError,
    TruncatedStreamWarning,
    check_supported_version,
)

_IGNORED_KEYS = frozenset({"__msg_type__"})
_FIELD_STATE_PREFIX = "field_state."
_VECTORS = ("position", "velocity", "force")
_FIXED_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "sequence",
    *(f"{vector}_{axis}" for vector in _VECTORS for axis in "xyz"),
    "active_field",
)


def _flatten(value: Any, prefix: str, out: dict[str, Any]) -> None:
    """Flatten nested maps (dotted keys) and lists (index keys) into ``out``.

    Empty maps and lists contribute nothing.
    """
    if isinstance(value, dict):
        for key, child in value.items():
            _flatten(child, f"{prefix}.{key}" if prefix else str(key), out)
    elif isinstance(value, (list, tuple)):
        for index, child in enumerate(value):
            _flatten(child, f"{prefix}.{index}" if prefix else str(index), out)
    else:
        out[prefix] = value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _build_column(n: int, indices: list[int], values: list[Any]) -> pd.Series:
    """One field-state column of length ``n``; samples not in ``indices`` are missing."""
    position = np.asarray(indices, dtype=np.intp)
    if all(isinstance(v, bool) for v in values):
        data = np.zeros(n, dtype=np.bool_)
        mask = np.ones(n, dtype=np.bool_)
        data[position] = values
        mask[position] = False
        return pd.Series(pd.arrays.BooleanArray(data, mask))
    if all(_is_number(v) for v in values):
        numbers = np.full(n, np.nan, dtype=np.float64)
        numbers[position] = values
        return pd.Series(numbers)
    objects = np.full(n, pd.NA, dtype=object)
    for i, v in zip(indices, values, strict=True):
        objects[i] = v
    return pd.Series(objects, dtype=object)


def read_haptic(path: str | Path, *, data_format_version: int = 1) -> pd.DataFrame:
    """Read ``haptic.msgpack`` into one DataFrame, one row per ``HapticState``.

    Fixed columns, in order: ``timestamp`` (seconds, the host's
    ``time.monotonic()`` clock, as the server stamps it), ``sequence`` (int64),
    ``position_{x,y,z}`` (meters), ``velocity_{x,y,z}`` (m/s), ``force_{x,y,z}``
    (newtons; the force the field commanded, before the device's gravity
    compensation) and ``active_field`` (the field's type name). All vectors are
    in the lab frame: X right, Y up, Z toward the operator.

    Each sample's ``field_state`` is flattened by position into columns with
    the prefix ``field_state.``: nested maps give dotted keys
    (``field_state.phi``), lists a column per index
    (``field_state.children.1.phi``), and physics bodies, keyed by id, the same
    way (``field_state.bodies.ball.position.0``). An empty state adds no
    column. A column holds values only for the samples whose field produced
    that key; the rest are missing. A column of only booleans is the nullable
    ``boolean``, one of only numbers is ``float64``, anything else ``object``.
    Field-state columns come after the fixed ones, sorted by name.

    A truncated final map (a crash) is dropped with a
    ``TruncatedStreamWarning``; every earlier sample is kept. An empty file
    gives an empty frame with the fixed columns.

    Raises:
        FormatMismatchError: the file is missing, or a sample lacks one of the
            snapshot's keys or has another key.
    """
    path = Path(path)
    check_supported_version(data_format_version)
    expected = list(snapshot(data_format_version)["haptic_msgpack_fields"])
    if not path.is_file():
        raise FormatMismatchError(
            f"Missing file {path}: format version {data_format_version} lists "
            f"haptic.msgpack (keys {expected})"
        )

    expected_keys = set(expected)
    timestamps: list[Any] = []
    sequences: list[Any] = []
    vectors: dict[str, list[Any]] = {name: [] for name in _VECTORS}
    active_fields: list[Any] = []
    # column -> (sample indices that have it, their values)
    state_columns: dict[str, tuple[list[int], list[Any]]] = {}
    flat: dict[str, Any] = {}

    size = path.stat().st_size
    complete_end = 0
    n = 0
    with path.open("rb") as f:
        unpacker = msgpack.Unpacker(f, raw=False)
        for index, sample in enumerate(unpacker):
            if not isinstance(sample, dict):
                raise FormatMismatchError(
                    f"{path}: sample {index} is a {type(sample).__name__}, not a map"
                )
            keys = {str(k) for k in sample} - _IGNORED_KEYS
            for key in sorted(expected_keys - keys):
                raise FormatMismatchError(f"{path}: sample {index} is missing key {key!r}")
            for key in sorted(keys - expected_keys):
                raise FormatMismatchError(
                    f"{path}: sample {index} has unexpected key {key!r} "
                    f"(format version {data_format_version} lists {expected})"
                )
            timestamps.append(sample["timestamp"])
            sequences.append(sample["sequence"])
            for name in _VECTORS:
                vectors[name].append(sample[name])
            active_fields.append(sample["active_field"])
            flat.clear()
            _flatten(sample["field_state"], "", flat)
            for name, value in flat.items():
                hits, column_values = state_columns.setdefault(_FIELD_STATE_PREFIX + name, ([], []))
                hits.append(index)
                column_values.append(value)

            n = index + 1
            # tell() after a complete map is its end. Once the iterator stops it
            # also counts the partial map it half-parsed, so don't use it then.
            complete_end = unpacker.tell()
    leftover = size - complete_end
    if leftover > 0:
        warnings.warn(
            f"{path} ends with a truncated map: {leftover} leftover bytes ignored; "
            f"kept {n} complete samples",
            TruncatedStreamWarning,
            stacklevel=2,
        )

    try:
        data: dict[str, Any] = {
            "timestamp": np.asarray(timestamps, dtype=np.float64),
            "sequence": np.asarray(sequences, dtype=np.int64),
        }
        for name in _VECTORS:
            array = np.asarray(vectors[name], dtype=np.float64).reshape(n, 3)
            for axis, values in zip("xyz", array.T, strict=True):
                data[f"{name}_{axis}"] = values
    except (ValueError, TypeError) as exc:
        raise FormatMismatchError(f"{path} has a value that can't be parsed: {exc}") from exc
    data["active_field"] = pd.Series(active_fields, dtype=object)
    frame = pd.DataFrame(data, columns=list(_FIXED_COLUMNS))

    if state_columns:
        extra = pd.concat(
            [_build_column(n, *state_columns[name]).rename(name) for name in sorted(state_columns)],
            axis=1,
        )
        frame = pd.concat([frame, extra], axis=1)
    return frame
