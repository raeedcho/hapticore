"""Unit tests for the NWB exporter, on a synthetic session that exercises every table."""

from __future__ import annotations

import json
import subprocess
import sys
import warnings
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pytest
from pynwb import NWBHDF5IO, NWBFile

from hapticore.data_format import DATA_FORMAT_VERSION, snapshot
from hapticore.io import IncompleteSegmentWarning, export_nwb
from hapticore.io.nwb import MissingMetadataWarning, descriptions, spec_builder

SESSION_ID = "ses-20260101_001"
T0 = 100.0
EVENT_CODES = [
    {"code": 1, "kind": "state", "name": "iti"},
    {"code": 10, "kind": "state", "name": "reach"},
]
PARAM_SPECS = [
    {"name": "hold", "type": "float", "unit": "s", "description": "Hold time",
     "min": 0.0, "max": 1.0, "randomizable": True, "editable": True},
]
CONFIG = {
    "experiment_name": "exp", "experimenter": ["Doe, Jane"], "description": "A test",
    "lab": {"institution": "Uni", "lab": "Lab"},
    "subject": {
        "subject_id": "m1", "species": "Macaca mulatta", "sex": "F",
        "date_of_birth": "2014-01-02",
    },
}


def _tsv(path: Path, name: str, rows: list[list[str]]) -> None:
    header = snapshot(DATA_FORMAT_VERSION)["tsv_headers"][f"{name}.tsv"]
    path.write_text("\n".join(["\t".join(header)] + ["\t".join(r) for r in rows]) + "\n")


def _clocks(start: float, stop: float | None) -> dict[str, object]:
    def pair(t: float) -> dict[str, object]:
        return {"monotonic_s": t, "utc": f"2026-01-01T00:00:{t - T0:09.6f}+00:00"}
    return {"start": pair(start), "stop": None if stop is None else pair(stop)}


def _segment(session: Path, label: str, start: float, stop: float | None,
             tables: dict[str, list[list[str]]]) -> None:
    behavior = session / label / "behavior"
    behavior.mkdir(parents=True)
    for name in ("events", "trials", "params", "display", "fields", "audio", "teensy_commands"):
        _tsv(behavior / f"{SESSION_ID}_{label}_{name}.tsv", name, tables.get(name, []))
    (behavior / f"{SESSION_ID}_{label}_haptic.msgpack").write_bytes(b"")
    (session / label / "segment_receipt.json").write_text(json.dumps({
        "data_format_version": DATA_FORMAT_VERSION, "label": label,
        "complete": stop is not None, "clocks": _clocks(start, stop),
        "recording": {
            "trellis_file_name_base": None,
            "data_logger_complete": True if stop is not None else None,
        },
        "event_codes": EVENT_CODES, "param_specs": PARAM_SPECS, "config_snapshot": CONFIG,
    }))


@pytest.fixture
def session_dir(tmp_path: Path) -> Path:
    d = tmp_path / SESSION_ID
    d.mkdir()
    _tsv(d / "notes.tsv", "notes", [["104.0", "2026-01-01T00:00:04+00:00", "0", "seg-001", "hi"]])
    (d / "session_receipt.json").write_text(json.dumps({
        "data_format_version": DATA_FORMAT_VERSION, "complete": True, "session_id": SESSION_ID,
        "experiment_name": "exp", "clocks": _clocks(T0, 130.0), "event_codes": EVENT_CODES,
        "param_specs": PARAM_SPECS, "config_snapshot": CONFIG,
    }))
    _segment(d, "seg-001", 100.5, 110.0, {
        "events": [
            ["101.0", "0", "state", "reach", "10", "trial_begin", ""],
            ["102.0", "0", "event", "trial_complete", "", "", '{"outcome":"success"}'],
            ["103.0", "0", "state", "iti", "1", "trial_end", ""],
            ["107.0", "1", "state", "reach", "10", "trial_begin", ""],
        ],
        "trials": [
            ["102.0", "0", "0", "success", '{"target":3}', '{"hold":0.5}', '{"x":[1,2]}'],
            ["108.0", "1", "0", "timeout", '{"target":4}', '{"hold":0.6}', "{}"],
        ],
        "teensy_commands": [["101.5", "0", "E10"], ["102.5", "1", "R150"]],
        "display": [
            ["101.1", "0", "101.0", "1",
             '[{"action":"show","stim_id":"a"},{"action":"update","stim_id":"b"}]'],
            ["101.2", "1", "101.15", "", "[]"],
        ],
        "audio": [["102.2", "go_cue"]],
        "fields": [["100.9", "0", "1", "0", "", '{"type":"composite","params":{}}']],
    })
    _segment(d, "seg-002", 111.0, 120.0, {
        "events": [["112.0", "2", "state", "iti", "1", "_force_abort", ""]],
        "trials": [["111.5", "2", "1", "error", '{"target":5}', '{"hold":0.7}', "{}"]],
        "params": [["111.2", "2", "hold", "0.5", "0.7"]],
    })
    # Never stopped, so it has no stop clock: its stop is its latest row.
    _segment(d, "seg-003", 121.0, None, {
        "events": [["125.0", "", "event", "idle", "", "", ""]],
    })
    return d


@pytest.fixture
def nwb(session_dir: Path, tmp_path: Path) -> Iterator[NWBFile]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        out = export_nwb(session_dir, tmp_path / "out.nwb")
    with NWBHDF5IO(str(out), "r") as io:
        yield io.read()


def test_trial_spans_and_truncation(nwb: NWBFile) -> None:
    trials = nwb.trials.to_dataframe()
    assert trials["trial_number"].tolist() == [0, 1, 2]
    assert trials["truncated"].tolist() == [False, True, True]
    # Trial 0 runs from its trial_begin to its trial_end.
    assert (trials["start_time"][0], trials["stop_time"][0]) == (1.0, 3.0)
    # Trial 1 never ended in seg-001: it stops where the segment does.
    assert (trials["start_time"][1], trials["stop_time"][1]) == (7.0, 10.0)
    # Trial 2 began in an earlier segment; it stops at its own _force_abort row (12.0),
    # not at seg-002's stop clock (20.0).
    assert (trials["start_time"][2], trials["stop_time"][2]) == (11.0, 12.0)
    assert trials["param_hold"].tolist() == [0.5, 0.6, 0.7]
    assert trials["condition_target"].tolist() == [3, 4, 5]
    assert trials["extra_x"].tolist() == ["[1,2]", "", ""]
    assert "Hold time" in nwb.trials["param_hold"].description


def test_incomplete_segment_epoch(nwb: NWBFile) -> None:
    epochs = nwb.epochs.to_dataframe()
    assert epochs["complete"].tolist() == [True, True, False]
    assert epochs["data_logger_complete"].tolist() == [True, True, False]
    assert (epochs["start_time"][1], epochs["stop_time"][1]) == (11.0, 20.0)
    # The incomplete segment's stop is its latest recorded row.
    assert (epochs["start_time"][2], epochs["stop_time"][2]) == (21.0, 25.0)
    assert epochs["trellis_file_name_base"].tolist() == ["", "", ""]


def test_incomplete_segment_warns(session_dir: Path, tmp_path: Path) -> None:
    with pytest.warns(IncompleteSegmentWarning):
        export_nwb(session_dir, tmp_path / "w.nwb")


def test_each_events_table(nwb: NWBFile) -> None:
    events = nwb.events
    assert set(events) == {
        "task_states", "trial_events", "teensy_commands", "rewards", "display_flips",
        "audio_cues", "parameter_changes", "notes", "force_field_commands",
    }
    rewards = events["rewards"]
    assert rewards["duration"][:].tolist() == [0.15]
    assert rewards["sequence"][:].tolist() == [1]
    assert rewards["timestamp"][:].tolist() == [2.5]
    assert events["teensy_commands"]["command"][:].tolist() == ["E10", "R150"]
    flips = events["display_flips"]
    # Two changes make two rows; a flip with none makes one row with empty fields.
    assert flips["action"][:].tolist() == ["show", "update", ""]
    assert flips["stim_id"][:].tolist() == ["a", "b", ""]
    assert np.isnan(flips["photodiode"][2])
    assert flips["command_time"][:].tolist() == pytest.approx([1.0, 1.0, 1.15])
    assert events["audio_cues"]["cue"][:].tolist() == ["go_cue"]
    changes = events["parameter_changes"]
    assert (changes["old_value"][0], changes["new_value"][0]) == ("0.5", "0.7")
    assert events["notes"]["annotation"][:].tolist() == ["hi"]
    assert events["notes"]["segment"][:].tolist() == ["seg-001"]
    field = events["force_field_commands"]
    assert field["field_type"][:].tolist() == ["composite"]
    assert bool(field["success"][0]) is True
    states = events["task_states"]
    assert states["trigger"][:].tolist() == [
        "trial_begin", "trial_end", "trial_begin", "_force_abort",
    ]
    assert json.loads(events["trial_events"]["data"][0]) == {"outcome": "success"}


def test_every_column_has_a_description(nwb: NWBFile) -> None:
    for name, table in nwb.events.items():
        assert table.description and table.source_description
        assert table["timestamp"].description == descriptions.TIMESTAMP
        for key, text in descriptions.COLUMNS[name].items():
            assert table[key].description == text
        assert {c.name for c in table.columns} == {"timestamp", *descriptions.COLUMNS[name]}
    for column, text in (
        ("start_time", descriptions.TRIAL_START_TIME), ("stop_time", descriptions.TRIAL_STOP_TIME),
    ):
        assert nwb.trials[column].description == text
    for column, text in (
        ("start_time", descriptions.EPOCH_START_TIME), ("stop_time", descriptions.EPOCH_STOP_TIME),
    ):
        assert nwb.epochs[column].description == text
    for key, text in descriptions.TRIALS_COLUMNS.items():
        assert nwb.trials[key].description == text
    for key, text in descriptions.EPOCHS_COLUMNS.items():
        assert nwb.epochs[key].description == text
    for table in (nwb.trials, nwb.epochs):
        assert table.description
        for column in table.columns:
            assert column.description and column.description != "no description"


def test_metadata_has_receipts(nwb: NWBFile, session_dir: Path) -> None:
    meta = nwb.lab_meta_data["hapticore"]
    assert json.loads(meta.segment_receipts[1])["label"] == "seg-002"
    assert nwb.session_description == "A test"
    assert nwb.subject.sex == "F"


def test_empty_description_falls_back_with_a_warning(
    session_dir: Path, tmp_path: Path,
) -> None:
    receipt_path = session_dir / "session_receipt.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["config_snapshot"] = {**CONFIG, "description": ""}
    receipt_path.write_text(json.dumps(receipt))
    with pytest.warns(MissingMetadataWarning, match="description"):
        out = export_nwb(session_dir, tmp_path / "d.nwb")
    with NWBHDF5IO(str(out), "r") as io:
        assert io.read().session_description == "exp"


def test_version_1_recording_exports(session_dir: Path, tmp_path: Path) -> None:
    # A version-1 recording has no param_specs; its param columns get a generic description.
    for path in session_dir.rglob("*_receipt.json"):
        receipt = json.loads(path.read_text())
        receipt.pop("param_specs", None)
        receipt["data_format_version"] = 1
        path.write_text(json.dumps(receipt))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        out = export_nwb(session_dir, tmp_path / "v1.nwb")
    with NWBHDF5IO(str(out), "r") as io:
        assert "Task parameter" not in io.read().trials["param_hold"].description


def test_committed_spec_matches_the_builder(tmp_path: Path) -> None:
    spec_builder.build(tmp_path)
    for name in (spec_builder.NAMESPACE_FILE, spec_builder.EXTENSIONS_FILE):
        assert (tmp_path / name).read_text() == (spec_builder.SPEC_DIR / name).read_text()


def test_cli_refuses_existing_output(session_dir: Path, tmp_path: Path) -> None:
    out = tmp_path / "x.nwb"
    out.write_bytes(b"keep")
    result = subprocess.run(
        [sys.executable, "-c", "from hapticore.cli import main; main()",
         "export-nwb", str(session_dir), str(out)],
        capture_output=True, text=True, timeout=300,
    )
    assert result.returncode == 1
    assert out.read_bytes() == b"keep"
