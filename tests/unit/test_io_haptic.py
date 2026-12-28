"""Tests for ``hapticore.io.haptic.read_haptic`` and ``Segment.haptic``."""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Any

import msgpack
import pytest

from hapticore.data_format import DATA_FORMAT_VERSION
from hapticore.io import (
    FormatMismatchError,
    TruncatedStreamWarning,
    load_segment,
    read_haptic,
)

FIXED = [
    "timestamp", "sequence",
    "position_x", "position_y", "position_z",
    "velocity_x", "velocity_y", "velocity_z",
    "force_x", "force_y", "force_z",
    "active_field",
]

CART = {
    "phi": 0.1, "phi_dot": 0.2, "spilled": False, "cup_x": 0.01,
    "ball_x": 0.02, "ball_y": 0.03, "coupling_stretch": 0.0,
}
BODY = {
    "position": [0.1, 0.2], "angle": 0.3, "linear_velocity": [0.0, 0.1],
    "shape": {"type": "circle", "radius": 0.02},
}


def _sample(
    seq: int, field_state: dict[str, Any], active_field: str = "x",
) -> dict[str, Any]:
    """A map as the server packs it: seven keys, no ``__msg_type__``."""
    return {
        "timestamp": 10.0 + 0.001 * seq,
        "sequence": seq,
        "position": [0.01 * seq, 0.0, -0.02],
        "velocity": [0.0, 0.1, 0.0],
        "force": [0.0, 0.5, 1.0],
        "active_field": active_field,
        "field_state": field_state,
    }


def _write(path: Path, samples: list[dict[str, Any]]) -> Path:
    path.write_bytes(b"".join(msgpack.packb(s) for s in samples))
    return path


def test_fixed_columns_and_values(tmp_path: Path) -> None:
    df = read_haptic(_write(tmp_path / "h.msgpack", [_sample(i, {}) for i in range(3)]))
    assert list(df.columns) == FIXED
    assert df["sequence"].dtype == "int64"
    assert df["timestamp"].tolist() == pytest.approx([10.0, 10.001, 10.002])
    assert df["position_x"].tolist() == pytest.approx([0.0, 0.01, 0.02])
    assert df["position_z"].tolist() == pytest.approx([-0.02] * 3)
    assert df["force_y"].tolist() == [0.5] * 3
    assert df["active_field"].tolist() == ["x"] * 3


def test_empty_field_state_adds_no_column(tmp_path: Path) -> None:
    df = read_haptic(_write(tmp_path / "h.msgpack", [_sample(0, {}), _sample(1, {})]))
    assert list(df.columns) == FIXED


def test_cart_pendulum_state_types(tmp_path: Path) -> None:
    df = read_haptic(_write(tmp_path / "h.msgpack", [
        _sample(0, CART), _sample(1, {**CART, "spilled": True}),
    ]))
    assert df["field_state.spilled"].dtype == "boolean"
    assert df["field_state.spilled"].tolist() == [False, True]
    assert df["field_state.phi"].dtype == "float64"


def test_workspace_limit_in_bounds_is_boolean(tmp_path: Path) -> None:
    df = read_haptic(_write(tmp_path / "h.msgpack", [
        _sample(0, {"in_bounds": True}), _sample(1, {"in_bounds": False}),
    ]))
    assert df["field_state.in_bounds"].dtype == "boolean"
    assert df["field_state.in_bounds"].tolist() == [True, False]


def test_composite_children_flatten_by_index(tmp_path: Path) -> None:
    state = {"children": [{"in_bounds": True}, CART]}
    df = read_haptic(_write(tmp_path / "h.msgpack", [_sample(0, state)]))
    assert list(df.columns[len(FIXED):]) == sorted(
        ["field_state.children.0.in_bounds"]
        + [f"field_state.children.1.{k}" for k in CART]
    )
    assert df["field_state.children.0.in_bounds"].dtype == "boolean"
    assert df["field_state.children.1.phi"].dtype == "float64"
    assert df["field_state.children.1.spilled"].dtype == "boolean"


def test_physics_bodies_flatten_by_id(tmp_path: Path) -> None:
    state = {"bodies": {"ball": BODY, "box": {**BODY, "shape": {"type": "box", "width": 1.0}}}}
    df = read_haptic(_write(tmp_path / "h.msgpack", [_sample(0, state)]))
    assert df["field_state.bodies.ball.position.0"].tolist() == [0.1]
    assert df["field_state.bodies.ball.position.1"].tolist() == [0.2]
    assert df["field_state.bodies.ball.shape.type"].dtype == object
    assert df["field_state.bodies.ball.shape.type"].tolist() == ["circle"]
    assert df["field_state.bodies.box.shape.width"].tolist() == [1.0]
    assert "field_state.bodies.box.shape.radius" not in df.columns


def test_switching_fields_gives_union_with_missing(tmp_path: Path) -> None:
    samples = [
        _sample(0, {"in_bounds": True}, "workspace_limit"),
        _sample(1, {"in_bounds": False}, "workspace_limit"),
        _sample(2, CART, "cart_pendulum"),
        _sample(3, {}, "null"),
    ]
    df = read_haptic(_write(tmp_path / "h.msgpack", samples))
    assert list(df.columns[len(FIXED):]) == sorted(
        ["field_state.in_bounds"] + [f"field_state.{k}" for k in CART]
    )
    assert df["field_state.in_bounds"].tolist()[:2] == [True, False]
    assert df["field_state.in_bounds"].isna().tolist() == [False, False, True, True]
    assert df["field_state.phi"].isna().tolist() == [True, True, False, True]
    assert df["field_state.spilled"].dtype == "boolean"
    assert df["field_state.spilled"].isna().tolist() == [True, True, False, True]


def test_mixed_types_give_object_column(tmp_path: Path) -> None:
    df = read_haptic(_write(tmp_path / "h.msgpack", [
        _sample(0, {"v": 1.0}), _sample(1, {"v": True}), _sample(2, {"v": "a"}),
    ]))
    assert df["field_state.v"].dtype == object
    assert df["field_state.v"].tolist()[:1] == [1.0]
    assert df["field_state.v"].isna().tolist() == [False, False, False]


def test_integers_become_float(tmp_path: Path) -> None:
    df = read_haptic(_write(tmp_path / "h.msgpack", [_sample(0, {"n": 3}), _sample(1, {"n": 4.5})]))
    assert df["field_state.n"].dtype == "float64"


def test_msg_type_key_is_ignored(tmp_path: Path) -> None:
    sample = {**_sample(0, {}), "__msg_type__": "HapticState"}
    df = read_haptic(_write(tmp_path / "h.msgpack", [sample]))
    assert list(df.columns) == FIXED
    assert len(df) == 1


def test_truncated_final_map_warns_and_keeps_earlier_samples(tmp_path: Path) -> None:
    samples = [_sample(i, CART) for i in range(4)]
    complete = b"".join(msgpack.packb(s) for s in samples[:3])
    tail = msgpack.packb(samples[3])
    path = tmp_path / "h.msgpack"
    path.write_bytes(complete + tail[:-5])
    with pytest.warns(TruncatedStreamWarning) as record:
        df = read_haptic(path)
    assert df["sequence"].tolist() == [0, 1, 2]
    assert str(len(tail) - 5) in str(record[0].message)


def test_complete_file_does_not_warn(tmp_path: Path) -> None:
    path = _write(tmp_path / "h.msgpack", [_sample(i, CART) for i in range(3)])
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        read_haptic(path)


def test_unknown_key_raises_naming_sample_and_key(tmp_path: Path) -> None:
    path = _write(tmp_path / "h.msgpack", [_sample(0, {}), {**_sample(1, {}), "extra": 1}])
    with pytest.raises(FormatMismatchError, match=r"sample 1.*'extra'"):
        read_haptic(path)


def test_missing_key_raises_naming_sample_and_key(tmp_path: Path) -> None:
    broken = _sample(1, {})
    del broken["force"]
    path = _write(tmp_path / "h.msgpack", [_sample(0, {}), broken])
    with pytest.raises(FormatMismatchError, match=r"sample 1.*'force'"):
        read_haptic(path)


def test_empty_file_gives_empty_frame_with_fixed_columns(tmp_path: Path) -> None:
    path = tmp_path / "h.msgpack"
    path.write_bytes(b"")
    df = read_haptic(path)
    assert len(df) == 0
    assert list(df.columns) == FIXED
    assert df["sequence"].dtype == "int64"


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FormatMismatchError, match="Missing file"):
        read_haptic(tmp_path / "nope.msgpack")


def _segment_dir(tmp_path: Path, files: list[str]) -> Path:
    seg = tmp_path / "seg-001"
    (seg / "behavior").mkdir(parents=True)
    (seg / "segment_receipt.json").write_text(json.dumps({
        "data_format_version": DATA_FORMAT_VERSION, "label": "seg-001", "complete": True,
    }))
    for name in files:
        _write(seg / "behavior" / name, [_sample(0, CART)])
    return seg


def test_segment_haptic_reads_once_and_caches(tmp_path: Path) -> None:
    segment = load_segment(_segment_dir(tmp_path, ["ses_seg-001_haptic.msgpack"]))
    df = segment.haptic
    assert df["field_state.phi"].tolist() == [0.1]
    assert segment.haptic is df


def test_segment_haptic_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FormatMismatchError, match="haptic.msgpack"):
        _ = load_segment(_segment_dir(tmp_path, [])).haptic


def test_segment_haptic_several_files(tmp_path: Path) -> None:
    seg = _segment_dir(tmp_path, ["a_haptic.msgpack", "b_haptic.msgpack"])
    with pytest.raises(FormatMismatchError, match="Several"):
        _ = load_segment(seg).haptic
