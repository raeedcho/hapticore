"""Delayed center-out reaching task.

The subject moves to a center target and holds. A peripheral target then
appears and the subject keeps holding through a variable delay. Hiding the
center target is the go cue. The subject reaches to the peripheral target and
holds there. A catch trial ends at the end of the delay with no go cue.

Every epoch has its own duration parameter. The only force is a planar
channel (stiff in z, free in x and y) set as a background field.

States:
    iti → move_to_center → center_hold → delay → go → moving → target_hold
    → success

    Catch trials: delay → catch_success.
    Failures: broke_delay, reach_timeout, broke_target_hold.

Event codes (module constants; gaps are intentional):
    10  move_to_center (once per trial)    11  center_hold (every entry)
    20  delay                              30  go
    31  moving                             40  target_hold
    50  success                            51  catch_success
    60  broke_delay                        61  reach_timeout
    62  broke_target_hold
"""

from __future__ import annotations

import math
from typing import Any

from hapticore.core.messages import HapticState
from hapticore.tasks.base import BaseTask, ParamSpec

CENTER_POSITION: tuple[float, float] = (0.0, 0.0)

CENTER_COLOR: list[float] = [1.0, 1.0, 0.0]
TARGET_COLOR: list[float] = [0.0, 1.0, 0.0]
FAILURE_COLOR: list[float] = [0.6, 0.0, 1.0]

CODE_MOVE_TO_CENTER = 10
CODE_CENTER_HOLD = 11
CODE_DELAY = 20
CODE_GO = 30
CODE_MOVING = 31
CODE_TARGET_HOLD = 40
CODE_SUCCESS = 50
CODE_CATCH_SUCCESS = 51
CODE_BROKE_DELAY = 60
CODE_REACH_TIMEOUT = 61
CODE_BROKE_TARGET_HOLD = 62

_CENTER_ID = "center_target"
_TARGET_ID = "peripheral_target"


class CenterOutTask(BaseTask):
    """Delayed center-out reaching task with catch trials."""

    PARAMS = {
        "center_radius": ParamSpec(
            type=float, default=0.012, unit="m", min=0.001, max=0.05,
            editable=True,
            description="Radius of the center acceptance window",
        ),
        "target_radius": ParamSpec(
            type=float, default=0.015, unit="m", min=0.001, max=0.05,
            editable=True,
            description="Radius of the peripheral target acceptance window",
        ),
        "center_hold_duration": ParamSpec(
            type=float, default=0.5, unit="s", min=0.0, max=10.0,
            randomizable=True,
            description="Required hold at the center before the target appears",
        ),
        "delay_duration": ParamSpec(
            type=float, default=0.5, unit="s", min=0.0, max=10.0,
            randomizable=True,
            description="Delay between target onset and the go cue",
        ),
        "reach_timeout": ParamSpec(
            type=float, default=2.0, unit="s", min=0.0, max=30.0,
            editable=True,
            description="Maximum time from the go cue to reaching the target",
        ),
        "target_hold_duration": ParamSpec(
            type=float, default=0.5, unit="s", min=0.0, max=10.0,
            randomizable=True,
            description="Required hold duration at the peripheral target",
        ),
        "iti_duration": ParamSpec(
            type=float, default=1.0, unit="s", min=0.0, max=30.0,
            randomizable=True,
            description="Inter-trial interval after a success",
        ),
        "error_timeout": ParamSpec(
            type=float, default=1.0, unit="s", min=0.0, max=30.0,
            randomizable=True,
            description="Penalty interval after a failed trial",
        ),
        "catch_trial": ParamSpec(
            type=int, default=0, min=0, max=1, randomizable=True,
            description="1 makes a catch trial: no go cue, rewarded at delay end",
        ),
        "channel_stiffness": ParamSpec(
            type=float, default=800.0, unit="N/m", min=0.0, max=3000.0,
            description="Stiffness of the z-axis channel constraint",
        ),
        "channel_damping": ParamSpec(
            type=float, default=15.0, unit="N·s/m", min=0.0, max=100.0,
            description="Damping of the z-axis channel constraint",
        ),
        "reward_ms": ParamSpec(
            type=int, default=100, min=1, max=1000, unit="ms", editable=True,
            description="Reward solenoid pulse duration",
        ),
    }

    STATES = [
        "iti",
        "move_to_center",
        "center_hold",
        "delay",
        "go",
        "moving",
        "target_hold",
        "success",
        "catch_success",
        "broke_delay",
        "reach_timeout",
        "broke_target_hold",
    ]

    _TERMINAL_STATES = [
        "success",
        "catch_success",
        "broke_delay",
        "reach_timeout",
        "broke_target_hold",
    ]

    TRANSITIONS = [
        {"trigger": "trial_begin", "source": "iti", "dest": "move_to_center"},
        {"trigger": "at_center", "source": "move_to_center", "dest": "center_hold"},
        {"trigger": "left_center_early", "source": "center_hold", "dest": "move_to_center"},
        {"trigger": "center_hold_done", "source": "center_hold", "dest": "delay"},
        {"trigger": "left_center_in_delay", "source": "delay", "dest": "broke_delay"},
        {"trigger": "delay_done", "source": "delay", "dest": "go"},
        {"trigger": "catch_delay_done", "source": "delay", "dest": "catch_success"},
        {"trigger": "left_center", "source": "go", "dest": "moving"},
        {"trigger": "time_expired", "source": ["go", "moving"], "dest": "reach_timeout"},
        {"trigger": "at_target", "source": "moving", "dest": "target_hold"},
        {"trigger": "left_target", "source": "target_hold", "dest": "broke_target_hold"},
        {"trigger": "target_hold_done", "source": "target_hold", "dest": "success"},
        {
            "trigger": "trial_end",
            "source": [
                "success", "catch_success", "broke_delay",
                "reach_timeout", "broke_target_hold",
            ],
            "dest": "iti",
        },
    ]

    INITIAL_STATE = "iti"

    # --- Lifecycle ---

    def on_trial_start(self, condition: dict[str, Any]) -> None:
        """Validate the condition and declare the planar channel."""
        super().on_trial_start(condition)
        tp = self.current_condition.get("target_position")
        if (
            not isinstance(tp, (list, tuple))
            or len(tp) != 2
            or not all(
                isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
                for v in tp
            )
        ):
            raise ValueError(
                "CenterOutTask condition needs 'target_position' as exactly two "
                f"finite numbers [x, y], got {tp!r}"
            )
        self.background_fields = [
            {
                "type": "channel",
                "params": {
                    "axes": [2],
                    "center": [0.0, 0.0, 0.0],
                    "stiffness": self.params["channel_stiffness"],
                    "damping": self.params["channel_damping"],
                },
            },
        ]
        self._trial_initialized = False
        self._shown: set[str] = set()

    # --- State callbacks ---

    def on_enter_move_to_center(self, event: Any = None) -> None:
        """Once per trial: reset the screen and field. Re-entries do nothing."""
        if self._trial_initialized:
            return
        self._trial_initialized = True
        self.set_field("null", {})
        self.display.clear()
        self._shown.clear()
        self.display.update_scene({"__cursor": {"visible": True}})
        self._show(_CENTER_ID, CENTER_POSITION, self.params["center_radius"], CENTER_COLOR)
        self.sync.send_event_code(CODE_MOVE_TO_CENTER)

    def on_enter_center_hold(self, event: Any = None) -> None:
        self.timer.set("center_hold_done", self.params["center_hold_duration"])
        self.sync.send_event_code(CODE_CENTER_HOLD)

    def on_enter_delay(self, event: Any = None) -> None:
        self._show(
            _TARGET_ID,
            self.current_condition["target_position"],
            self.params["target_radius"],
            TARGET_COLOR,
        )
        name = "catch_delay_done" if self.params["catch_trial"] == 1 else "delay_done"
        self.timer.set(name, self.params["delay_duration"])
        self.sync.send_event_code(CODE_DELAY)

    def on_enter_go(self, event: Any = None) -> None:
        """Go cue: hide the center target and start the reach timer."""
        self.display.hide_stimulus(_CENTER_ID)
        self._shown.discard(_CENTER_ID)
        self.timer.set("time_expired", self.params["reach_timeout"])
        self.sync.send_event_code(CODE_GO)

    def on_enter_moving(self, event: Any = None) -> None:
        self.sync.send_event_code(CODE_MOVING)

    def on_enter_target_hold(self, event: Any = None) -> None:
        self.timer.cancel("time_expired")
        self.timer.set("target_hold_done", self.params["target_hold_duration"])
        self.sync.send_event_code(CODE_TARGET_HOLD)

    def on_enter_success(self, event: Any = None) -> None:
        self._reward_terminal("success", CODE_SUCCESS)

    def on_enter_catch_success(self, event: Any = None) -> None:
        self._reward_terminal("catch_success", CODE_CATCH_SUCCESS)

    def on_enter_broke_delay(self, event: Any = None) -> None:
        self._failure_terminal("broke_delay", CODE_BROKE_DELAY)

    def on_enter_reach_timeout(self, event: Any = None) -> None:
        self._failure_terminal("reach_timeout", CODE_REACH_TIMEOUT)

    def on_enter_broke_target_hold(self, event: Any = None) -> None:
        self._failure_terminal("broke_target_hold", CODE_BROKE_TARGET_HOLD)

    # --- Continuous trigger checking ---

    def check_triggers(self, haptic_state: HapticState) -> None:
        """Fire position-based triggers. Distances are planar (x and y only)."""
        pos = haptic_state.position
        in_center = self._planar_distance(pos, CENTER_POSITION) < self.params["center_radius"]

        if self.state == "move_to_center":
            if in_center:
                self.trigger("at_center")
        elif self.state == "center_hold":
            if not in_center:
                self.timer.cancel("center_hold_done")
                self.trigger("left_center_early")
        elif self.state == "delay":
            if not in_center:
                self.trigger("left_center_in_delay")
        elif self.state == "go":
            if not in_center:
                self.trigger("left_center")
        elif self.state == "moving":
            if self._in_target(pos):
                self.trigger("at_target")
        elif self.state == "target_hold" and not self._in_target(pos):
            self.trigger("left_target")

    # --- Helpers ---

    @staticmethod
    def _planar_distance(pos: list[float], point: tuple[float, float]) -> float:
        return math.hypot(pos[0] - point[0], pos[1] - point[1])

    def _in_target(self, pos: list[float]) -> bool:
        target = self.current_condition["target_position"]
        return self._planar_distance(pos, (target[0], target[1])) < self.params["target_radius"]

    def _show(
        self, stim_id: str, position: Any, radius: float, color: list[float],
    ) -> None:
        stim = {
            "type": "circle",
            "position": [float(position[0]), float(position[1])],
            "radius": radius,
            "color": list(color),
        }
        self._shown.add(stim_id)
        self.display.show_stimulus(stim_id, stim)

    def _reward_terminal(self, outcome: str, code: int) -> None:
        self.timer.cancel_all()
        self.sync.deliver_reward(self.params["reward_ms"])
        self.audio.play_cue("click")
        self.display.clear()
        self._shown.clear()
        self.log_trial(outcome=outcome)
        self.timer.set("trial_end", self.params["iti_duration"])
        self.sync.send_event_code(code)

    def _failure_terminal(self, outcome: str, code: int) -> None:
        self.timer.cancel_all()
        # One update_scene recolors in place; re-showing would log extra onsets.
        scene: dict[str, Any] = {
            stim_id: {"color": list(FAILURE_COLOR)} for stim_id in self._shown
        }
        scene["__cursor"] = {"visible": False}
        self.display.update_scene(scene)
        self.log_trial(outcome=outcome)
        self.timer.set("trial_end", self.params["error_timeout"])
        self.sync.send_event_code(code)
