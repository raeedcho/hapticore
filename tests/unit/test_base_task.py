"""Tests for BaseTask and ParamSpec."""

from __future__ import annotations

import re
from typing import Any

import pytest

from hapticore.tasks.base import BaseTask, ParamSpec


class SimpleTestTask(BaseTask):
    """Minimal concrete subclass for testing."""

    PARAMS = {
        "hold_time": ParamSpec(type=float, default=0.5, unit="s"),
        "timeout": ParamSpec(type=float, default=2.0, unit="s"),
    }
    STATES = ["iti", "active", "done"]
    STATE_CODES = {"iti": 1, "active": 2, "done": 3}
    TRANSITIONS = [
        {"trigger": "start", "source": "iti", "dest": "active"},
        {"trigger": "finish", "source": "active", "dest": "done"},
    ]
    INITIAL_STATE = "iti"


class TestParamSpec:
    def test_creation_all_fields(self) -> None:
        spec = ParamSpec(
            type=float,
            default=0.5,
            description="Hold duration",
            unit="s",
            min=0.0,
            max=5.0,
        )
        assert spec.type is float
        assert spec.default == 0.5
        assert spec.description == "Hold duration"
        assert spec.unit == "s"
        assert spec.min == 0.0
        assert spec.max == 5.0

    def test_creation_minimal(self) -> None:
        spec = ParamSpec(type=int, default=8)
        assert spec.type is int
        assert spec.default == 8
        assert spec.description == ""
        assert spec.unit == ""
        assert spec.min is None
        assert spec.max is None

    def test_randomizable_defaults_false(self) -> None:
        assert ParamSpec(type=float, default=0.5).randomizable is False

    @pytest.mark.parametrize("typ", [int, float])
    def test_randomizable_numeric_with_bounds(self, typ: type) -> None:
        spec = ParamSpec(type=typ, default=1, min=0, max=5, randomizable=True)
        assert spec.randomizable is True

    @pytest.mark.parametrize("typ", [bool, str])
    def test_randomizable_rejects_non_numeric_type(self, typ: type) -> None:
        with pytest.raises(ValueError, match="int or float"):
            ParamSpec(type=typ, default=typ(), min=0, max=1, randomizable=True)

    @pytest.mark.parametrize(
        "bounds", [{}, {"min": 0.0}, {"max": 1.0}]
    )
    def test_randomizable_requires_min_and_max(self, bounds: dict[str, float]) -> None:
        with pytest.raises(ValueError, match="min and max"):
            ParamSpec(type=float, default=0.5, randomizable=True, **bounds)

    def test_non_randomizable_needs_no_bounds(self) -> None:
        ParamSpec(type=str, default="a")
        ParamSpec(type=bool, default=False)

    def test_frozen(self) -> None:
        spec = ParamSpec(type=float, default=0.5)
        try:
            spec.default = 1.0  # type: ignore[misc]
            raise AssertionError("Should raise FrozenInstanceError")
        except AttributeError:
            pass


class TestBaseTask:
    def test_concrete_subclass_instantiation(self) -> None:
        task = SimpleTestTask()
        assert task.INITIAL_STATE == "iti"
        assert len(task.STATES) == 3
        assert len(task.TRANSITIONS) == 2
        assert len(task.PARAMS) == 2

    def test_distance_3d(self) -> None:
        d = BaseTask.distance([0.0, 0.0, 0.0], [3.0, 4.0, 0.0])
        assert abs(d - 5.0) < 1e-9

    def test_distance_identical_points(self) -> None:
        d = BaseTask.distance([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])
        assert d == 0.0

    def test_distance_known_3d(self) -> None:
        d = BaseTask.distance([1.0, 2.0, 3.0], [4.0, 6.0, 3.0])
        assert abs(d - 5.0) < 1e-9

    def test_new_command_id_format(self) -> None:
        task = SimpleTestTask()
        cid = task.new_command_id()
        assert len(cid) == 12
        assert re.match(r"^[0-9a-f]{12}$", cid)

    def test_new_command_id_unique(self) -> None:
        task = SimpleTestTask()
        id1 = task.new_command_id()
        id2 = task.new_command_id()
        assert id1 != id2

    def test_missing_class_attributes(self) -> None:
        """Accessing required attributes on an incomplete subclass raises."""

        class IncompleteTask(BaseTask):
            pass

        task = IncompleteTask()
        try:
            _ = task.PARAMS
            raise AssertionError("Should raise AttributeError")
        except AttributeError:
            pass

    def test_default_check_triggers_noop(self) -> None:
        task = SimpleTestTask()
        # Should not raise
        task.check_triggers(None)

    def test_default_on_trial_start(self) -> None:
        task = SimpleTestTask()
        task.current_condition = {}
        task.on_trial_start({"target_id": 3})
        assert task.current_condition == {"target_id": 3}

    def test_default_on_trial_end_noop(self) -> None:
        task = SimpleTestTask()
        # Should not raise
        task.on_trial_end("success")

    def test_default_cleanup_noop(self) -> None:
        task = SimpleTestTask()
        # Should not raise
        task.cleanup()


class _RecordingBus:
    """Event bus that keeps the deserialized messages published on it."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    def publish(self, topic: bytes, payload: bytes) -> None:
        import msgpack

        self.messages.append(msgpack.unpackb(payload, raw=False))


class _RejectingHaptic:
    """Haptic interface whose server rejects every command."""

    def __init__(self, response: Any) -> None:
        self._response = response

    def send_command(self, cmd: Any) -> Any:
        self._response.command_id = cmd.command_id
        return self._response


class TestFieldCommandLogging:
    """set_field() publishes one FieldCommand per call (RC.4)."""

    def _task(self, haptic: Any) -> tuple[SimpleTestTask, _RecordingBus]:
        task = SimpleTestTask()
        task.haptic = haptic
        task.event_bus = _RecordingBus()
        task.trial_number = 7
        return task, task.event_bus

    def test_one_command_per_call_with_spec_as_sent(self) -> None:
        from hapticore.haptic.mock import MockHapticInterface

        haptic = MockHapticInterface()
        task, bus = self._task(haptic)
        task.background_fields = [{"type": "channel", "params": {"axes": [1]}}]
        task.set_field("spring_damper", {"stiffness": 200.0})
        task.set_field("null", {})

        sent = [c.params for c in haptic._command_log if c.method == "set_force_field"]
        msgs = [m for m in bus.messages if m["__msg_type__"] == "FieldCommand"]
        assert len(msgs) == 2
        assert [m["field"] for m in msgs] == sent
        assert msgs[0]["field"]["type"] == "composite"
        assert msgs[0]["trial_number"] == 7
        assert msgs[0]["success"] is True
        assert msgs[0]["no_reply"] is False
        assert msgs[0]["error"] is None

    def test_rejection_is_recorded(self) -> None:
        from hapticore.core.messages import CommandResponse

        haptic = _RejectingHaptic(CommandResponse(
            command_id="", success=False, result={}, error="stiffness too high",
        ))
        task, bus = self._task(haptic)
        task.set_field("spring_damper", {"stiffness": 9999.0})

        (msg,) = bus.messages
        assert msg["success"] is False
        assert msg["no_reply"] is False
        assert msg["error"] == "stiffness too high"
        assert msg["field"] == {"type": "spring_damper", "params": {"stiffness": 9999.0}}

    def test_timeout_is_recorded(self) -> None:
        from hapticore.core.messages import CommandResponse

        haptic = _RejectingHaptic(CommandResponse(
            command_id="", success=False, result={}, error="timeout", no_reply=True,
        ))
        task, bus = self._task(haptic)
        task.set_field("null", {})

        (msg,) = bus.messages
        assert msg["success"] is False
        assert msg["no_reply"] is True
        assert msg["error"] == "timeout"

    def test_timestamp_read_after_response_returns(self) -> None:
        import time

        from hapticore.core.messages import CommandResponse

        stamps: list[float] = []

        class Slow:
            def send_command(self, cmd: Any) -> Any:
                time.sleep(0.01)
                stamps.append(time.monotonic())
                return CommandResponse(command_id=cmd.command_id, success=True, result={})

        task, bus = self._task(Slow())
        task.set_field("null", {})
        assert bus.messages[0]["timestamp"] >= stamps[0]


class TestBackgroundFields:
    """Tests for BaseTask.background_fields and set_field."""

    def _make_task_with_haptic(self) -> tuple[SimpleTestTask, Any]:
        """Return (task, mock_haptic) with task wired into a minimal setup."""
        from hapticore.haptic.mock import MockHapticInterface

        task = SimpleTestTask()
        haptic = MockHapticInterface()
        task.haptic = haptic
        task.event_bus = _RecordingBus()
        task.trial_number = 0
        task.params = {"hold_time": 0.5, "timeout": 2.0}
        return task, haptic

    def test_background_fields_default_empty(self) -> None:
        task = SimpleTestTask()
        assert task.background_fields == []

    def test_background_fields_setter(self) -> None:
        task = SimpleTestTask()
        channel = {"type": "channel", "params": {"axes": [1, 2], "center": [0, 0, 0]}}
        task.background_fields = [channel]
        assert task.background_fields == [channel]

    def test_background_fields_setter_copies_list(self) -> None:
        """Setter stores a copy so mutations to the original don't affect stored value."""
        task = SimpleTestTask()
        fields = [{"type": "null", "params": {}}]
        task.background_fields = fields
        fields.clear()
        assert len(task.background_fields) == 1

    def test_set_field_no_background_sends_direct(self) -> None:
        """With empty background_fields, set_field sends the primary field directly."""
        task, haptic = self._make_task_with_haptic()
        task.background_fields = []
        task.set_field("null", {})

        cmds = [c for c in haptic._command_log if c.method == "set_force_field"]
        assert len(cmds) == 1
        assert cmds[0].params == {"type": "null", "params": {}}

    def test_set_field_with_background_wraps_in_composite(self) -> None:
        """With background_fields, set_field wraps primary in composite."""
        task, haptic = self._make_task_with_haptic()
        channel = {
            "type": "channel",
            "params": {"axes": [1, 2], "center": [0, 0, 0]},
        }
        task.background_fields = [channel]
        task.set_field("null", {})

        cmds = [c for c in haptic._command_log if c.method == "set_force_field"]
        assert len(cmds) == 1
        params = cmds[0].params
        assert params["type"] == "composite"
        fields = params["params"]["fields"]
        assert len(fields) == 2
        assert fields[0] == channel
        assert fields[1] == {"type": "null", "params": {}}

    def test_set_field_composite_preserves_primary_params(self) -> None:
        """Primary field params pass through correctly in composite wrapper."""
        task, haptic = self._make_task_with_haptic()
        task.background_fields = [{"type": "channel", "params": {}}]
        task.set_field("spring_damper", {"center": [0.1, 0, 0], "stiffness": 200.0})

        cmds = [c for c in haptic._command_log if c.method == "set_force_field"]
        fields = cmds[-1].params["params"]["fields"]
        primary = next(f for f in fields if f["type"] == "spring_damper")
        assert primary["params"]["stiffness"] == 200.0
        assert primary["params"]["center"] == [0.1, 0, 0]

    def test_set_field_multiple_background_fields(self) -> None:
        """All background fields appear in the composite alongside primary."""
        task, haptic = self._make_task_with_haptic()
        task.background_fields = [
            {"type": "channel", "params": {}},
            {"type": "workspace_limit", "params": {}},
        ]
        task.set_field("null", {})

        cmds = [c for c in haptic._command_log if c.method == "set_force_field"]
        fields = cmds[-1].params["params"]["fields"]
        types = [f["type"] for f in fields]
        assert "channel" in types
        assert "workspace_limit" in types
        assert "null" in types
        assert len(types) == 3
