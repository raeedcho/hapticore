"""Unit tests for DataLoggerProcess.

Tests cover:
- _format_event: exact TSV output for StateTransition, TrialEvent, unknown types.
- Haptic logging: raw msgpack payloads round-trip, no .bin/.json files.
- _open_files / _close_files: TSV header, file readability.
- DataLoggerProcess construction and shutdown.
- SessionManager integration with DataLoggerProcess.
- RecordingConfig field changes (data_logging_enabled, no lsl_enabled).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

import msgpack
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
from hapticore.datalog.data_logger_process import DataLoggerProcess

# ---------------------------------------------------------------------------
# TestFormatEvent
# ---------------------------------------------------------------------------


class TestFormatEvent:
    def test_state_transition_format(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "StateTransition",
            "timestamp": 1.234,
            "trial_number": 5,
            "new_state": "hold",
            "previous_state": "reach",
            "trigger": "target_reached",
            "event_code": 3,
        }
        result = DataLoggerProcess._format_event(msg)
        assert result == "1.234\t5\tstate\thold\t3\ttarget_reached\t\n"

    def test_trial_event_format(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialEvent",
            "timestamp": 2.0,
            "trial_number": 5,
            "event_name": "stimulus_on",
            "event_code": 10,
            "data": {},
        }
        result = DataLoggerProcess._format_event(msg)
        assert result == "2.0\t5\tevent\tstimulus_on\t10\t\t{}\n"

    def test_unknown_message_returns_none(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "SessionControl",
            "timestamp": 1.0,
            "action": "start_recording",
            "params": {},
        }
        result = DataLoggerProcess._format_event(msg)
        assert result is None

    def test_missing_msg_type_returns_none(self) -> None:
        msg: dict[str, Any] = {
            "timestamp": 1.0,
            "some_field": "some_value",
        }
        result = DataLoggerProcess._format_event(msg)
        assert result is None

    def test_state_transition_columns_order(self) -> None:
        """Verify exact tab-separated column order."""
        msg: dict[str, Any] = {
            "__msg_type__": "StateTransition",
            "timestamp": 0.5,
            "trial_number": 1,
            "new_state": "intertrial",
            "previous_state": "hold",
            "trigger": "hold_complete",
            "event_code": 7,
        }
        result = DataLoggerProcess._format_event(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert parts == ["0.5", "1", "state", "intertrial", "7", "hold_complete", ""]

    def test_trial_event_columns_order(self) -> None:
        """Verify exact tab-separated column order."""
        msg: dict[str, Any] = {
            "__msg_type__": "TrialEvent",
            "timestamp": 3.14,
            "trial_number": 12,
            "event_name": "reward",
            "event_code": 20,
            "data": {"amount_ms": 200},
        }
        result = DataLoggerProcess._format_event(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert parts == ["3.14", "12", "event", "reward", "20", "", '{"amount_ms":200}']


# ---------------------------------------------------------------------------
# TestOpenCloseFiles
# ---------------------------------------------------------------------------


class TestOpenCloseFiles:
    def test_open_writes_tsv_header(self, tmp_path: Path) -> None:
        events_path = tmp_path / "events.tsv"
        haptic_path = tmp_path / "haptic.msgpack"
        events_file, haptic_file = DataLoggerProcess._open_files(
            events_path, haptic_path,
        )
        try:
            events_file.flush()
            first_line = events_path.read_text().splitlines()[0]
            assert first_line == (
                "timestamp_s\ttrial_number\tmsg_type\tname\tevent_code\ttrigger\tdata"
            )
        finally:
            DataLoggerProcess._close_files(events_file, haptic_file)

    def test_open_creates_haptic_file(self, tmp_path: Path) -> None:
        events_path = tmp_path / "events.tsv"
        haptic_path = tmp_path / "haptic.msgpack"
        events_file, haptic_file = DataLoggerProcess._open_files(
            events_path, haptic_path,
        )
        DataLoggerProcess._close_files(events_file, haptic_file)
        assert haptic_path.exists()
        assert events_path.exists()

    def test_close_flushes_and_files_readable(self, tmp_path: Path) -> None:
        events_path = tmp_path / "events.tsv"
        haptic_path = tmp_path / "haptic.msgpack"
        events_file, haptic_file = DataLoggerProcess._open_files(
            events_path, haptic_path,
        )
        events_file.write("1.0\t1\tstate\thold\t3\n")
        haptic_file.write(b"\x80")  # an empty msgpack map
        DataLoggerProcess._close_files(events_file, haptic_file)

        # Files should be readable after close
        text = events_path.read_text()
        assert "hold" in text
        assert haptic_path.read_bytes() == b"\x80"

    def test_close_handles_none_files(self) -> None:
        # Should not raise
        DataLoggerProcess._close_files(None, None)


# ---------------------------------------------------------------------------
# TestDataLoggerProcessConstruction
# ---------------------------------------------------------------------------


class TestDataLoggerProcessConstruction:
    def _make_zmq_config(self) -> Any:
        from hapticore.core.config import ZMQConfig
        return ZMQConfig()

    def test_ready_event_is_optional(self, tmp_path: Path) -> None:
        proc = DataLoggerProcess(
            session_dir=tmp_path,
            session_id="ses-20260101_001",
            zmq_config=self._make_zmq_config(),
        )
        assert proc.name == "DataLoggerProcess"

    def test_request_shutdown_sets_event(self, tmp_path: Path) -> None:
        proc = DataLoggerProcess(
            session_dir=tmp_path,
            session_id="ses-20260101_001",
            zmq_config=self._make_zmq_config(),
        )
        assert not proc._shutdown.is_set()
        proc.request_shutdown()
        assert proc._shutdown.is_set()

    def test_is_daemon(self, tmp_path: Path) -> None:
        proc = DataLoggerProcess(
            session_dir=tmp_path,
            session_id="ses-20260101_001",
            zmq_config=self._make_zmq_config(),
        )
        assert proc.daemon is True


# ---------------------------------------------------------------------------
# TestSessionManagerDataLoggerIntegration
# ---------------------------------------------------------------------------


class TestSessionManagerDataLoggerIntegration:
    """Tests for DataLoggerProcess integration in SessionManager."""

    def _minimal_config(self, tmp_path: Path, *, data_logging_enabled: bool) -> ExperimentConfig:
        return ExperimentConfig(
            experiment_name="test",
            subject=SubjectConfig(subject_id="monkey"),
            haptic=HapticConfig(backend="mock"),
            display=DisplayConfig(backend="mock"),
            recording=RecordingConfig(
                save_dir=tmp_path,
                granularity="session",
                data_logging_enabled=data_logging_enabled,
            ),
            task=TaskConfig(
                task_class="hapticore.tasks.center_out.CenterOutTask",
                conditions=[{"target_angle": 0}],
                block_size=1,
                num_blocks=1,
            ),
            sync=SyncConfig(backend="mock"),
        )

    def _make_ready_proc_mock(self) -> tuple[MagicMock, Any]:
        """Create a mock DataLoggerProcess that sets ready_event on start()."""
        fake_proc = MagicMock()
        fake_proc.is_alive.return_value = True
        captured: dict[str, Any] = {}

        def make_and_capture(*args: Any, **kwargs: Any) -> MagicMock:
            captured.update(kwargs)
            ready = kwargs.get("ready_event")
            subscribed = kwargs.get("subscribed_event")

            def start_and_set_ready() -> None:
                if ready is not None:
                    ready.set()
                if subscribed is not None:
                    subscribed.set()

            fake_proc.start.side_effect = start_and_set_ready
            return fake_proc

        return fake_proc, make_and_capture

    def test_data_logger_started_when_enabled(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ) as mock_cls:
            mgr = SessionManager(config)
            mgr.start()
            try:
                mgr.start_recording()
                mock_cls.assert_called_once()
                fake_proc.start.assert_called_once()
            finally:
                mgr.stop()

    @pytest.mark.parametrize(
        ("backend", "expected"), [("mock", False), ("psychopy", True)],
    )
    def test_display_expected_flag_follows_display_backend(
        self, tmp_path: Path, backend: Literal["mock", "psychopy"], expected: bool,
    ) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ) as mock_cls:
            mgr = SessionManager(config)
            mgr.start()
            try:
                # Switch the backend only for the logger start, so no real
                # DisplayProcess is launched.
                mgr._config = mgr._config.model_copy(
                    update={"display": DisplayConfig(backend=backend)},
                )
                mgr.start_recording()
                assert mock_cls.call_args.kwargs["display_expected"] is expected
            finally:
                mgr._config = config
                mgr.stop()

    @pytest.mark.parametrize(
        ("backend", "expected"), [("mock", False), ("teensy", True)],
    )
    def test_sync_expected_flag_follows_sync_backend(
        self, tmp_path: Path, backend: Literal["mock", "teensy"], expected: bool,
    ) -> None:
        from hapticore.core.config import SyncConfig
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ) as mock_cls:
            mgr = SessionManager(config)
            mgr.start()
            try:
                # Switch the backend only for the logger start, so no real
                # SyncProcess is launched.
                mgr._config = mgr._config.model_copy(
                    update={"sync": SyncConfig(backend=backend)},
                )
                mgr.start_recording()
                assert mock_cls.call_args.kwargs["sync_expected"] is expected
            finally:
                mgr._config = config
                mgr.stop()

    def test_data_logger_not_started_when_disabled(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=False)

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
        ) as mock_cls:
            mgr = SessionManager(config)
            mgr.start()
            try:
                mock_cls.assert_not_called()
            finally:
                mgr.stop()

    def _record_with_fake_logger(
        self, tmp_path: Path, *, alive: bool, exit_code: int | None,
    ) -> tuple[Any, dict[str, Any], list[bool | None]]:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()
        fake_proc.exitcode = exit_code
        seen: list[bool | None] = []
        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ):
            mgr = SessionManager(config)
            mgr.start()
            try:
                seen.append(mgr.data_logger_alive)  # not recording yet
                mgr.start_recording()
                fake_proc.is_alive.return_value = alive
                seen.append(mgr.data_logger_alive)
                seg_dir = mgr.current_segment_dir
                assert seg_dir is not None
                mgr.stop_recording()
                seen.append(mgr.data_logger_alive)
            finally:
                mgr.stop()
        receipt = json.loads((seg_dir / "segment_receipt.json").read_text())
        return receipt["recording"], receipt, seen

    def test_dead_logger_recorded_in_receipt(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level("ERROR"):
            rec, _, seen = self._record_with_fake_logger(
                tmp_path, alive=False, exit_code=1,
            )
        assert seen == [None, False, None]
        assert rec["data_logger_complete"] is False
        assert rec["data_logger_exit_code"] == 1
        assert any("DataLoggerProcess exited" in r.message for r in caplog.records)

    def test_running_logger_recorded_in_receipt(self, tmp_path: Path) -> None:
        rec, _, seen = self._record_with_fake_logger(
            tmp_path, alive=True, exit_code=None,
        )
        assert seen == [None, True, None]
        assert rec["data_logger_complete"] is True
        assert rec["data_logger_exit_code"] is None

    def test_logger_fields_null_when_disabled(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager

        mgr = SessionManager(self._minimal_config(tmp_path, data_logging_enabled=False))
        mgr.start()
        try:
            mgr.start_recording()
            assert mgr.data_logger_alive is None
            seg_dir = mgr.current_segment_dir
            assert seg_dir is not None
            mgr.stop_recording()
        finally:
            mgr.stop()
        rec = json.loads((seg_dir / "segment_receipt.json").read_text())["recording"]
        assert rec["data_logger_complete"] is None
        assert rec["data_logger_exit_code"] is None

    def test_logger_that_exits_on_its_own_gets_join_not_shutdown(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()
        fake_proc.is_alive.return_value = False

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ):
            mgr = SessionManager(config)
            mgr.start()
            mgr.start_recording()
            fake_proc.is_alive.return_value = False
            mgr.stop_recording()
            mgr.stop()

        fake_proc.join.assert_called()
        fake_proc.request_shutdown.assert_not_called()
        fake_proc.terminate.assert_not_called()

    def test_logger_that_stays_alive_gets_shutdown_then_terminate(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()
        fake_proc.is_alive.return_value = True
        calls: list[str] = []
        fake_proc.request_shutdown.side_effect = lambda: calls.append("shutdown")
        fake_proc.terminate.side_effect = lambda: calls.append("terminate")

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ):
            mgr = SessionManager(config)
            mgr.start()
            mgr.start_recording()
            mgr.stop_recording()
            mgr.stop()

        fake_proc.request_shutdown.assert_called_once()
        fake_proc.terminate.assert_called_once()
        assert calls == ["shutdown", "terminate"]

    def test_data_logger_receives_session_dir(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        captured_kwargs: dict[str, Any] = {}
        fake_proc = MagicMock()
        fake_proc.is_alive.return_value = True

        def capture(*args: Any, **kwargs: Any) -> MagicMock:
            captured_kwargs.update(kwargs)
            ready = kwargs.get("ready_event")
            subscribed = kwargs.get("subscribed_event")

            def start_and_set() -> None:
                if ready is not None:
                    ready.set()
                if subscribed is not None:
                    subscribed.set()

            fake_proc.start.side_effect = start_and_set
            return fake_proc

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=capture,
        ):
            mgr = SessionManager(config)
            mgr.start()
            try:
                mgr.start_recording()
                # DataLoggerProcess receives the segment directory, not session dir
                seg_dir = mgr.current_segment_dir
                assert captured_kwargs.get("session_dir") == seg_dir
                assert mgr.session_dir is not None
                assert captured_kwargs["session_dir"].parent == mgr.session_dir
            finally:
                mgr.stop()

    def test_data_logger_receives_session_id(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        captured_kwargs: dict[str, Any] = {}
        fake_proc = MagicMock()
        fake_proc.is_alive.return_value = True

        def capture(*args: Any, **kwargs: Any) -> MagicMock:
            captured_kwargs.update(kwargs)
            ready = kwargs.get("ready_event")
            subscribed = kwargs.get("subscribed_event")

            def start_and_set() -> None:
                if ready is not None:
                    ready.set()
                if subscribed is not None:
                    subscribed.set()

            fake_proc.start.side_effect = start_and_set
            return fake_proc

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=capture,
        ):
            mgr = SessionManager(config)
            mgr.start()
            try:
                mgr.start_recording()
                # DataLoggerProcess receives {session_id}_{segment_label} as session_id
                assert mgr.session_id is not None
                expected = f"{mgr.session_id}_seg-001"
                assert captured_kwargs.get("session_id") == expected
            finally:
                mgr.stop()

    def test_receipt_recording_section_has_data_logging_enabled(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=False)
        mgr = SessionManager(config)
        mgr.start()
        mgr.stop()

        assert mgr.session_dir is not None
        receipt_path = mgr.session_dir / "session_receipt.json"
        with receipt_path.open() as f:
            receipt = json.load(f)
        assert "data_logging_enabled" in receipt["recording"]
        assert receipt["recording"]["data_logging_enabled"] is False

    def test_receipt_recording_systems_includes_data_logger(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.session import SessionManager

        config = self._minimal_config(tmp_path, data_logging_enabled=True)
        fake_proc, make_and_capture = self._make_ready_proc_mock()
        fake_proc.is_alive.return_value = False

        with patch(
            "hapticore.session.manager.DataLoggerProcess",
            side_effect=make_and_capture,
        ):
            mgr = SessionManager(config)
            mgr.start()
            mgr.stop()

        assert mgr.session_dir is not None
        receipt_path = mgr.session_dir / "session_receipt.json"
        with receipt_path.open() as f:
            receipt = json.load(f)
        assert "data_logger" in receipt["hardware"]["recording_systems"]


# ---------------------------------------------------------------------------
# TestConfigChanges
# ---------------------------------------------------------------------------


class TestConfigChanges:
    def test_recording_config_has_data_logging_enabled(self) -> None:
        cfg = RecordingConfig()
        assert hasattr(cfg, "data_logging_enabled")
        assert cfg.data_logging_enabled is True

    def test_recording_config_no_lsl_fields(self) -> None:
        cfg = RecordingConfig()
        assert not hasattr(cfg, "lsl_enabled")
        assert not hasattr(cfg, "lsl_stream_name")

    def test_data_logging_enabled_can_be_set_false(self) -> None:
        cfg = RecordingConfig(data_logging_enabled=False)
        assert cfg.data_logging_enabled is False

    def test_recording_config_default_data_logging_enabled_true(self) -> None:
        cfg = RecordingConfig()
        assert cfg.data_logging_enabled is True


# ---------------------------------------------------------------------------
# TestFormatTrialResult
# ---------------------------------------------------------------------------


class TestFormatTrialResult:
    def test_basic_format(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialResult",
            "timestamp": 5.5,
            "trial_number": 3,
            "block_number": 1,
            "outcome": "success",
            "condition": {"target_angle": 90},
            "params": {"hold_time": 0.5},
            "extra_data": {"reaction_time": 0.45},
        }
        result = DataLoggerProcess._format_trial_result(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert len(parts) == 7
        assert parts[0] == "5.5"
        assert parts[1] == "3"
        assert parts[2] == "1"
        assert parts[3] == "success"
        assert json.loads(parts[4]) == {"target_angle": 90}
        assert json.loads(parts[5]) == {"hold_time": 0.5}
        assert json.loads(parts[6]) == {"reaction_time": 0.45}

    def test_empty_extra_data(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialResult",
            "timestamp": 1.0,
            "trial_number": 0,
            "block_number": 0,
            "outcome": "timeout",
            "condition": {},
            "params": {},
            "extra_data": {},
        }
        result = DataLoggerProcess._format_trial_result(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert parts[6] == "{}"

    def test_missing_field_returns_none(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialResult",
            "timestamp": 1.0,
            # trial_number missing
        }
        result = DataLoggerProcess._format_trial_result(msg)
        assert result is None

    def test_missing_params_returns_none(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialResult",
            "timestamp": 1.0,
            "trial_number": 0,
            "block_number": 0,
            "outcome": "success",
            "condition": {},
            "extra_data": {},
        }
        assert DataLoggerProcess._format_trial_result(msg) is None

    def test_columns_order(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialResult",
            "timestamp": 9.99,
            "trial_number": 47,
            "block_number": 5,
            "outcome": "success",
            "condition": {"id": 1},
            "params": {"k": 2},
            "extra_data": {},
        }
        result = DataLoggerProcess._format_trial_result(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert parts == ["9.99", "47", "5", "success", '{"id":1}', '{"k":2}', "{}"]

    def test_nested_condition_json_encoded(self) -> None:
        msg: dict[str, Any] = {
            "__msg_type__": "TrialResult",
            "timestamp": 1.0,
            "trial_number": 0,
            "block_number": 0,
            "outcome": "success",
            "condition": {"target_angle": 90, "position": [0.08, 0.0]},
            "params": {"spec": {"dist": "uniform", "low": 0.1, "high": 0.2}},
            "extra_data": {"trajectory": [[0.0, 0.0], [0.08, 0.0]]},
        }
        result = DataLoggerProcess._format_trial_result(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        parsed_condition = json.loads(parts[4])
        assert parsed_condition == {"target_angle": 90, "position": [0.08, 0.0]}
        assert json.loads(parts[5]) == {"spec": {"dist": "uniform", "low": 0.1, "high": 0.2}}
        parsed_extra = json.loads(parts[6])
        assert parsed_extra == {"trajectory": [[0.0, 0.0], [0.08, 0.0]]}


# ---------------------------------------------------------------------------
# TestOpenTrialsFile
# ---------------------------------------------------------------------------


class TestOpenTrialsFile:
    def test_header_written(self, tmp_path: Path) -> None:
        trials_path = tmp_path / "test_trials.tsv"
        f = DataLoggerProcess._open_trials_file(trials_path)
        f.close()
        content = trials_path.read_text()
        expected = (
            "timestamp_s\ttrial_number\tblock_number\toutcome\tcondition\tparams\textra_data\n"
        )
        assert content == expected

    def test_file_is_writable(self, tmp_path: Path) -> None:
        trials_path = tmp_path / "test_trials.tsv"
        f = DataLoggerProcess._open_trials_file(trials_path)
        f.write('1.0\t0\t0\tsuccess\t{"a":1}\t{}\n')
        f.close()
        lines = trials_path.read_text().strip().split("\n")
        assert len(lines) == 2  # header + 1 trial


# ---------------------------------------------------------------------------
# TestFormatParamUpdate / TestOpenParamsFile
# ---------------------------------------------------------------------------


def _param_msg(**overrides: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "__msg_type__": "ParamUpdate",
        "timestamp": 3.5,
        "trial_number": 10,
        "param": "hold_time",
        "old_value": 0.5,
        "new_value": 0.3,
    }
    msg.update(overrides)
    return msg


class TestFormatParamUpdate:
    def test_basic_format(self) -> None:
        result = DataLoggerProcess._format_param_update(_param_msg())
        assert result == "3.5\t10\thold_time\t0.5\t0.3\n"

    def test_columns_order(self) -> None:
        msg = _param_msg(
            timestamp=7.77, trial_number=25, param="reach_timeout",
            old_value=5.0, new_value=3.0,
        )
        result = DataLoggerProcess._format_param_update(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert parts == ["7.77", "25", "reach_timeout", "5.0", "3.0"]

    def test_string_values_json_encoded(self) -> None:
        msg = _param_msg(param="some_mode", old_value="easy", new_value="hard")
        result = DataLoggerProcess._format_param_update(msg)
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert parts[2] == "some_mode"
        assert json.loads(parts[3]) == "easy"
        assert json.loads(parts[4]) == "hard"

    def test_dict_values_round_trip(self) -> None:
        old = {"dist": "uniform", "low": 0.1, "high": 0.2}
        new = {"dist": "normal", "mean": 0.5, "sd": 0.05}
        result = DataLoggerProcess._format_param_update(
            _param_msg(old_value=old, new_value=new),
        )
        assert result is not None
        parts = result.rstrip("\n").split("\t")
        assert json.loads(parts[3]) == old
        assert json.loads(parts[4]) == new

    def test_awkward_strings_stay_on_one_row(self) -> None:
        old = "a\tb\nc"
        new = "x->y"
        result = DataLoggerProcess._format_param_update(
            _param_msg(old_value=old, new_value=new),
        )
        assert result is not None
        assert result.count("\n") == 1
        parts = result.rstrip("\n").split("\t")
        assert len(parts) == 5
        assert json.loads(parts[3]) == old
        assert json.loads(parts[4]) == new

    def test_missing_field_returns_none(self) -> None:
        for field in ("timestamp", "trial_number", "param", "old_value", "new_value"):
            msg = _param_msg()
            del msg[field]
            assert DataLoggerProcess._format_param_update(msg) is None, field

    def test_param_update_not_formatted_as_event(self) -> None:
        assert DataLoggerProcess._format_event(_param_msg()) is None


class TestOpenParamsFile:
    def test_header_written(self, tmp_path: Path) -> None:
        params_path = tmp_path / "test_params.tsv"
        f = DataLoggerProcess._open_params_file(params_path)
        f.close()
        assert params_path.read_text() == (
            "timestamp_s\ttrial_number\tparam\told_value\tnew_value\n"
        )


# ---------------------------------------------------------------------------
# Routing through a real DataLoggerProcess
# ---------------------------------------------------------------------------


class TestFormatFieldAndAudio:
    def test_field_command_row(self) -> None:
        msg: dict[str, Any] = {
            "timestamp": 1.5, "trial_number": 2,
            "field": {"type": "null", "params": {}},
            "success": False, "no_reply": True, "error": "timed\tout\nhere",
        }
        assert DataLoggerProcess._format_field_command(msg) == (
            '1.5\t2\t0\t1\ttimed out here\t{"type":"null","params":{}}\n'
        )

    def test_field_command_empty_error(self) -> None:
        msg: dict[str, Any] = {
            "timestamp": 1.5, "trial_number": 2, "field": {"type": "null"},
            "success": True, "no_reply": False, "error": None,
        }
        assert DataLoggerProcess._format_field_command(msg) == (
            '1.5\t2\t1\t0\t\t{"type":"null"}\n'
        )

    def test_field_command_missing_key_returns_none(self) -> None:
        assert DataLoggerProcess._format_field_command({"timestamp": 1.0}) is None

    def test_audio_cue_row(self) -> None:
        assert DataLoggerProcess._format_audio_cue(
            {"timestamp": 3.0, "name": "reward"},
        ) == "3.0\treward\n"

    def test_state_row_sanitizes_trigger(self) -> None:
        row = DataLoggerProcess._format_event({
            "__msg_type__": "StateTransition", "timestamp": 1.0, "trial_number": 1,
            "new_state": "a", "previous_state": "b", "trigger": "x\ty", "event_code": 1,
        })
        assert row == "1.0\t1\tstate\ta\t1\tx y\t\n"


class TestDataLoggerFieldsAudioFiles:
    def test_rows_written(self, tmp_path: Path) -> None:
        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            AudioCue,
            FieldCommand,
            SessionControl,
            TrialEvent,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, _cfg = _make_real_logger(tmp_path, "fa")
        behavior = tmp_path / "behavior"
        probe = serialize(TrialEvent(
            timestamp=0.5, event_name="probe", event_code=0, trial_number=0, data={},
        ))
        spec = {"type": "composite", "params": {"fields": [
            {"type": "channel", "params": {"axes": [1]}},
            {"type": "spring_damper", "params": {"stiffness": 100.0}},
        ]}}
        try:
            proc.start()
            assert ready.wait(10.0)
            _wait_for(
                lambda: "probe" in (behavior / "s_events.tsv").read_text(),
                "subscription",
                lambda: pub.publish(TOPIC_EVENT, probe),
            )
            pub.publish(TOPIC_EVENT, serialize(FieldCommand(
                timestamp=1.0, trial_number=3, field=spec,
                success=False, no_reply=False, error="stiffness too high",
            )))
            pub.publish(TOPIC_EVENT, serialize(AudioCue(timestamp=2.0, name="go")))
            pub.publish(TOPIC_EVENT, serialize(TrialEvent(
                timestamp=3.0, event_name="e", event_code=4, trial_number=3,
                data={"k": [1, 2]},
            )))
            pub.publish(TOPIC_SESSION, serialize(
                SessionControl(timestamp=0.0, action="stop_recording", params={}),
            ))
            proc.join(15.0)
            assert not proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()

        fields = (behavior / "s_fields.tsv").read_text().splitlines()
        assert fields[0] == "timestamp_s\ttrial_number\tsuccess\tno_reply\terror\tfield"
        ts, trial, ok, no_reply, err, field = fields[1].split("\t")
        assert (ts, trial, ok, no_reply, err) == ("1.0", "3", "0", "0", "stiffness too high")
        assert json.loads(field) == spec
        assert (behavior / "s_audio.tsv").read_text().splitlines() == [
            "timestamp_s\tcue", "2.0\tgo",
        ]
        events = (behavior / "s_events.tsv").read_text().splitlines()
        assert events[-1] == '3.0\t3\tevent\te\t4\t\t{"k":[1,2]}'
        assert "FieldCommand" not in "".join(events)

    def test_header_only_when_nothing_arrives(self, tmp_path: Path) -> None:
        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, _cfg = _make_real_logger(tmp_path, "fe")
        try:
            proc.start()
            assert ready.wait(10.0)
            # Files are created before ready, with nothing published yet.
            proc.request_shutdown()
            proc.join(15.0)
            assert not proc.is_alive()
        finally:
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()
        behavior = tmp_path / "behavior"
        assert (behavior / "s_fields.tsv").read_text() == (
            "timestamp_s\ttrial_number\tsuccess\tno_reply\terror\tfield\n"
        )
        assert (behavior / "s_audio.tsv").read_text() == "timestamp_s\tcue\n"


class TestDataLoggerRouting:
    def test_param_update_routed_to_params_file(self, tmp_path: Path) -> None:
        import multiprocessing
        import time

        import zmq

        from hapticore.core.config import ZMQConfig
        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            ParamUpdate,
            SessionControl,
            StateTransition,
            serialize,
        )
        from hapticore.core.messaging import EventPublisher, make_ipc_address

        (tmp_path / "behavior").mkdir()
        zmq_config = ZMQConfig(
            event_pub_address=make_ipc_address("dl_evt"),
            haptic_state_address=make_ipc_address("dl_state"),
        )
        ready = multiprocessing.Event()
        ctx = zmq.Context()
        pub = EventPublisher(ctx, zmq_config.event_pub_address)
        proc = DataLoggerProcess(tmp_path, "s", zmq_config, ready_event=ready)
        behavior = tmp_path / "behavior"
        events_path = behavior / "s_events.tsv"
        params_path = behavior / "s_params.tsv"

        def wait_for(cond: Any, what: str, republish: Any = None) -> None:
            deadline = time.monotonic() + 15.0
            while not cond():
                assert time.monotonic() < deadline, f"timed out waiting for {what}"
                if republish is not None:
                    republish()
                time.sleep(0.02)

        def msg(action: str) -> bytes:
            return serialize(SessionControl(timestamp=0.0, action=action, params={}))

        try:
            proc.start()
            assert ready.wait(10.0)
            # The files exist as soon as the logger is ready, so they don't
            # prove the subscription is live. Republish a param update until
            # it lands (PUB/SUB drops pre-connection messages).
            hello = ParamUpdate(
                timestamp=0.5, trial_number=-1, param="handshake",
                old_value=0, new_value=1,
            )
            wait_for(
                lambda: "handshake" in params_path.read_text(),
                "subscription handshake",
                lambda: pub.publish(TOPIC_EVENT, serialize(hello)),
            )

            transition = StateTransition(
                timestamp=1.0, trial_number=3, new_state="reach",
                previous_state="iti", trigger="go", event_code=5,
            )
            update = ParamUpdate(
                timestamp=2.0, trial_number=4, param="hold_time",
                old_value=0.5, new_value=0.3,
            )

            # The subscription is known to be live, and a single PUB socket
            # preserves order, so both rows are processed before the stop.
            pub.publish(TOPIC_EVENT, serialize(transition))
            pub.publish(TOPIC_EVENT, serialize(update))
            pub.publish(TOPIC_SESSION, msg("stop_recording"))
            # The logger exits its loop right after closing its files.
            proc.join(15.0)
            assert not proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()

        events_text = events_path.read_text()
        params_lines = params_path.read_text().splitlines()
        assert "hold_time" not in events_text
        assert "\treach\t" in events_text
        assert params_lines[0] == (
            "timestamp_s\ttrial_number\tparam\told_value\tnew_value"
        )
        assert params_lines[-1] == "2.0\t4\thold_time\t0.5\t0.3"


# ---------------------------------------------------------------------------
# Crash safety
# ---------------------------------------------------------------------------


class TestLineBufferedOpeners:
    """Each TSV row must reach the OS without flush() or close()."""

    @pytest.mark.parametrize(
        ("opener", "suffix", "row"),
        [
            (lambda p: DataLoggerProcess._open_files(p, p.with_suffix(".msgpack"))[0],
             "events.tsv", "1.0\t1\tstate\treach\t5\n"),
            (DataLoggerProcess._open_trials_file, "trials.tsv", "1.0\t1\t0\tsuccess\t{}\t{}\t{}\n"),
            (DataLoggerProcess._open_params_file, "params.tsv", "1.0\t1\tp\t1\t2\n"),
            (DataLoggerProcess._open_display_file, "display.tsv", "1.0\t0\t0.9\t1\t[]\n"),
            (DataLoggerProcess._open_fields_file, "fields.tsv", "1.0\t1\t1\t0\t\t{}\n"),
            (DataLoggerProcess._open_audio_file, "audio.tsv", "1.0\tgo\n"),
        ],
    )
    def test_row_visible_without_flush(
        self, tmp_path: Path, opener: Any, suffix: str, row: str,
    ) -> None:
        path = tmp_path / suffix
        f = opener(path)
        try:
            f.write(row)
            text = path.read_text()  # separate reader
            lines = text.splitlines(keepends=True)
            assert len(lines) == 2
            assert lines[0].startswith(("timestamp_s\t", "flip_time_s\t"))
            assert lines[1] == row
        finally:
            f.close()


def _make_real_logger(
    tmp_path: Path, tag: str,
) -> tuple[Any, Any, Any, Any, Any]:
    import multiprocessing

    import zmq

    from hapticore.core.config import ZMQConfig
    from hapticore.core.messaging import EventPublisher, make_ipc_address

    zmq_config = ZMQConfig(
        event_pub_address=make_ipc_address(f"dl_{tag}_evt"),
        haptic_state_address=make_ipc_address(f"dl_{tag}_state"),
    )
    ready = multiprocessing.Event()
    ctx = zmq.Context()
    pub = EventPublisher(ctx, zmq_config.event_pub_address)
    proc = DataLoggerProcess(tmp_path, "s", zmq_config, ready_event=ready)
    return proc, ready, ctx, pub, zmq_config


def _make_display_logger(
    tmp_path: Path, tag: str, *, display_expected: bool,
) -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    """A real logger with a display PUB socket. Returns
    (proc, ready, subscribed, ctx, event_pub, display_pub, zmq_config)."""
    import multiprocessing

    import zmq

    from hapticore.core.config import ZMQConfig
    from hapticore.core.messaging import EventPublisher, make_ipc_address

    zmq_config = ZMQConfig(
        event_pub_address=make_ipc_address(f"dl_{tag}_evt"),
        haptic_state_address=make_ipc_address(f"dl_{tag}_state"),
        display_event_address=make_ipc_address(f"dl_{tag}_disp"),
    )
    ready = multiprocessing.Event()
    subscribed = multiprocessing.Event()
    ctx = zmq.Context()
    event_pub = EventPublisher(ctx, zmq_config.event_pub_address)
    display_pub = EventPublisher(ctx, zmq_config.display_event_address)
    proc = DataLoggerProcess(
        tmp_path, "s", zmq_config, ready_event=ready, subscribed_event=subscribed,
        display_expected=display_expected,
    )
    return proc, ready, subscribed, ctx, event_pub, display_pub, zmq_config


def _wait_for(cond: Any, what: str, republish: Any = None, timeout: float = 15.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        if republish is not None:
            republish()
        time.sleep(0.02)


class TestLoggerSubscribedEvent:
    def test_set_only_by_logger_handshake(self, tmp_path: Path) -> None:
        import multiprocessing

        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            ParamUpdate,
            SessionControl,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, zmq_config = _make_real_logger(tmp_path, "subscribed")
        subscribed = multiprocessing.Event()
        proc = DataLoggerProcess(
            tmp_path, "s", zmq_config, ready_event=ready, subscribed_event=subscribed,
        )
        params_path = tmp_path / "behavior" / "s_params.tsv"
        hello = ParamUpdate(
            timestamp=0.5, trial_number=-1, param="hello",
            old_value=0, new_value=1,
        )
        handshake = serialize(
            SessionControl(timestamp=0.0, action="logger_handshake", params={}),
        )
        try:
            proc.start()
            assert ready.wait(10.0)
            # Ready alone must not set it, and neither may an event message.
            assert not subscribed.is_set()
            _wait_for(
                lambda: "hello" in params_path.read_text(),
                "event message to be logged",
                lambda: pub.publish(TOPIC_EVENT, serialize(hello)),
            )
            assert not subscribed.is_set()
            _wait_for(
                subscribed.is_set,
                "subscribed_event after handshake",
                lambda: pub.publish(TOPIC_SESSION, handshake),
            )
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()


class TestLoggerStartup:
    def test_files_exist_with_headers_when_ready(self, tmp_path: Path) -> None:
        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, _ = _make_real_logger(tmp_path, "startup")
        try:
            proc.start()
            assert ready.wait(10.0)
            behavior = tmp_path / "behavior"
            headers = {
                "s_events.tsv": (
                    "timestamp_s\ttrial_number\tmsg_type\tname\tevent_code\ttrigger\tdata\n"
                ),
                "s_trials.tsv": (
                    "timestamp_s\ttrial_number\tblock_number\t"
                    "outcome\tcondition\tparams\textra_data\n"
                ),
                "s_params.tsv": "timestamp_s\ttrial_number\tparam\told_value\tnew_value\n",
                "s_display.tsv": (
                    "flip_time_s\tsequence\tcommand_time_s\tphotodiode\tchanges\n"
                ),
            }
            for name, header in headers.items():
                assert (behavior / name).read_text() == header
            assert (behavior / "s_haptic.msgpack").read_bytes() == b""
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()

    def test_missing_behavior_dir_exits_without_ready(self, tmp_path: Path) -> None:
        proc, ready, ctx, pub, _ = _make_real_logger(tmp_path, "nodir")
        try:
            proc.start()
            proc.join(10.0)
            assert not proc.is_alive()
            assert proc.exitcode not in (None, 0)
            assert not ready.is_set()
        finally:
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()


class TestLoggerCrashSafety:
    def test_rows_survive_sigkill(self, tmp_path: Path) -> None:
        import os
        import signal

        from hapticore.core.messages import (
            TOPIC_EVENT,
            ParamUpdate,
            StateTransition,
            TrialResult,
            serialize,
        )

        if not hasattr(signal, "SIGKILL"):
            pytest.skip("SIGKILL unavailable")
        behavior = tmp_path / "behavior"
        behavior.mkdir()
        proc, ready, ctx, pub, _ = _make_real_logger(tmp_path, "kill")
        params = behavior / "s_params.tsv"
        trials = behavior / "s_trials.tsv"
        events = behavior / "s_events.tsv"
        try:
            proc.start()
            assert ready.wait(10.0)
            hello = ParamUpdate(
                timestamp=0.5, trial_number=-1, param="handshake",
                old_value=0, new_value=1,
            )
            _wait_for(
                lambda: "handshake" in params.read_text(), "handshake",
                lambda: pub.publish(TOPIC_EVENT, serialize(hello)),
            )
            pub.publish(TOPIC_EVENT, serialize(TrialResult(
                timestamp=1.0, trial_number=7, block_number=0, outcome="success",
                condition={"a": 1}, params={"hold_time": 0.5}, extra_data={},
            )))
            pub.publish(TOPIC_EVENT, serialize(StateTransition(
                timestamp=2.0, trial_number=7, new_state="reach",
                previous_state="iti", trigger="go", event_code=5,
            )))
            _wait_for(
                lambda: "\tsuccess\t" in trials.read_text()
                and "\treach\t" in events.read_text(),
                "trial and state rows",
            )
            assert proc.pid is not None
            os.kill(proc.pid, signal.SIGKILL)
            proc.join(5.0)
            assert "\tsuccess\t" in trials.read_text()
            assert "\treach\t" in events.read_text()
        finally:
            if proc.is_alive():
                proc.kill()
            pub.close()
            ctx.term()


def _orphan_helper(
    tmp_path: Path, event_addr: str, state_addr: str, log_dir: Path, q: Any,
) -> None:
    """Run in a non-daemonic process: start a logger and report its pid."""
    import multiprocessing

    from hapticore.core.config import ZMQConfig

    ready = multiprocessing.Event()
    proc = DataLoggerProcess(
        tmp_path, "s",
        ZMQConfig(event_pub_address=event_addr, haptic_state_address=state_addr),
        ready_event=ready,
        log_dir=log_dir,
    )
    proc.start()
    ready.wait(10.0)
    q.put(proc.pid)
    import time

    time.sleep(60)


def _pid_alive(pid: int) -> bool:
    import os

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A killed-but-unreaped process still answers signal 0.
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


class TestOrphanedLogger:
    def test_orphaned_logger_exits(self, tmp_path: Path) -> None:
        import multiprocessing
        import os
        import signal

        from hapticore.core.messaging import make_ipc_address

        if not hasattr(signal, "SIGKILL"):
            pytest.skip("SIGKILL unavailable")
        (tmp_path / "behavior").mkdir()
        log_dir = tmp_path / "logs"
        log_dir.mkdir()
        mp = multiprocessing.get_context("spawn")
        q = mp.Queue()
        helper = mp.Process(
            target=_orphan_helper,
            args=(
                tmp_path, make_ipc_address("orph_evt"), make_ipc_address("orph_state"),
                log_dir, q,
            ),
            daemon=False,
        )
        logger_pid: int | None = None
        try:
            helper.start()
            logger_pid = q.get(timeout=30.0)
            assert helper.pid is not None
            os.kill(helper.pid, signal.SIGKILL)  # skips helper's atexit
            helper.join(5.0)
            _wait_for(
                lambda: not _pid_alive(logger_pid), "orphaned logger to exit", timeout=20.0,
            )
            # Exiting alone proves nothing (a crash exits too); the warning is
            # written only when run()'s finally block ran after the watchdog
            # set the shutdown flag.
            log_file = log_dir / "data_logger.log"
            _wait_for(
                lambda: log_file.exists()
                and "shut down without a stop message" in log_file.read_text(),
                "normal-path shutdown warning",
                timeout=20.0,
            )
        finally:
            if helper.is_alive():
                helper.kill()
            if logger_pid is not None:
                try:
                    os.kill(logger_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


class TestStopRecordingWaitsForLogger:
    """stop_recording() lets a real logger exit on its own after the stop message."""

    @staticmethod
    def _config(tmp_path: Path) -> ExperimentConfig:
        return TestSessionManagerDataLoggerIntegration()._minimal_config(
            tmp_path, data_logging_enabled=True,
        )

    def test_clean_stop_writes_every_event_without_forced_shutdown(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.core.messages import TOPIC_EVENT, StateTransition, serialize
        from hapticore.session import SessionManager

        n_events = 200
        with patch.object(
            DataLoggerProcess, "request_shutdown", autospec=True,
            side_effect=DataLoggerProcess.request_shutdown,
        ) as spy:
            with SessionManager(self._config(tmp_path)) as mgr:
                mgr.start_recording()
                seg_dir = mgr.current_segment_dir
                assert seg_dir is not None
                for i in range(n_events):
                    mgr.publisher.publish(
                        TOPIC_EVENT,
                        serialize(StateTransition(
                            timestamp=float(i), previous_state="a",
                            new_state="b", trigger="t", trial_number=0,
                            event_code=1,
                        )),
                    )
                mgr.stop_recording()
                session_dir = mgr.session_dir
            spy.assert_not_called()

        assert session_dir is not None
        events = next((seg_dir / "behavior").glob("*_events.tsv")).read_text()
        assert len(events.splitlines()) - 1 == n_events
        log = (session_dir / "logs" / "data_logger.log").read_text()
        assert "recording stopped" in log

    def test_missing_stop_message_falls_back_to_shutdown(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager
        from hapticore.session import manager as manager_mod

        real_publish = SessionManager._publish_session

        def drop_stop(self: Any, action: str, params: Any = None) -> None:
            if action != "stop_recording":
                real_publish(self, action, params)

        with (
            patch.object(manager_mod, "_DATA_LOGGER_SHUTDOWN_TIMEOUT_S", 0.3),
            patch.object(SessionManager, "_publish_session", drop_stop),
            patch.object(
                DataLoggerProcess, "request_shutdown", autospec=True,
                side_effect=DataLoggerProcess.request_shutdown,
            ) as spy,
        ):
            with SessionManager(self._config(tmp_path)) as mgr:
                mgr.start_recording()
                seg_dir = mgr.current_segment_dir
                assert seg_dir is not None
                proc = mgr._data_logger_proc
                assert proc is not None
                mgr.stop_recording()
                assert spy.call_count >= 1
                assert not proc.is_alive()
                session_dir = mgr.session_dir
        assert session_dir is not None
        log = (session_dir / "logs" / "data_logger.log").read_text()
        assert "shut down without a stop message" in log
        assert "recording stopped" not in log

    def test_immediate_stop_after_start_is_not_dropped(self, tmp_path: Path) -> None:
        from hapticore.session import SessionManager

        with patch.object(
            DataLoggerProcess, "request_shutdown", autospec=True,
            side_effect=DataLoggerProcess.request_shutdown,
        ) as spy:
            with SessionManager(self._config(tmp_path)) as mgr:
                mgr.start_recording()
                mgr.stop_recording()
                session_dir = mgr.session_dir
            spy.assert_not_called()

        assert session_dir is not None
        log = (session_dir / "logs" / "data_logger.log").read_text()
        assert "recording stopped" in log


class TestFormatDisplayFlip:
    def test_row_and_changes_round_trip(self) -> None:
        changes = [
            {"action": "hide", "stim_id": "center"},
            {"action": "clear", "stim_id": None},
        ]
        msg: dict[str, Any] = {
            "__msg_type__": "DisplayFlip", "timestamp": 5.5, "sequence": 3,
            "command_timestamp": 5.4, "photodiode": 1, "changes": changes,
        }
        line = DataLoggerProcess._format_display_flip(msg)
        assert line is not None
        assert line.endswith("\n")
        cols = line.rstrip("\n").split("\t")
        assert len(cols) == 5
        assert cols[:4] == ["5.5", "3", "5.4", "1"]
        assert json.loads(cols[4]) == changes
        assert " " not in cols[4]  # compact JSON

    def test_disabled_photodiode_is_empty_field(self) -> None:
        msg: dict[str, Any] = {
            "timestamp": 1.0, "sequence": 0, "command_timestamp": 0.9,
            "photodiode": None, "changes": [],
        }
        line = DataLoggerProcess._format_display_flip(msg)
        assert line == "1.0\t0\t0.9\t\t[]\n"

    def test_missing_field_returns_none(self) -> None:
        assert DataLoggerProcess._format_display_flip({"timestamp": 1.0}) is None


class TestLoggerDisplayStream:
    def _stop(self, pub: Any) -> Any:
        from hapticore.core.messages import TOPIC_SESSION, SessionControl, serialize

        payload = serialize(
            SessionControl(timestamp=0.0, action="stop_recording", params={}),
        )
        return lambda: pub.publish(TOPIC_SESSION, payload)

    def test_flips_logged_heartbeats_ignored(self, tmp_path: Path) -> None:
        from hapticore.core.messages import (
            TOPIC_EVENT,
            DisplayFlip,
            DisplayHeartbeat,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, _sub, ctx, event_pub, display_pub, _ = _make_display_logger(
            tmp_path, "flips", display_expected=True,
        )
        display_path = tmp_path / "behavior" / "s_display.tsv"
        changes = [{"action": "show", "stim_id": "t"}]
        flip = DisplayFlip(
            timestamp=2.0, sequence=0, command_timestamp=1.9,
            photodiode=0, changes=changes,
        )
        try:
            proc.start()
            assert ready.wait(10.0)
            # Heartbeats prove the subscription; flips follow once live.
            _wait_for(
                lambda: len(display_path.read_text().splitlines()) >= 2,
                "flip row",
                lambda: (
                    display_pub.publish(
                        TOPIC_EVENT, serialize(DisplayHeartbeat(timestamp=1.0)),
                    ),
                    display_pub.publish(TOPIC_EVENT, serialize(flip)),
                ),
            )
            _wait_for(
                lambda: not proc.is_alive(), "logger exit",
                self._stop(event_pub),
            )
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            event_pub.close()
            display_pub.close()
            ctx.term()
        lines = display_path.read_text().splitlines()
        assert lines[0] == "flip_time_s\tsequence\tcommand_time_s\tphotodiode\tchanges"
        rows = [ln.split("\t") for ln in lines[1:]]
        assert rows  # at least one flip, and every row is a flip (5 columns)
        for cols in rows:
            assert cols[:4] == ["2.0", "0", "1.9", "0"]
            assert json.loads(cols[4]) == changes

    def test_segment_without_flips_has_header_only(self, tmp_path: Path) -> None:
        from hapticore.core.messages import TOPIC_EVENT, DisplayHeartbeat, serialize

        (tmp_path / "behavior").mkdir()
        proc, ready, _sub, ctx, event_pub, display_pub, _ = _make_display_logger(
            tmp_path, "hdr", display_expected=True,
        )
        try:
            proc.start()
            assert ready.wait(10.0)
            beat = serialize(DisplayHeartbeat(timestamp=1.0))
            stop = self._stop(event_pub)

            def republish() -> None:
                display_pub.publish(TOPIC_EVENT, beat)
                stop()

            _wait_for(lambda: not proc.is_alive(), "logger exit", republish)
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            event_pub.close()
            display_pub.close()
            ctx.term()
        text = (tmp_path / "behavior" / "s_display.tsv").read_text()
        assert text == "flip_time_s\tsequence\tcommand_time_s\tphotodiode\tchanges\n"

    def test_subscribed_waits_for_display_message_when_expected(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            DisplayHeartbeat,
            SessionControl,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, subscribed, ctx, event_pub, display_pub, _ = _make_display_logger(
            tmp_path, "wait", display_expected=True,
        )
        handshake = serialize(
            SessionControl(timestamp=0.0, action="logger_handshake", params={}),
        )
        trials_probe = tmp_path / "behavior" / "s_events.tsv"
        try:
            proc.start()
            assert ready.wait(10.0)
            # Event-bus handshake alone must not set it. Republish until a
            # later session message is demonstrably processed: an events row.
            from hapticore.core.messages import TrialEvent

            probe = serialize(
                TrialEvent(timestamp=1.0, event_name="probe", event_code=0,
                           trial_number=0, data={}),
            )

            def republish_bus() -> None:
                event_pub.publish(TOPIC_SESSION, handshake)
                event_pub.publish(TOPIC_EVENT, probe)

            _wait_for(
                lambda: "probe" in trials_probe.read_text(),
                "event-bus handshake to be processed", republish_bus,
            )
            event_pub.publish(TOPIC_SESSION, handshake)
            import time

            time.sleep(0.3)
            assert not subscribed.is_set()
            _wait_for(
                subscribed.is_set, "subscribed_event after display message",
                lambda: (
                    event_pub.publish(TOPIC_SESSION, handshake),
                    display_pub.publish(
                        TOPIC_EVENT, serialize(DisplayHeartbeat(timestamp=1.0)),
                    ),
                ),
            )
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            event_pub.close()
            display_pub.close()
            ctx.term()

    def test_subscribed_set_by_event_bus_alone_without_display(
        self, tmp_path: Path,
    ) -> None:
        from hapticore.core.messages import TOPIC_SESSION, SessionControl, serialize

        (tmp_path / "behavior").mkdir()
        proc, ready, subscribed, ctx, event_pub, display_pub, _ = _make_display_logger(
            tmp_path, "nodisp", display_expected=False,
        )
        handshake = serialize(
            SessionControl(timestamp=0.0, action="logger_handshake", params={}),
        )
        try:
            proc.start()
            assert ready.wait(10.0)
            _wait_for(
                subscribed.is_set, "subscribed_event after handshake",
                lambda: event_pub.publish(TOPIC_SESSION, handshake),
            )
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            event_pub.close()
            display_pub.close()
            ctx.term()


def _make_sync_logger(
    tmp_path: Path, tag: str, *, sync_expected: bool,
) -> tuple[Any, Any, Any, Any, Any, Any]:
    """A real logger with a sync PUB socket. Returns
    (proc, ready, subscribed, ctx, event_pub, sync_pub)."""
    import multiprocessing

    import zmq

    from hapticore.core.config import ZMQConfig
    from hapticore.core.messaging import EventPublisher, make_ipc_address

    zmq_config = ZMQConfig(
        event_pub_address=make_ipc_address(f"dl_{tag}_evt"),
        haptic_state_address=make_ipc_address(f"dl_{tag}_state"),
        display_event_address=make_ipc_address(f"dl_{tag}_disp"),
        sync_event_address=make_ipc_address(f"dl_{tag}_sync"),
    )
    ready = multiprocessing.Event()
    subscribed = multiprocessing.Event()
    ctx = zmq.Context()
    event_pub = EventPublisher(ctx, zmq_config.event_pub_address)
    sync_pub = EventPublisher(ctx, zmq_config.sync_event_address)
    proc = DataLoggerProcess(
        tmp_path, "s", zmq_config, ready_event=ready, subscribed_event=subscribed,
        sync_expected=sync_expected,
    )
    return proc, ready, subscribed, ctx, event_pub, sync_pub


class TestLoggerSyncStream:
    def _finish(self, proc: Any, ctx: Any, *pubs: Any) -> None:
        proc.request_shutdown()
        proc.join(5.0)
        if proc.is_alive():
            proc.terminate()
        for pub in pubs:
            pub.close()
        ctx.term()

    def test_records_logged_in_order_heartbeats_ignored(self, tmp_path: Path) -> None:
        from hapticore.core.messages import (
            TOPIC_EVENT,
            SyncHeartbeat,
            TeensyCommand,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, _sub, ctx, event_pub, sync_pub = _make_sync_logger(
            tmp_path, "order", sync_expected=True,
        )
        path = tmp_path / "behavior" / "s_teensy_commands.tsv"
        beat = serialize(SyncHeartbeat(timestamp=1.0))
        cmds = [
            serialize(TeensyCommand(timestamp=2.0 + i, sequence=i, command=c))
            for i, c in enumerate(["S1", "E20", "R100"])
        ]

        try:
            proc.start()
            assert ready.wait(10.0)
            # subscribed_event needs a sync message plus an event-bus
            # handshake, so it proves the sync subscription is live.
            from hapticore.core.messages import TOPIC_SESSION, SessionControl

            handshake = serialize(
                SessionControl(timestamp=0.0, action="logger_handshake", params={}),
            )
            _wait_for(
                _sub.is_set, "sync subscription live",
                lambda: (
                    sync_pub.publish(TOPIC_EVENT, beat),
                    event_pub.publish(TOPIC_SESSION, handshake),
                ),
            )
            for payload in cmds:
                sync_pub.publish(TOPIC_EVENT, payload)
                sync_pub.publish(TOPIC_EVENT, beat)
            _wait_for(
                lambda: len(path.read_text().splitlines()) >= 4, "three records",
            )
        finally:
            self._finish(proc, ctx, event_pub, sync_pub)
        lines = path.read_text().splitlines()
        assert lines == [
            "timestamp_s\tsequence\tcommand",
            "2.0\t0\tS1", "3.0\t1\tE20", "4.0\t2\tR100",
        ]

    def test_subscribed_waits_for_sync_message_when_expected(
        self, tmp_path: Path,
    ) -> None:
        import time

        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            SessionControl,
            SyncHeartbeat,
            TrialEvent,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, subscribed, ctx, event_pub, sync_pub = _make_sync_logger(
            tmp_path, "swait", sync_expected=True,
        )
        handshake = serialize(
            SessionControl(timestamp=0.0, action="logger_handshake", params={}),
        )
        probe = serialize(
            TrialEvent(timestamp=1.0, event_name="probe", event_code=0,
                       trial_number=0, data={}),
        )
        events_path = tmp_path / "behavior" / "s_events.tsv"
        try:
            proc.start()
            assert ready.wait(10.0)
            _wait_for(
                lambda: "probe" in events_path.read_text(),
                "event-bus handshake to be processed",
                lambda: (
                    event_pub.publish(TOPIC_SESSION, handshake),
                    event_pub.publish(TOPIC_EVENT, probe),
                ),
            )
            event_pub.publish(TOPIC_SESSION, handshake)
            time.sleep(0.3)
            assert not subscribed.is_set()
            _wait_for(
                subscribed.is_set, "subscribed_event after sync message",
                lambda: (
                    event_pub.publish(TOPIC_SESSION, handshake),
                    sync_pub.publish(
                        TOPIC_EVENT, serialize(SyncHeartbeat(timestamp=1.0)),
                    ),
                ),
            )
        finally:
            self._finish(proc, ctx, event_pub, sync_pub)

    def test_subscribed_ignores_sync_when_not_expected(self, tmp_path: Path) -> None:
        from hapticore.core.messages import TOPIC_SESSION, SessionControl, serialize

        (tmp_path / "behavior").mkdir()
        proc, ready, subscribed, ctx, event_pub, sync_pub = _make_sync_logger(
            tmp_path, "nosync", sync_expected=False,
        )
        handshake = serialize(
            SessionControl(timestamp=0.0, action="logger_handshake", params={}),
        )
        try:
            proc.start()
            assert ready.wait(10.0)
            _wait_for(
                subscribed.is_set, "subscribed_event after handshake",
                lambda: event_pub.publish(TOPIC_SESSION, handshake),
            )
        finally:
            self._finish(proc, ctx, event_pub, sync_pub)

    def test_record_queued_before_stop_is_written(self, tmp_path: Path) -> None:
        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            SessionControl,
            SyncHeartbeat,
            TeensyCommand,
            serialize,
        )

        (tmp_path / "behavior").mkdir()
        proc, ready, _sub, ctx, event_pub, sync_pub = _make_sync_logger(
            tmp_path, "drain", sync_expected=True,
        )
        stop = serialize(
            SessionControl(timestamp=0.0, action="stop_recording", params={}),
        )
        records = [
            serialize(TeensyCommand(timestamp=5.0 + i, sequence=i, command=f"E{i}"))
            for i in range(50)
        ]
        try:
            proc.start()
            assert ready.wait(10.0)
            # sync_expected=True: subscribed_event needs a sync message plus
            # an event-bus handshake, so it proves both subscriptions are live.
            _wait_for(
                _sub.is_set, "both sockets live",
                lambda: (
                    sync_pub.publish(
                        TOPIC_EVENT, serialize(SyncHeartbeat(timestamp=0.0)),
                    ),
                    event_pub.publish(
                        TOPIC_SESSION,
                        serialize(SessionControl(
                            timestamp=0.0, action="logger_handshake", params={},
                        )),
                    ),
                ),
            )
            # Publish the record and the stop back to back. The sync socket
            # is separate from the bus, so the record is queued but not
            # ordered against stop_recording; the logger must drain it.
            for record in records:
                sync_pub.publish(TOPIC_EVENT, record)
            event_pub.publish(TOPIC_SESSION, stop)
            _wait_for(lambda: not proc.is_alive(), "logger exit", None)
        finally:
            self._finish(proc, ctx, event_pub, sync_pub)
        lines = (tmp_path / "behavior" / "s_teensy_commands.tsv").read_text().splitlines()
        assert lines == ["timestamp_s\tsequence\tcommand"] + [
            f"{5.0 + i}\t{i}\tE{i}" for i in range(50)
        ]

    def test_header_only_without_sync_process(self, tmp_path: Path) -> None:
        (tmp_path / "behavior").mkdir()
        proc, ready, _sub, ctx, event_pub, sync_pub = _make_sync_logger(
            tmp_path, "hdr", sync_expected=False,
        )
        try:
            proc.start()
            assert ready.wait(10.0)
        finally:
            self._finish(proc, ctx, event_pub, sync_pub)
        text = (tmp_path / "behavior" / "s_teensy_commands.tsv").read_text()
        assert text == "timestamp_s\tsequence\tcommand\n"


# ---------------------------------------------------------------------------
# Haptic state as raw msgpack
# ---------------------------------------------------------------------------


def _haptic_state(sequence: int, field_state: dict[str, Any]) -> Any:
    from hapticore.core.messages import HapticState

    return HapticState(
        timestamp=1.0 + 0.005 * sequence,
        sequence=sequence,
        position=[0.01 * sequence, 0.0, 0.0],
        velocity=[0.0, 0.1, 0.0],
        force=[0.0, 0.0, 0.5],
        active_field="composite",
        field_state=field_state,
    )


def _read_haptic(path: Path) -> list[dict[str, Any]]:
    """Unpack every complete map; stop at a truncated tail."""
    unpacker = msgpack.Unpacker(raw=False)
    unpacker.feed(path.read_bytes())
    return list(unpacker)


class TestHapticMsgpack:
    # Writes larger than the file's buffer push earlier data through to
    # disk, so a large sample makes everything before it visible without
    # waiting for the logger to flush or close.
    _FLUSHER = "x" * 32768

    def test_payloads_round_trip_in_order(self, tmp_path: Path) -> None:
        from hapticore.core.messages import (
            TOPIC_SESSION,
            TOPIC_STATE,
            SessionControl,
            serialize,
        )
        from hapticore.core.messaging import EventPublisher

        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, zmq_config = _make_real_logger(tmp_path, "hrt")
        state_pub = EventPublisher(ctx, zmq_config.haptic_state_address)
        haptic_path = tmp_path / "behavior" / "s_haptic.msgpack"
        samples = [
            _haptic_state(i, {
                "children": [
                    {"phi": 0.1 * i, "phi_dot": -0.2, "spilled": i == 2},
                    {"stretch": [0.0, 0.01 * i, 0.0]},
                ],
                "bodies": [
                    {"id": 1, "pos": [0.1, 0.2], "angle": 0.3 * i},
                    {"id": 2, "pos": [0.4, 0.5], "angle": 0.0},
                ][: 1 + i % 2],
            })
            for i in range(5)
        ]
        hello = serialize(_haptic_state(-1, {"pad": self._FLUSHER}))
        done = serialize(_haptic_state(999, {"pad": self._FLUSHER}))

        def logged_sequences() -> list[int]:
            return [m["sequence"] for m in _read_haptic(haptic_path)]

        try:
            proc.start()
            assert ready.wait(10.0)
            # PUB/SUB drops pre-connection messages: republish until one lands.
            _wait_for(
                lambda: bool(logged_sequences()),
                "haptic subscription",
                lambda: state_pub.publish(TOPIC_STATE, hello),
            )
            for sample in samples:
                state_pub.publish(TOPIC_STATE, serialize(sample))
            state_pub.publish(TOPIC_STATE, done)
            _wait_for(lambda: 999 in logged_sequences(), "all samples written")
            pub.publish(
                TOPIC_SESSION,
                serialize(SessionControl(timestamp=0.0, action="stop_recording", params={})),
            )
            proc.join(15.0)
            assert not proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            state_pub.close()
            pub.close()
            ctx.term()

        logged = [m for m in _read_haptic(haptic_path) if 0 <= m["sequence"] < 999]
        expected = [msgpack.unpackb(serialize(s), raw=False) for s in samples]
        assert logged == expected
        assert logged[2]["field_state"]["children"][0]["spilled"] is True
        assert logged[1]["field_state"]["bodies"] == samples[1].field_state["bodies"]
        assert all(m["active_field"] == "composite" for m in logged)

    def test_no_binary_or_sidecar_files(self, tmp_path: Path) -> None:
        from hapticore.core.messages import TOPIC_SESSION, SessionControl, serialize

        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, _ = _make_real_logger(tmp_path, "nobin")
        stop = serialize(SessionControl(timestamp=0.0, action="stop_recording", params={}))
        try:
            proc.start()
            assert ready.wait(10.0)
            _wait_for(
                lambda: not proc.is_alive(),
                "logger to stop",
                lambda: pub.publish(TOPIC_SESSION, stop),
            )
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()
        names = {p.name for p in (tmp_path / "behavior").iterdir()}
        assert "s_haptic.msgpack" in names
        assert not [n for n in names if "haptic" in n and n.endswith((".bin", ".json"))]

    def test_empty_segment_leaves_empty_file(self, tmp_path: Path) -> None:
        from hapticore.core.messages import TOPIC_SESSION, SessionControl, serialize

        (tmp_path / "behavior").mkdir()
        proc, ready, ctx, pub, _ = _make_real_logger(tmp_path, "empty")
        stop = serialize(SessionControl(timestamp=0.0, action="stop_recording", params={}))
        try:
            proc.start()
            assert ready.wait(10.0)
            _wait_for(
                lambda: not proc.is_alive(),
                "logger to stop",
                lambda: pub.publish(TOPIC_SESSION, stop),
            )
        finally:
            proc.request_shutdown()
            proc.join(5.0)
            if proc.is_alive():
                proc.terminate()
            pub.close()
            ctx.term()
        haptic_path = tmp_path / "behavior" / "s_haptic.msgpack"
        assert haptic_path.exists()
        assert haptic_path.read_bytes() == b""
