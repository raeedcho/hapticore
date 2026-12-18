"""Tests for the delayed center-out CenterOutTask.

Timing is controlled with a fake clock patched into the task's TimerManager,
so no test sleeps.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from typing import Any

import pytest
import zmq

import hapticore.tasks.timer as timer_module
from hapticore.audio.mock import MockAudio
from hapticore.core.messaging import EventPublisher, make_ipc_address
from hapticore.display.mock import MockDisplay
from hapticore.haptic.mock import MockHapticInterface
from hapticore.sync.mock import MockSync
from hapticore.tasks import center_out
from hapticore.tasks.center_out import CenterOutTask
from hapticore.tasks.controller import TaskController
from hapticore.tasks.trial_manager import TrialManager

TARGET = [0.08, 0.0]
CENTER = [0.0, 0.0, 0.0]
AT_TARGET = [0.08, 0.0, 0.0]
AWAY = [0.04, 0.0, 0.0]  # outside the center, outside the target


class _FakeTime:
    """Stand-in for the ``time`` module inside ``hapticore.tasks.timer``."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


class Rig:
    """A CenterOutTask wired to mock hardware, driven tick by tick."""

    def __init__(
        self,
        clock: _FakeTime,
        params: dict[str, Any],
        conditions: list[dict[str, Any]],
    ) -> None:
        self.clock = clock
        self.task = CenterOutTask()
        self.haptic = MockHapticInterface(initial_position=list(AWAY))
        self.display = MockDisplay()
        self.sync = MockSync()
        self.audio = MockAudio()
        self.ctx = zmq.Context()
        self.publisher = EventPublisher(self.ctx, make_ipc_address("co"))
        self.tm = TrialManager(
            conditions=conditions,
            block_size=len(conditions),
            num_blocks=1,
            randomization="sequential",
        )
        self.controller = TaskController(
            task=self.task,
            haptic=self.haptic,
            display=self.display,
            sync=self.sync,
            audio=self.audio,
            event_publisher=self.publisher,
            trial_manager=self.tm,
            params=params,
            poll_rate_hz=1000.0,
        )
        self.visited: list[str] = []
        original = self.controller._on_state_change

        def record(event: Any) -> None:
            self.visited.append(event.transition.dest)
            original(event)

        self.controller._on_state_change = record  # type: ignore[method-assign]
        self.controller.setup()

    def start(self) -> None:
        assert self.controller.start_first_trial()

    def at(self, position: list[float]) -> None:
        """Place the hand and run one controller tick."""
        self.haptic.set_position(list(position))
        self.controller.tick()

    def wait(self, seconds: float) -> None:
        """Advance the fake clock and run one controller tick."""
        self.clock.now += seconds
        self.controller.tick()

    def to_delay(self, hold: float) -> None:
        self.at(CENTER)
        assert self.task.state == "center_hold"
        self.wait(hold)
        assert self.task.state == "delay"

    def to_go(self, hold: float, delay: float) -> None:
        self.to_delay(hold)
        self.wait(delay)
        assert self.task.state == "go"

    def to_target_hold(self, hold: float, delay: float) -> None:
        self.to_go(hold, delay)
        self.at(AWAY)
        assert self.task.state == "moving"
        self.at(AT_TARGET)
        assert self.task.state == "target_hold"

    @property
    def outcomes(self) -> list[str]:
        return [e["outcome"] for e in self.tm.get_trial_log()]

    @property
    def rewards(self) -> list[Any]:
        return [a for n, a in self.sync._call_log if n == "deliver_reward"]

    def field_commands(self) -> list[Any]:
        return [c for c in self.haptic._command_log if c.method == "set_force_field"]

    def close(self) -> None:
        self.controller.teardown()
        self.publisher.close()
        self.ctx.term()


_FAST = {
    "center_hold_duration": 0.1,
    "delay_duration": 0.2,
    "target_hold_duration": 0.1,
    "reach_timeout": 1.0,
    "iti_duration": 0.3,
    "error_timeout": 0.7,
}


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> _FakeTime:
    fake = _FakeTime()
    monkeypatch.setattr(timer_module, "time", fake)
    return fake


@pytest.fixture()
def make_rig(clock: _FakeTime) -> Iterator[Any]:
    rigs: list[Rig] = []

    def factory(num_trials: int = 2, **overrides: Any) -> Rig:
        params = {**_FAST, **overrides}
        conditions = [
            {"target_id": i, "target_position": list(TARGET)} for i in range(num_trials)
        ]
        rig = Rig(clock, params, conditions)
        rigs.append(rig)
        rig.start()
        return rig

    yield factory
    for rig in rigs:
        rig.close()


def test_successful_trial(make_rig: Any) -> None:
    rig = make_rig(reward_ms=77)
    rig.to_target_hold(0.1, 0.2)
    rig.wait(0.1)
    assert rig.task.state == "success"
    assert rig.visited == [
        "move_to_center", "center_hold", "delay", "go", "moving",
        "target_hold", "success",
    ]
    assert rig.sync._event_codes == [10, 11, 20, 30, 31, 40, 50]
    assert rig.rewards == [77]
    assert rig.audio._play_log == ["click"]
    assert rig.outcomes == ["success"]
    # The ITI separates trials.
    rig.wait(0.29)
    assert rig.task.state == "success"
    rig.wait(0.02)
    assert rig.task.state == "move_to_center"
    assert rig.task.trial_number == 1


def test_display_sequence(make_rig: Any) -> None:
    rig = make_rig()
    log = rig.display._call_log
    assert log[0] == ("clear", None)
    assert ("update_scene", {"__cursor": {"visible": True}}) in log
    assert set(rig.display._visible_stimuli) == {"center_target"}
    rig.to_delay(0.1)
    assert set(rig.display._visible_stimuli) == {"center_target", "peripheral_target"}
    assert rig.display._visible_stimuli["peripheral_target"]["position"] == TARGET
    rig.wait(0.2)
    assert rig.task.state == "go"
    assert set(rig.display._visible_stimuli) == {"peripheral_target"}
    assert ("hide_stimulus", "center_target") in log


def test_leaving_center_during_center_hold_restarts(make_rig: Any) -> None:
    rig = make_rig()
    rig.at(CENTER)
    assert rig.task.state == "center_hold"
    rig.at(AWAY)
    assert rig.task.state == "move_to_center"
    assert rig.tm.get_trial_log() == []
    # The cancelled hold timer must not fire later.
    rig.wait(5.0)
    assert rig.task.state == "move_to_center"
    rig.at(CENTER)
    assert rig.task.state == "center_hold"
    assert rig.sync._event_codes == [10, 11, 10, 11]
    shown = [c for c in rig.display._call_log if c[0] == "show_stimulus"]
    assert len(shown) == 1
    assert rig.display._call_log.count(("clear", None)) == 1


def test_leaving_center_during_delay(make_rig: Any) -> None:
    rig = make_rig()
    rig.to_delay(0.1)
    rig.at(AWAY)
    assert rig.task.state == "broke_delay"
    assert rig.outcomes == ["broke_delay"]
    assert rig.sync._event_codes[-1] == 60
    assert rig.rewards == []
    failure = {"color": center_out.FAILURE_COLOR}
    assert rig.display._call_log[-1] == (
        "update_scene",
        {
            "center_target": failure,
            "peripheral_target": failure,
            "__cursor": {"visible": False},
        },
    )
    # Recoloring must not re-show (a second show would log as an onset).
    shown = [c for c in rig.display._call_log if c[0] == "show_stimulus"]
    assert [c[1]["stim_id"] for c in shown] == ["center_target", "peripheral_target"]
    # The penalty lasts error_timeout, not iti_duration.
    rig.wait(0.5)
    assert rig.task.state == "broke_delay"
    rig.wait(0.3)
    assert rig.task.state == "move_to_center"
    assert rig.task.trial_number == 1
    # The next trial start clears the penalty display.
    assert set(rig.display._visible_stimuli) == {"center_target"}
    assert rig.display._visible_stimuli["center_target"]["color"] == center_out.CENTER_COLOR


def test_reach_timer_starts_at_go_cue(make_rig: Any) -> None:
    rig = make_rig(delay_duration=3.0, reach_timeout=1.0)
    rig.to_go(0.1, 3.0)
    rig.at(AWAY)
    rig.at(AT_TARGET)
    assert rig.task.state == "target_hold"
    rig.wait(0.1)
    assert rig.task.state == "success"


def test_reach_timeout_hand_never_leaves_center(make_rig: Any) -> None:
    rig = make_rig()
    rig.to_go(0.1, 0.2)
    rig.wait(0.9)
    assert rig.task.state == "go"
    rig.wait(0.2)
    assert rig.task.state == "reach_timeout"
    assert rig.outcomes == ["reach_timeout"]
    assert rig.sync._event_codes[-1] == 61
    assert rig.rewards == []


def test_reach_timeout_hand_leaves_but_misses(make_rig: Any) -> None:
    rig = make_rig()
    rig.to_go(0.1, 0.2)
    rig.at(AWAY)
    assert rig.task.state == "moving"
    rig.wait(0.9)
    assert rig.task.state == "moving"
    rig.wait(0.2)
    assert rig.task.state == "reach_timeout"
    assert rig.outcomes == ["reach_timeout"]
    assert rig.sync._event_codes == [10, 11, 20, 30, 31, 61]
    # Center target was hidden at go, so only the peripheral target is recolored.
    assert rig.display._call_log[-1] == (
        "update_scene",
        {
            "peripheral_target": {"color": center_out.FAILURE_COLOR},
            "__cursor": {"visible": False},
        },
    )
    shown = [c for c in rig.display._call_log if c[0] == "show_stimulus"]
    assert [c[1]["stim_id"] for c in shown] == ["center_target", "peripheral_target"]


def test_reach_timer_cancelled_on_target_acquisition(make_rig: Any) -> None:
    rig = make_rig(target_hold_duration=5.0, reach_timeout=1.0)
    rig.to_target_hold(0.1, 0.2)
    rig.wait(2.0)
    assert rig.task.state == "target_hold"


def test_leaving_target_during_target_hold(make_rig: Any) -> None:
    rig = make_rig()
    rig.to_target_hold(0.1, 0.2)
    rig.at(AWAY)
    assert rig.task.state == "broke_target_hold"
    assert rig.outcomes == ["broke_target_hold"]
    assert rig.sync._event_codes == [10, 11, 20, 30, 31, 40, 62]
    assert rig.rewards == []
    # It never goes back to reaching, even on re-entering the target.
    rig.at(AT_TARGET)
    assert rig.task.state == "broke_target_hold"
    assert rig.sync._event_codes.count(30) == 1
    rig.wait(0.71)
    assert rig.task.state == "move_to_center"


@pytest.mark.parametrize(("center_hold", "target_hold"), [(0.2, 2.0), (2.0, 0.2)])
def test_holds_use_their_own_durations(
    make_rig: Any, center_hold: float, target_hold: float,
) -> None:
    rig = make_rig(
        center_hold_duration=center_hold,
        target_hold_duration=target_hold,
        reach_timeout=30.0,
    )
    rig.at(CENTER)
    rig.wait(center_hold - 0.05)
    assert rig.task.state == "center_hold"
    rig.wait(0.1)
    assert rig.task.state == "delay"
    rig.wait(0.2)
    rig.at(AWAY)
    rig.at(AT_TARGET)
    assert rig.task.state == "target_hold"
    rig.wait(target_hold - 0.05)
    assert rig.task.state == "target_hold"
    rig.wait(0.1)
    assert rig.task.state == "success"


def test_trial_end_into_iti_sends_code_1(make_rig: Any) -> None:
    rig = make_rig(num_trials=1)
    rig.to_target_hold(0.1, 0.2)
    rig.wait(0.1)
    assert rig.task.state == "success"
    assert rig.sync._event_codes[-1] == 50
    rig.wait(0.5)
    assert rig.task.state == "iti"
    assert rig.sync._event_codes == [10, 11, 20, 30, 31, 40, 50, 1]


def test_catch_trial(make_rig: Any) -> None:
    rig = make_rig(catch_trial=1, reward_ms=55)
    rig.to_delay(0.1)
    rig.wait(0.2)
    assert rig.task.state == "catch_success"
    assert rig.outcomes == ["catch_success"]
    assert rig.sync._event_codes == [10, 11, 20, 51]
    assert 30 not in rig.sync._event_codes
    assert rig.rewards == [55]
    assert rig.audio._play_log == ["click"]
    assert not any(c[0] == "hide_stimulus" for c in rig.display._call_log)
    rig.wait(0.31)
    assert rig.task.state == "move_to_center"


def test_target_window_is_planar(make_rig: Any) -> None:
    rig = make_rig(target_radius=0.015)
    rig.to_go(0.1, 0.2)
    rig.at(AWAY)
    rig.at([TARGET[0], TARGET[1], 0.05])
    assert rig.task.state == "target_hold"


def test_center_window_is_planar(make_rig: Any) -> None:
    rig = make_rig(center_radius=0.012)
    rig.at([0.0, 0.0, 0.05])
    assert rig.task.state == "center_hold"
    rig.wait(0.1)
    assert rig.task.state == "delay"
    rig.at([0.0, 0.0, -0.08])
    assert rig.task.state == "delay"


def test_only_channel_and_null_fields_are_sent(make_rig: Any) -> None:
    rig = make_rig(num_trials=2, channel_stiffness=500.0, channel_damping=10.0)
    rig.to_target_hold(0.1, 0.2)
    rig.wait(0.1)
    rig.wait(0.4)  # next trial starts
    cmds = rig.field_commands()
    assert len(cmds) == 2  # one per trial start, nothing during a trial
    for cmd in cmds:
        assert cmd.params["type"] == "composite"
        fields = cmd.params["params"]["fields"]
        assert fields == [
            {
                "type": "channel",
                "params": {
                    "axes": [2],
                    "center": [0.0, 0.0, 0.0],
                    "stiffness": 500.0,
                    "damping": 10.0,
                },
            },
            {"type": "null", "params": {}},
        ]


@pytest.mark.parametrize(
    "target_position",
    [None, [0.08, 0.0, 0.0], [0.08], [0.08, math.nan], [0.08, math.inf], ["a", 0.0]],
)
def test_bad_target_position_raises(make_rig: Any, target_position: Any) -> None:
    rig = make_rig()
    condition: dict[str, Any] = {"target_id": 0}
    if target_position is not None:
        condition["target_position"] = target_position
    with pytest.raises(ValueError, match="target_position"):
        rig.task.on_trial_start(condition)
