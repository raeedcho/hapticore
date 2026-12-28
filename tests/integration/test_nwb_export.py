"""Export IO.2's real two-segment session to NWB and read it back with pynwb."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from nwbinspector import Importance, inspect_nwbfile
from pynwb import NWBHDF5IO, NWBFile

from hapticore.core.config import load_session_config
from hapticore.io import export_nwb, load_session
from hapticore.io.nwb import MissingMetadataWarning
from hapticore.session import SessionManager
from hapticore.tasks.controller import TaskController

CONFIGS = Path(__file__).parents[2] / "configs"
FIXTURES = Path(__file__).parents[1] / "fixtures" / "nwb"
# NWB Inspector's dict check flags every JSON-text column (trial_events.data,
# force_field_commands.spec), but ADR-025 §17 keeps force-field specs as JSON text.
EXCLUDED_CHECKS = ("check_table_values_for_dict",)

EVENT_TABLES = {
    "task_states", "trial_events", "teensy_commands", "rewards", "display_flips",
    "audio_cues", "parameter_changes", "notes", "force_field_commands",
}


def _run_session(save_dir: Path, *, complete_metadata: bool) -> Path:
    if complete_metadata:
        layers: dict[str, object] = {
            "lab": FIXTURES / "lab.yaml",
            "subject": FIXTURES / "subject.yaml",
            "extra": [FIXTURES / "experiment_metadata.yaml"],
        }
    else:
        layers = {"subject": CONFIGS / "subject" / "example_subject.yaml"}
    config = load_session_config(
        rig=CONFIGS / "rig" / "ci.yaml",
        experiment=CONFIGS / "experiments" / "center_out.yaml",
        overrides={"task": {"num_blocks": 2}, "recording": {"save_dir": str(save_dir)}},
        **{"subject": layers["subject"], **{k: v for k, v in layers.items() if k != "subject"}},  # type: ignore[arg-type]
    )
    module_path, class_name = config.task.task_class.rsplit(".", 1)
    task = getattr(__import__(module_path, fromlist=[class_name]), class_name)()
    with SessionManager(config) as session:
        params = dict(config.task.params) if config.task.params else {}
        for name, spec in task.PARAMS.items():
            if spec.unit == "s" and spec.type is float:
                params[name] = 0.001
        controller = TaskController(
            task=task, haptic=session.haptic, display=session.display, sync=session.sync,
            audio=session.audio, event_publisher=session.publisher,
            trial_manager=session.trial_manager, params=params or None,
            poll_rate_hz=1000.0, param_rng=session.param_rng,
        )
        try:
            controller.setup()
            session.trial_manager.request_stop(after="block")
            session.start_recording(active_params=controller.configured_params)
            controller.run()
            session.stop_recording()
            controller.request_param_updates({"reward_ms": 150})
            session.add_note("a note", trial_number=3)
            session.trial_manager.clear_stop_request()
            session.start_recording(active_params=controller.configured_params)
            controller.run()
            session.stop_recording()
        finally:
            if session.current_segment_dir is not None:
                session.stop_recording()
            controller.teardown()
        assert session.session_dir is not None
        return session.session_dir


@pytest.fixture(scope="module")
def session_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return _run_session(tmp_path_factory.mktemp("nwb_full"), complete_metadata=True)


@pytest.fixture(scope="module")
def nwb_path(session_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    return export_nwb(session_dir, tmp_path_factory.mktemp("nwb_out") / "full.nwb")


@pytest.fixture(scope="module")
def nwbfile(nwb_path: Path) -> Iterator[NWBFile]:
    with NWBHDF5IO(str(nwb_path), "r") as io:
        yield io.read()


def test_session_dir_is_untouched(session_dir: Path, tmp_path: Path) -> None:
    before = sorted(p.relative_to(session_dir) for p in session_dir.rglob("*"))
    export_nwb(session_dir, tmp_path / "x.nwb")
    assert sorted(p.relative_to(session_dir) for p in session_dir.rglob("*")) == before


def test_trials_equal_ios_table(session_dir: Path, nwbfile: NWBFile) -> None:
    session = load_session(session_dir)
    expected = pd.concat([s.trials for s in session.segments], ignore_index=True)
    trials = nwbfile.trials.to_dataframe()
    assert len(trials) == len(expected) > 0
    assert trials["trial_number"].tolist() == expected["trial_number"].tolist()
    assert trials["outcome"].tolist() == expected["outcome"].tolist()
    assert trials["block_number"].tolist() == expected["block_number"].tolist()
    t0 = session.receipt["clocks"]["start"]["monotonic_s"]
    duration = session.receipt["clocks"]["stop"]["monotonic_s"] - t0
    assert (trials["start_time"] < trials["stop_time"]).all()
    assert trials["start_time"].min() >= 0
    assert trials["stop_time"].max() <= duration
    # A trial is cut off exactly when its events.tsv rows don't hold both a trial_begin
    # and a later trial_end (or _force_abort) state inside its segment.
    expected_truncated = []
    for segment in session.segments:
        states = segment.events[segment.events["msg_type"] == "state"]
        for number in segment.trials["trial_number"]:
            rows = states[states["trial_number"] == number]
            begins = rows[rows["trigger"] == "trial_begin"]["timestamp_s"]
            ends = rows[rows["trigger"].isin(["trial_end", "_force_abort"])]["timestamp_s"]
            expected_truncated.append(
                not (len(begins) and len(ends) and ends.max() > begins.min())
            )
    assert trials["truncated"].tolist() == expected_truncated
    assert "param_center_hold_duration" in trials.columns
    column = nwbfile.trials["param_center_hold_duration"]
    assert "Required hold at the center" in column.description
    assert "Unit: s" in column.description


def test_epochs(session_dir: Path, nwbfile: NWBFile) -> None:
    epochs = nwbfile.epochs.to_dataframe()
    assert epochs["label"].tolist() == ["seg-001", "seg-002"]
    assert epochs["complete"].tolist() == [True, True]
    assert epochs["data_logger_complete"].tolist() == [True, True]
    assert [list(t) for t in epochs["tags"]] == [["seg-001"], ["seg-002"]]
    assert (epochs["start_time"] < epochs["stop_time"]).all()
    assert epochs["trellis_file_name_base"].map(lambda v: isinstance(v, str)).all()


def test_events_tables_match_ios_tables(session_dir: Path, nwbfile: NWBFile) -> None:
    session = load_session(session_dir)
    segments = session.segments
    events = pd.concat([s.events for s in segments])
    expected = {
        "task_states": int((events["msg_type"] == "state").sum()),
        "trial_events": int((events["msg_type"] == "event").sum()),
        "force_field_commands": sum(len(s.fields) for s in segments),
        "parameter_changes": sum(len(s.params) for s in segments),
        "notes": len(session.notes),
    }
    # The mock rig writes no display flips, audio cues, or Teensy lines.
    for name in ("display", "audio", "teensy_commands"):
        assert sum(len(getattr(s, name)) for s in segments) == 0
    assert set(nwbfile.events) == set(expected)
    for name, count in expected.items():
        assert len(nwbfile.events[name]) == count > 0
    states = nwbfile.events["task_states"]
    meanings = states.get_meanings_table("event_code_meanings")
    pairs = zip(meanings["value"][:], meanings["meaning"][:], strict=True)
    codes = {int(c): str(m) for c, m in pairs}
    assert codes == {int(e["code"]): e["name"] for e in session.receipt["event_codes"]}
    for table in nwbfile.events.values():
        timestamps = np.asarray(table["timestamp"][:])
        assert (np.diff(timestamps) >= 0).all()


def test_metadata_and_timestamps(session_dir: Path, nwbfile: NWBFile) -> None:
    session = load_session(session_dir)
    meta = nwbfile.lab_meta_data["hapticore"]
    assert json.loads(meta.session_receipt) == session.receipt
    assert [json.loads(r) for r in meta.segment_receipts] == [s.receipt for s in session.segments]
    assert meta.data_format_version == session.data_format_version
    expected_start = datetime.datetime.fromisoformat(session.receipt["clocks"]["start"]["utc"])
    assert nwbfile.session_start_time == expected_start
    t0 = session.receipt["clocks"]["start"]["monotonic_s"]
    duration = session.receipt["clocks"]["stop"]["monotonic_s"] - t0
    for table in nwbfile.events.values():
        timestamps = np.asarray(table["timestamp"][:])
        assert timestamps.min() >= 0
        assert timestamps.max() <= duration
    assert nwbfile.session_description == "Test description of the session."
    assert list(nwbfile.experimenter) == ["Doe, Jane"]
    assert (nwbfile.lab, nwbfile.institution) == ("Test Lab", "Test University")
    subject = nwbfile.subject
    assert (subject.subject_id, subject.species, subject.sex) == ("monkey_T", "Macaca mulatta", "M")
    assert subject.date_of_birth == datetime.datetime(2015, 3, 4, tzinfo=datetime.UTC)


def test_inspector_finds_nothing_serious(nwb_path: Path) -> None:
    serious = [
        message for message in inspect_nwbfile(nwbfile_path=str(nwb_path))
        if message.importance.value >= Importance.BEST_PRACTICE_VIOLATION.value
        and message.check_function_name not in EXCLUDED_CHECKS
    ]
    assert serious == []


def test_identifier_is_stable_and_distinct(
    session_dir: Path, nwb_path: Path, tmp_path: Path,
) -> None:
    again = export_nwb(session_dir, tmp_path / "again.nwb")
    other_dir = _run_session(tmp_path / "other", complete_metadata=True)
    # A second session in a fresh save_dir is also ses-<today>_001, so give it its own ID.
    receipt_path = other_dir / "session_receipt.json"
    receipt = json.loads(receipt_path.read_text())
    receipt["session_id"] = "ses-19990101_007"
    receipt_path.write_text(json.dumps(receipt))
    other = export_nwb(other_dir, tmp_path / "other.nwb")
    ids = []
    for path in (nwb_path, again, other):
        with NWBHDF5IO(str(path), "r") as io:
            ids.append(io.read().identifier)
    assert ids[0] == ids[1]
    assert ids[0] != ids[2]


def test_missing_metadata_warns_once_per_item(tmp_path: Path) -> None:
    session_dir = _run_session(tmp_path / "bare", complete_metadata=False)
    with pytest.warns(MissingMetadataWarning) as record:
        export_nwb(session_dir, tmp_path / "bare.nwb")
    messages = [str(w.message) for w in record if w.category is MissingMetadataWarning]
    # The example subject has unknown sex and no date of birth; no lab or experimenters are set.
    assert len(messages) == 4
    for item in ("sex", "date of birth", "experimenters", "lab or institution"):
        assert sum(item in m for m in messages) == 1


def test_overwrite_is_refused_without_flag(session_dir: Path, nwb_path: Path) -> None:
    with pytest.raises(FileExistsError):
        export_nwb(session_dir, nwb_path)
    export_nwb(session_dir, nwb_path.with_name("copy.nwb"))
    export_nwb(session_dir, nwb_path.with_name("copy.nwb"), overwrite=True)


def test_cli_writes_the_same_file(session_dir: Path, tmp_path: Path) -> None:
    out = tmp_path / "cli.nwb"
    result = subprocess.run(
        [sys.executable, "-c", "from hapticore.cli import main; main()",
         "export-nwb", str(session_dir), str(out)],
        capture_output=True, text=True, timeout=300, env={**os.environ},
    )
    assert result.returncode == 0, result.stderr
    api = export_nwb(session_dir, tmp_path / "api.nwb")
    with NWBHDF5IO(str(out), "r") as a, NWBHDF5IO(str(api), "r") as b:
        file_a, file_b = a.read(), b.read()
        assert file_a.identifier == file_b.identifier
        pd.testing.assert_frame_equal(file_a.trials.to_dataframe(), file_b.trials.to_dataframe())
        assert set(file_a.events) == set(file_b.events)
    refused = subprocess.run(
        [sys.executable, "-c", "from hapticore.cli import main; main()",
         "export-nwb", str(session_dir), str(out)],
        capture_output=True, text=True, timeout=300,
    )
    assert refused.returncode != 0
