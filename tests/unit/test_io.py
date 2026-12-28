"""Tests for hapticore.io: table readers, receipts, Segment and Session."""

from __future__ import annotations

import json
import os
import pkgutil
import subprocess
import sys
import textwrap
import warnings
from pathlib import Path

import pandas as pd
import pytest

import hapticore.io
from hapticore.data_format import DATA_FORMAT_VERSION, snapshot
from hapticore.io import (
    FormatMismatchError,
    IncompleteSegmentWarning,
    UnsupportedFormatError,
    load_segment,
    load_session,
    read_receipt,
)
from hapticore.io.errors import check_supported_version

SESSION_ID = "ses-20260101_001"
# The synthetic fixtures are version-1 recordings (no param_specs).
FIXTURE_VERSION = 1


def _write_tsv(path: Path, name: str, rows: list[list[str]]) -> None:
    header = snapshot(FIXTURE_VERSION)["tsv_headers"][name]
    lines = ["\t".join(header)] + ["\t".join(r) for r in rows]
    path.write_text("\n".join(lines) + "\n")


def _make_segment(session_dir: Path, label: str, *, complete: bool = True) -> Path:
    seg = session_dir / label
    behavior = seg / "behavior"
    behavior.mkdir(parents=True)
    prefix = f"{SESSION_ID}_{label}_"
    _write_tsv(behavior / f"{prefix}events.tsv", "events.tsv", [
        ["1.5", "0", "state", "FIXATE", "12", "go", ""],
        ["1.6", "0", "event", "reward", "40", "", '{"duration_s":0.1}'],
    ])
    _write_tsv(behavior / f"{prefix}trials.tsv", "trials.tsv", [
        ["2.0", "0", "1", "success", '{"target":3}', '{"hold":0.5}', "{}"],
    ])
    _write_tsv(behavior / f"{prefix}params.tsv", "params.tsv", [
        ["1.0", "1", "hold", "0.5", "0.7"],
    ])
    _write_tsv(behavior / f"{prefix}display.tsv", "display.tsv", [
        ["1.51", "1", "1.50", "1", '{"cursor":{"visible":true}}'],
        ["1.61", "2", "1.60", "", "{}"],
    ])
    _write_tsv(behavior / f"{prefix}fields.tsv", "fields.tsv", [
        ["1.4", "0", "1", "0", "", '{"type":"null"}'],
        ["1.7", "0", "0", "1", "no reply", '{"type":"spring"}'],
    ])
    _write_tsv(behavior / f"{prefix}audio.tsv", "audio.tsv", [["1.8", "reward"]])
    _write_tsv(behavior / f"{prefix}teensy_commands.tsv", "teensy_commands.tsv", [
        ["1.5", "0", "E12"],
    ])
    (behavior / f"{prefix}haptic.msgpack").write_bytes(b"")
    (seg / "segment_receipt.json").write_text(json.dumps({
        "data_format_version": FIXTURE_VERSION,
        "label": label,
        "complete": complete,
        "event_codes": [
            {"code": 12, "kind": "state", "name": "FIXATE"},
            {"code": 13, "kind": "state", "name": "REACH"},
        ],
        "config_snapshot": {"task": {"seed": 7}},
    }))
    return seg


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    d = tmp_path / "sub-x" / SESSION_ID
    d.mkdir(parents=True)
    _write_tsv(d / "notes.tsv", "notes.tsv", [
        ["3.0", "2026-01-01T00:00:03+00:00", "0", "seg-001", "hello"],
    ])
    (d / "session_receipt.json").write_text(json.dumps({
        "data_format_version": FIXTURE_VERSION, "complete": True,
    }))
    _make_segment(d, "seg-001")
    return d


def test_tables_have_expected_columns_and_types(session_dir: Path) -> None:
    seg = load_segment(session_dir / "seg-001")
    headers = snapshot(FIXTURE_VERSION)["tsv_headers"]
    for name in ("events", "trials", "params", "display", "fields", "audio", "teensy_commands"):
        assert list(getattr(seg, name).columns) == headers[f"{name}.tsv"]

    events = seg.events
    assert events["timestamp_s"].dtype == "float64"
    assert events["event_code"].tolist() == [12, 40]
    assert pd.isna(events["trigger"].iloc[1])  # empty cell -> missing
    assert events["data"].iloc[0] is None
    assert events["data"].iloc[1] == {"duration_s": 0.1}

    trial = seg.trials.iloc[0]
    assert trial["condition"] == {"target": 3}
    assert trial["params"] == {"hold": 0.5}
    assert trial["extra_data"] == {}
    assert seg.params["new_value"].iloc[0] == 0.7
    assert seg.display["changes"].iloc[0] == {"cursor": {"visible": True}}
    assert pd.isna(seg.display["photodiode"].iloc[1])

    fields = seg.fields
    assert pd.api.types.is_bool_dtype(fields["success"])
    assert pd.api.types.is_bool_dtype(fields["no_reply"])
    assert fields["success"].tolist() == [True, False]
    assert fields["no_reply"].tolist() == [False, True]
    assert pd.isna(fields["error"].iloc[0])
    assert fields["field"].iloc[1] == {"type": "spring"}


def test_tables_are_cached_and_lazy(session_dir: Path) -> None:
    seg = load_segment(session_dir / "seg-001")
    # A missing table doesn't break loading; only reading it does.
    for p in (session_dir / "seg-001" / "behavior").glob("*_audio.tsv"):
        p.unlink()
    assert seg.events is seg.events
    with pytest.raises(FormatMismatchError, match="audio"):
        _ = seg.audio


def test_segment_properties(session_dir: Path) -> None:
    seg = load_segment(session_dir / "seg-001")
    assert seg.label == "seg-001"
    assert seg.complete is True
    assert seg.data_format_version == FIXTURE_VERSION
    assert seg.event_codes == {12: "FIXATE", 13: "REACH"}
    assert seg.config == {"task": {"seed": 7}}
    assert seg.receipt["label"] == "seg-001"


def test_session_lists_segments_in_label_order(session_dir: Path) -> None:
    _make_segment(session_dir, "seg-010")
    _make_segment(session_dir, "seg-002")
    (session_dir / "logs").mkdir()  # not a segment
    session = load_session(session_dir)
    assert [s.label for s in session.segments] == ["seg-001", "seg-002", "seg-010"]
    assert session.receipt["complete"] is True
    assert session.notes["text"].tolist() == ["hello"]
    assert session.notes["trial_number"].tolist() == [0]


def test_read_receipt(session_dir: Path) -> None:
    receipt = read_receipt(session_dir / "seg-001" / "segment_receipt.json")
    assert receipt["label"] == "seg-001"


def test_unknown_version_is_refused(session_dir: Path) -> None:
    receipt_path = session_dir / "seg-001" / "segment_receipt.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["data_format_version"] = 99
    receipt_path.write_text(json.dumps(receipt))
    with pytest.raises(UnsupportedFormatError, match=r"99.*\[1, 2\]"):
        load_segment(session_dir / "seg-001")

    session_receipt = session_dir / "session_receipt.json"
    session_receipt.write_text(json.dumps({"data_format_version": 99, "complete": True}))
    with pytest.raises(UnsupportedFormatError, match="99"):
        load_session(session_dir)


def test_doctored_header_is_refused(session_dir: Path) -> None:
    seg_dir = session_dir / "seg-001"
    path = next((seg_dir / "behavior").glob("*_trials.tsv"))
    path.write_text(path.read_text().replace("block_number", "block"))
    seg = load_segment(seg_dir)
    with pytest.raises(FormatMismatchError) as info:
        _ = seg.trials
    message = str(info.value)
    assert path.name in message
    assert "block_number" in message  # expected header
    assert "'block'" in message  # actual header


def test_missing_file_is_refused(session_dir: Path) -> None:
    seg_dir = session_dir / "seg-001"
    next((seg_dir / "behavior").glob("*_events.tsv")).unlink()
    seg = load_segment(seg_dir)
    with pytest.raises(FormatMismatchError, match="events"):
        _ = seg.events
    (session_dir / "notes.tsv").unlink()
    with pytest.raises(FormatMismatchError, match="notes.tsv"):
        _ = load_session(session_dir).notes


def test_incomplete_segment_warns(session_dir: Path) -> None:
    seg_dir = _make_segment(session_dir, "seg-002", complete=False)
    with pytest.warns(IncompleteSegmentWarning, match="seg-002"):
        seg = load_segment(seg_dir)
    assert seg.complete is False
    assert len(seg.events) == 2  # still readable

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert load_segment(session_dir / "seg-001").complete is True


def test_io_imports_no_rig_modules(tmp_path: Path) -> None:
    banned = ("PyQt6", "sounddevice", "psychopy", "zmq")
    modules = ["hapticore.io"] + sorted(
        info.name
        for info in pkgutil.walk_packages(hapticore.io.__path__, prefix="hapticore.io.")
    )
    script = textwrap.dedent(f"""
        import importlib, sys
        from importlib.abc import MetaPathFinder

        BANNED = {banned!r}

        class Block(MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split(".")[0] in BANNED:
                    raise ImportError(f"rig-only module imported: {{name}}")
                return None

        sys.meta_path.insert(0, Block())
        for module in {modules!r}:
            importlib.import_module(module)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=120,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(hapticore.io.__file__).parents[2])},
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("version", [1.0, "1", True, None])
def test_non_integer_version_is_unsupported(version: object) -> None:
    with pytest.raises(UnsupportedFormatError):
        check_supported_version(version)


def test_fractional_integer_cell_is_a_format_mismatch(session_dir: Path) -> None:
    seg_dir = session_dir / "seg-001"
    path = next((seg_dir / "behavior").glob("*_events.tsv"))
    path.write_text(path.read_text().replace("\t12\t", "\t1.5\t", 1))
    with pytest.raises(FormatMismatchError, match="can't be parsed"):
        _ = load_segment(seg_dir).events


def test_snapshot_loads_from_package() -> None:
    assert snapshot(DATA_FORMAT_VERSION)["data_format_version"] == DATA_FORMAT_VERSION


def test_version_1_recording_has_no_param_specs(session_dir: Path) -> None:
    assert load_segment(session_dir / "seg-001").param_specs is None
    assert load_session(session_dir).param_specs is None


def test_version_2_param_specs_are_keyed_by_name(session_dir: Path) -> None:
    entries: list[dict[str, object]] = [
        {"name": "a_param", "type": "float", "unit": "s", "description": "A",
         "min": 0.0, "max": 1.0, "randomizable": True, "editable": True},
        {"name": "b_param", "type": "int", "unit": "", "description": "",
         "min": None, "max": None, "randomizable": False, "editable": False},
    ]
    for path in (
        session_dir / "session_receipt.json",
        session_dir / "seg-001" / "segment_receipt.json",
    ):
        receipt = json.loads(path.read_text())
        receipt["data_format_version"] = 2
        receipt["param_specs"] = entries
        path.write_text(json.dumps(receipt))
    expected = {e["name"]: e for e in entries}
    assert load_segment(session_dir / "seg-001").param_specs == expected
    assert load_session(session_dir).param_specs == expected


def test_version_3_is_refused(session_dir: Path) -> None:
    path = session_dir / "seg-001" / "segment_receipt.json"
    receipt = json.loads(path.read_text())
    receipt["data_format_version"] = 3
    path.write_text(json.dumps(receipt))
    with pytest.raises(UnsupportedFormatError, match="3"):
        load_segment(session_dir / "seg-001")
