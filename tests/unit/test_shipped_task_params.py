"""Editable parameters and server-matching bounds of the shipped tasks (ADR-021)."""

from __future__ import annotations

import math

import pytest

from hapticore.tasks.base import BaseTask
from hapticore.tasks.center_out import CenterOutTask
from hapticore.tasks.cup_task import CupTask
from hapticore.tasks.template_task import TemplateTask

_COMMON = {"iti_duration", "reward_ms", "reach_timeout"}


@pytest.mark.parametrize(
    ("task_cls", "expected"),
    [
        (
            CenterOutTask,
            _COMMON | {
                "center_radius", "target_radius", "center_hold_duration",
                "delay_duration", "target_hold_duration", "error_timeout",
                "catch_trial",
            },
        ),
        (
            CupTask,
            _COMMON | {
                "hold_time",
                "preview_duration", "spill_timeout", "target_half_width",
                "spill_threshold",
            },
        ),
    ],
)
def test_editable_parameters(task_cls: type[BaseTask], expected: set[str]) -> None:
    editable = {n for n, spec in task_cls.PARAMS.items() if spec.editable}
    assert editable == expected


def test_cup_task_bounds_match_server_checks() -> None:
    params = CupTask.PARAMS
    assert params["coupling_stiffness"].min == 1.0
    for name in ("ball_mass", "cup_mass", "pendulum_length"):
        assert params[name].min == 0.001
    assert params["angular_damping"].min == 0.0
    assert (params["spill_threshold"].min, params["spill_threshold"].max) == (
        0.05, math.pi / 2,
    )
    for name in ("coupling_stiffness", "ball_mass", "cup_mass"):
        assert not params[name].editable


def test_center_out_channel_bounds_match_server_checks() -> None:
    params = CenterOutTask.PARAMS
    assert (params["channel_stiffness"].min, params["channel_stiffness"].max) == (0.0, 3000.0)
    assert (params["channel_damping"].min, params["channel_damping"].max) == (0.0, 100.0)
    for name in ("channel_stiffness", "channel_damping"):
        assert not params[name].editable


@pytest.mark.parametrize("task_cls", [CenterOutTask, CupTask, TemplateTask])
def test_shipped_state_codes_pass_controller_validation(task_cls: type) -> None:
    from hapticore.tasks.controller import TaskController

    controller = TaskController.__new__(TaskController)
    controller.task = task_cls()
    controller._validate_state_codes()
