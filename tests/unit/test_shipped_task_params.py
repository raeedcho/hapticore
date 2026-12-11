"""Editable parameters and server-matching bounds of the shipped tasks (ADR-021)."""

from __future__ import annotations

import math

import pytest

from hapticore.tasks.center_out import CenterOutTask
from hapticore.tasks.cup_task import CupTask

_COMMON = {"hold_time", "iti_duration", "reward_ms", "reach_timeout"}


@pytest.mark.parametrize(
    ("task_cls", "expected"),
    [
        (CenterOutTask, _COMMON | {"target_radius"}),
        (
            CupTask,
            _COMMON | {
                "preview_duration", "spill_timeout", "target_half_width",
                "spill_threshold",
            },
        ),
    ],
)
def test_editable_parameters(task_cls: type, expected: set[str]) -> None:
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
