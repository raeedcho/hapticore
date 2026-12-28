"""Receipts are written at start, rewritten at stop, and versioned (RC.6)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hapticore.core.config import (
    DisplayConfig,
    ExperimentConfig,
    HapticConfig,
    RecordingConfig,
    SubjectConfig,
    SyncConfig,
    TaskConfig,
)
from hapticore.data_format import DATA_FORMAT_VERSION
from hapticore.session import SessionManager
from hapticore.session import receipt_io


@pytest.fixture
def config(tmp_path: Path) -> ExperimentConfig:
    return ExperimentConfig(
        experiment_name="test_experiment",
        subject=SubjectConfig(subject_id="test-monkey"),
        haptic=HapticConfig(backend="mock"),
        display=DisplayConfig(backend="mock"),
        recording=RecordingConfig(
            save_dir=tmp_path, granularity="session", data_logging_enabled=False,
        ),
        task=TaskConfig(
            task_class="hapticore.tasks.center_out.CenterOutTask",
            conditions=[{"target_angle": 0}],
            block_size=1,
            num_blocks=1,
        ),
        sync=SyncConfig(backend="mock"),
    )


def _load(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(path.read_text())
    return result


def _assert_common_fields(receipt: dict[str, Any]) -> None:
    assert receipt["data_format_version"] == DATA_FORMAT_VERSION
    assert set(receipt["software"]) == {"hapticore_version", "git_commit", "git_dirty"}
    assert receipt["software"]["hapticore_version"]
    assert set(receipt["clocks"]) == {"start", "stop"}
    assert set(receipt["clocks"]["start"]) == {"monotonic_s", "utc"}


def _no_temp_files(directory: Path) -> bool:
    return not list(directory.glob("*.tmp"))


def test_session_receipt_written_at_start_and_completed_at_stop(
    config: ExperimentConfig,
) -> None:
    mgr = SessionManager(config)
    mgr.start()
    try:
        assert mgr.session_dir is not None
        path = mgr.session_dir / "session_receipt.json"
        started = _load(path)
        _assert_common_fields(started)
        assert started["complete"] is False
        assert started["clocks"]["stop"] is None
        assert started["timing"]["end_utc"] is None
        assert started["timing"]["duration_s"] is None
        assert started["trial_summary"] is None
        assert started["config_snapshot"]["subject"]["subject_id"] == "test-monkey"
        assert started["event_codes"]
        assert _no_temp_files(mgr.session_dir)
    finally:
        mgr.stop()

    stopped = _load(path)
    _assert_common_fields(stopped)
    assert stopped["complete"] is True
    assert set(stopped["clocks"]["stop"]) == {"monotonic_s", "utc"}
    assert stopped["clocks"]["stop"]["monotonic_s"] >= stopped["clocks"]["start"]["monotonic_s"]
    assert stopped["timing"]["duration_s"] is not None
    assert stopped["trial_summary"] is not None
    assert _no_temp_files(mgr.session_dir)


def test_stop_recording_updates_session_receipt_but_keeps_it_incomplete(
    config: ExperimentConfig,
) -> None:
    mgr = SessionManager(config)
    mgr.start()
    try:
        assert mgr.session_dir is not None
        path = mgr.session_dir / "session_receipt.json"
        assert _load(path)["segments"] == []
        mgr.start_recording()
        mgr.stop_recording()
        receipt = _load(path)
        assert receipt["complete"] is False
        assert [s["label"] for s in receipt["segments"]] == ["seg-001"]
    finally:
        mgr.stop()


def test_segment_receipt_written_at_start_and_completed_at_stop(
    config: ExperimentConfig,
) -> None:
    mgr = SessionManager(config)
    mgr.start()
    try:
        mgr.start_recording(active_params={"hold_time": 0.3})
        seg_dir = mgr.current_segment_dir
        assert seg_dir is not None
        path = seg_dir / "segment_receipt.json"
        started = _load(path)
        _assert_common_fields(started)
        assert started["complete"] is False
        assert started["clocks"]["stop"] is None
        assert started["timing"]["end_utc"] is None
        assert started["timing"]["duration_s"] is None
        assert started["trial_range"][1] is None
        assert started["trial_summary"] is None
        assert started["recording"]["data_logger_complete"] is None
        assert started["active_params"] == {"hold_time": 0.3}
        assert _no_temp_files(seg_dir)

        mgr.stop_recording()
        stopped = _load(path)
        _assert_common_fields(stopped)
        assert stopped["complete"] is True
        assert set(stopped["clocks"]["stop"]) == {"monotonic_s", "utc"}
        assert stopped["timing"]["duration_s"] is not None
        assert stopped["trial_range"][1] is not None
        assert stopped["trial_summary"] is not None
        assert stopped["clocks"]["start"] == started["clocks"]["start"]
        assert _no_temp_files(seg_dir)
    finally:
        mgr.stop()


def test_started_segment_that_never_stops_keeps_a_decodable_receipt(
    config: ExperimentConfig,
) -> None:
    mgr = SessionManager(config)
    mgr.start()
    try:
        mgr.start_recording()
        seg_dir = mgr.current_segment_dir
        assert seg_dir is not None
        # Read while the segment is still recording: what a crash leaves behind.
        receipt = _load(seg_dir / "segment_receipt.json")
    finally:
        mgr.stop()

    assert receipt["complete"] is False
    assert receipt["config_snapshot"]["task"]["task_class"] == config.task.task_class
    assert {e["name"] for e in receipt["event_codes"]} >= {"iti"}


def test_git_failure_leaves_commit_and_dirty_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", fail)
    software = receipt_io.collect_software_info()
    assert software["git_commit"] is None
    assert software["git_dirty"] is None
    assert software["hapticore_version"]


def test_git_nonzero_exit_leaves_commit_and_dirty_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(128, "git")

    monkeypatch.setattr(subprocess, "run", fail)
    software = receipt_io.collect_software_info()
    assert software["git_commit"] is None
    assert software["git_dirty"] is None


def test_session_receipt_records_null_git_when_git_unavailable(
    config: ExperimentConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(subprocess, "run", fail)
    mgr = SessionManager(config)
    mgr.start()
    try:
        assert mgr.session_dir is not None
        software = _load(mgr.session_dir / "session_receipt.json")["software"]
    finally:
        mgr.stop()
    assert software["git_commit"] is None
    assert software["git_dirty"] is None


def test_failed_atomic_write_keeps_old_receipt_and_leaves_no_temp_file(
    tmp_path: Path,
) -> None:
    target = tmp_path / "receipt.json"
    receipt_io.write_json_atomic(target, {"complete": False})

    with pytest.raises(TypeError):
        receipt_io.write_json_atomic(target, {"bad": object()})

    assert _load(target) == {"complete": False}
    assert _no_temp_files(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["receipt.json"]


def test_receipt_permissions_follow_the_umask(tmp_path: Path) -> None:
    ordinary = tmp_path / "notes.tsv"
    ordinary.write_text("x\n")
    receipt = tmp_path / "receipt.json"
    receipt_io.write_json_atomic(receipt, {"complete": True})
    receipt_io.write_json_atomic(receipt, {"complete": True})  # replace path too

    assert receipt.stat().st_mode & 0o777 == ordinary.stat().st_mode & 0o777


def test_receipts_carry_param_specs_matching_task_params(
    config: ExperimentConfig,
) -> None:
    from hapticore.tasks.center_out import CenterOutTask  # noqa: PLC0415

    mgr = SessionManager(config)
    mgr.start()
    try:
        mgr.start_recording()
        mgr.stop_recording()
        assert mgr.session_dir is not None
        session = _load(mgr.session_dir / "session_receipt.json")
        segment = _load(mgr.session_dir / "seg-001" / "segment_receipt.json")
    finally:
        mgr.stop()

    for receipt in (session, segment):
        specs = receipt["param_specs"]
        assert [s["name"] for s in specs] == sorted(CenterOutTask.PARAMS)
        for entry in specs:
            spec = CenterOutTask.PARAMS[entry["name"]]
            assert entry == {
                "name": entry["name"],
                "type": spec.type.__name__,
                "unit": spec.unit,
                "description": spec.description,
                "min": spec.min,
                "max": spec.max,
                "randomizable": spec.randomizable,
                "editable": spec.editable,
            }
        by_name = {s["name"]: s for s in specs}
        assert by_name["center_hold_duration"]["unit"] == "s"
