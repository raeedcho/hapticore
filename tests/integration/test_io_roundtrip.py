"""hapticore.io reads what the writer produces.

Runs a real ``--fast`` mock session through ``SessionManager`` with two
recording segments, trials running in each, then loads the session directory
with ``hapticore.io`` and checks every table against the format snapshot.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from hapticore.core.config import load_session_config
from hapticore.data_format import DATA_FORMAT_VERSION, snapshot
from hapticore.io import Segment, load_session
from hapticore.io.tables import _SCHEMAS
from hapticore.session import SessionManager
from hapticore.tasks.controller import TaskController

CONFIGS = Path(__file__).parents[2] / "configs"

# The dtype each reader promises for each kind of column.
DTYPES = {
    "float": "float64",
    "int": "Int64",
    "bool": "boolean",
    "str": "object",
    "json": "object",
}
NEW_REWARD_MS = 150
NOTE_TEXT = "monkey  distracted\tby noise"
NOTE_TRIAL = 3
BEHAVIOR_TABLES = (
    "events", "trials", "params", "display", "fields", "audio", "teensy_commands",
)


@pytest.fixture(scope="module")
def session_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    save_dir = tmp_path_factory.mktemp("io_roundtrip")
    config = load_session_config(
        rig=CONFIGS / "rig" / "ci.yaml",
        subject=CONFIGS / "subject" / "example_subject.yaml",
        experiment=CONFIGS / "experiments" / "center_out.yaml",
        overrides={"task": {"num_blocks": 2}, "recording": {"save_dir": str(save_dir)}},
    )
    module_path, class_name = config.task.task_class.rsplit(".", 1)
    task = getattr(__import__(module_path, fromlist=[class_name]), class_name)()

    with SessionManager(config) as session:
        # Same --fast override as hapticore.cli._run.
        params = dict(config.task.params) if config.task.params else {}
        for name, spec in task.PARAMS.items():
            if spec.unit == "s" and spec.type is float:
                params[name] = 0.001

        controller = TaskController(
            task=task,
            haptic=session.haptic,
            display=session.display,
            sync=session.sync,
            audio=session.audio,
            event_publisher=session.publisher,
            trial_manager=session.trial_manager,
            params=params or None,
            poll_rate_hz=1000.0,
            param_rng=session.param_rng,
        )
        try:
            controller.setup()
            # Segment 1 ends at the first block boundary, segment 2 runs the rest.
            session.trial_manager.request_stop(after="block")
            session.start_recording(active_params=controller.configured_params)
            controller.run()
            session.stop_recording()

            # Between the segments: a queued param edit (applied, and logged to
            # params.tsv, at the next trial start) and an experimenter note.
            controller.request_param_updates({"reward_ms": NEW_REWARD_MS})
            session.add_note(NOTE_TEXT, trial_number=NOTE_TRIAL)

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


def _check_columns_and_dtypes(df: pd.DataFrame, file_name: str) -> None:
    expected = list(snapshot(DATA_FORMAT_VERSION)["tsv_headers"][file_name])
    assert list(df.columns) == expected
    for column, kind in _SCHEMAS[file_name].items():
        assert str(df[column].dtype) == DTYPES[kind], f"{file_name}:{column}"


def _segment_tables(segment: Segment) -> dict[str, pd.DataFrame]:
    return {name: getattr(segment, name) for name in BEHAVIOR_TABLES}


def test_two_segments_load_in_order(session_dir: Path) -> None:
    session = load_session(session_dir)
    assert [s.label for s in session.segments] == ["seg-001", "seg-002"]
    assert all(s.complete for s in session.segments)
    assert session.data_format_version == DATA_FORMAT_VERSION
    _check_columns_and_dtypes(session.notes, "notes.tsv")


def test_every_table_matches_snapshot_and_dtypes(session_dir: Path) -> None:
    for segment in load_session(session_dir).segments:
        tables = _segment_tables(segment)
        for name, df in tables.items():
            _check_columns_and_dtypes(df, f"{name}.tsv")
        # Trials ran in each segment, so these are not vacuous.
        assert len(tables["events"]) > 0
        assert len(tables["trials"]) > 0
        assert len(tables["fields"]) > 0


def test_json_columns_are_python_objects(session_dir: Path) -> None:
    for segment in load_session(session_dir).segments:
        trials = segment.trials
        for column in ("condition", "params", "extra_data"):
            assert all(isinstance(v, dict) for v in trials[column]), column
        assert any(trials["condition"].map(bool))
        # The mock display writes no flips; its empty table still loads (above).
        fields = segment.fields
        assert all(isinstance(v, dict) for v in fields["field"])
        events = segment.events
        assert all(v is None or isinstance(v, (dict, list)) for v in events["data"])


def test_fields_flags_are_booleans(session_dir: Path) -> None:
    for segment in load_session(session_dir).segments:
        fields = segment.fields
        for column in ("success", "no_reply"):
            assert fields[column].dtype == "boolean"
            assert not fields[column].isna().any()
            assert all(isinstance(v, bool) for v in fields[column].tolist())
        assert fields["success"].all()
        assert not fields["no_reply"].any()


def test_event_codes_decode_every_state_row(session_dir: Path) -> None:
    for segment in load_session(session_dir).segments:
        events = segment.events
        state_rows = events[events["msg_type"] == "state"]
        assert len(state_rows) > 0
        for code, name in zip(state_rows["event_code"], state_rows["name"], strict=True):
            assert segment.event_codes[int(code)] == name


def test_param_specs_match_receipts(session_dir: Path) -> None:
    session = load_session(session_dir)
    assert session.data_format_version == 2
    specs = session.param_specs
    assert specs is not None
    assert list(specs) == sorted(specs)
    assert specs["center_hold_duration"]["unit"] == "s"
    for segment in session.segments:
        assert segment.param_specs == specs
        assert segment.param_specs == {
            e["name"]: e for e in segment.receipt["param_specs"]
        }


def test_param_edit_is_in_params_tsv(session_dir: Path) -> None:
    first, second = load_session(session_dir).segments
    assert len(first.params) == 0
    edits = second.params[second.params["param"] == "reward_ms"]
    assert len(edits) == 1
    row = edits.iloc[0]
    # JSON columns hold Python values, not strings.
    assert row["old_value"] == 100
    assert row["new_value"] == NEW_REWARD_MS
    assert isinstance(row["new_value"], int)


def test_note_is_in_notes_tsv(session_dir: Path) -> None:
    notes = load_session(session_dir).notes
    assert len(notes) == 1
    row = notes.iloc[0]
    # The writer replaces tabs with spaces, so they cannot break the TSV.
    assert row["text"] == "monkey  distracted by noise"
    assert row["trial_number"] == NOTE_TRIAL
    assert pd.isna(row["segment"])  # added between segments: not recording
    assert row["timestamp_s"] > 0
    assert str(row["time_utc"]).endswith("Z") or "+" in str(row["time_utc"])
