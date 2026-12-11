"""Unit tests for ParamsPanel, using a real TaskController on mocks."""

from __future__ import annotations

import os
import random
from collections.abc import Iterator
from typing import Any

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication  # noqa: E402

from hapticore.audio.mock import MockAudio  # noqa: E402
from hapticore.control.params_panel import ParamsPanel, format_value  # noqa: E402
from hapticore.display.mock import MockDisplay  # noqa: E402
from hapticore.haptic.mock import MockHapticInterface  # noqa: E402
from hapticore.sync.mock import MockSync  # noqa: E402
from hapticore.tasks.center_out import CenterOutTask  # noqa: E402
from hapticore.tasks.controller import TaskController  # noqa: E402
from hapticore.tasks.trial_manager import TrialManager  # noqa: E402

_UNIFORM = {"type": "uniform", "low": 0.3, "high": 0.7}


class _StubPublisher:
    def publish(self, topic: str, payload: bytes) -> None:
        pass


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def _make_controller(params: dict[str, Any] | None = None) -> TaskController:
    controller = TaskController(
        task=CenterOutTask(),
        haptic=MockHapticInterface(),
        display=MockDisplay(),
        sync=MockSync(),
        audio=MockAudio(),
        event_publisher=_StubPublisher(),  # type: ignore[arg-type]
        trial_manager=TrialManager(
            conditions=[{"target_id": i} for i in range(4)],
            block_size=4,
            num_blocks=1,
            randomization="sequential",
        ),
        params=params,
        poll_rate_hz=1000.0,
        param_rng=random.Random(1),
    )
    controller.setup()
    return controller


@pytest.fixture()
def controller() -> Iterator[TaskController]:
    ctrl = _make_controller({"hold_time": _UNIFORM})
    yield ctrl
    ctrl.teardown()


@pytest.fixture()
def panel(qapp: QApplication, controller: TaskController) -> Iterator[ParamsPanel]:
    p = ParamsPanel()
    p.set_controller(controller)
    yield p
    p.set_controller(None)


def _type(panel: ParamsPanel, name: str, text: str) -> None:
    editor = panel._rows[name].editor
    assert editor is not None
    editor.setText(text)
    editor.textEdited.emit(text)  # setText alone is not a user edit


def _editor_text(panel: ParamsPanel, name: str) -> str:
    editor = panel._rows[name].editor
    assert editor is not None
    return editor.text()


class TestRows:
    def test_one_row_per_param_in_params_order(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        assert list(panel._rows) == list(controller.task.PARAMS)

    def test_non_editable_rows_have_no_editor(self, panel: ParamsPanel) -> None:
        for name in ("num_targets", "target_distance"):
            row = panel._rows[name]
            assert row.editor is None
            assert row.restore is None
        for name in ("target_radius", "reward_ms", "reach_timeout", "hold_time"):
            assert panel._rows[name].editor is not None

    def test_only_randomizable_rows_show_trial_value(self, panel: ParamsPanel) -> None:
        assert panel._rows["hold_time"].trial is not None
        assert panel._rows["target_radius"].trial is None

    def test_trial_value_hidden_until_first_trial(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        trial = panel._rows["hold_time"].trial
        assert trial is not None
        assert trial.text() == "–"
        assert controller.start_first_trial()
        panel._refresh()
        assert trial.text() == repr(controller.task.params["hold_time"])

    def test_unbound_shows_placeholder_and_no_rows(
        self, qapp: QApplication, controller: TaskController,
    ) -> None:
        p = ParamsPanel()
        assert not p._placeholder.isHidden()
        assert not p._apply_btn.isEnabled()
        p.set_controller(controller)
        assert p._placeholder.isHidden()
        p.set_controller(None)
        assert p._rows == {}
        assert not p._placeholder.isHidden()


class TestFormatting:
    @pytest.mark.parametrize("value", [0.015, 0.001, 1e-05, 0.1 + 0.2, 2.0, 1.5e20])
    def test_float_text_round_trips(self, value: float) -> None:
        assert float(format_value(value)) == value

    def test_display_and_round_trip_of_0_015(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        assert _editor_text(panel, "target_radius") == "0.015"
        assert panel._rows["target_radius"].configured.text() == "0.015"
        panel._on_apply()  # nothing changed
        _type(panel, "target_radius", "0.015")
        panel._on_apply()
        assert controller.pending_params == {}  # equal to configured

    def test_distribution_text_parses_back(self, panel: ParamsPanel) -> None:
        assert _editor_text(panel, "hold_time") == "{type: uniform, low: 0.3, high: 0.7}"


class TestApply:
    def test_apply_queues_scalar_change(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        assert controller.pending_params == {"target_radius": 0.02}
        assert panel._rows["target_radius"].status.text() == "pending: 0.02"
        assert not panel._rows["target_radius"].changed

    def test_apply_queues_distribution(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "hold_time", "{type: uniform, low: 0.2, high: 0.4}")
        panel._on_apply()
        assert controller.pending_params == {
            "hold_time": {"type": "uniform", "low": 0.2, "high": 0.4},
        }

    def test_apply_submits_only_changed_rows_in_one_batch(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150")
        panel._on_apply()
        assert controller.pending_params == {"reward_ms": 150}
        # reward_ms's editor is back at its configured value; resubmitting it
        # would withdraw the pending value, so a second Apply must skip it.
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        assert controller.pending_params == {"reward_ms": 150, "target_radius": 0.02}

    def test_controller_error_shown_on_row_and_nothing_queued(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150")
        _type(panel, "target_radius", "5.0")  # above max
        panel._on_apply()
        assert controller.pending_params == {}
        assert "target_radius" in panel._rows["target_radius"].status.text()
        assert panel._rows["reward_ms"].status.text() == ""

    def test_parse_error_shown_on_row_and_nothing_queued(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150")
        _type(panel, "target_radius", "abc")
        panel._on_apply()
        assert controller.pending_params == {}
        assert "abc" in panel._rows["target_radius"].status.text()

    def test_int_param_rejects_float_text(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150.5")
        panel._on_apply()
        assert controller.pending_params == {}
        assert panel._rows["reward_ms"].status.text() != ""

    def test_error_clears_when_row_edited_again(self, panel: ParamsPanel) -> None:
        _type(panel, "target_radius", "5.0")
        panel._on_apply()
        _type(panel, "target_radius", "0.02")
        assert panel._rows["target_radius"].status.text() == ""

    def test_nan_text_is_rejected_by_controller(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "nan")
        panel._on_apply()
        assert controller.pending_params == {}
        assert panel._rows["target_radius"].status.text() != ""

    def test_applying_configured_text_withdraws_pending(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        _type(panel, "target_radius", "0.015")
        panel._on_apply()
        assert controller.pending_params == {}
        assert panel._rows["target_radius"].status.text() == ""


class TestRevertAndRestore:
    def test_revert_resets_changed_rows(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        _type(panel, "reward_ms", "abc")
        panel._on_apply()  # leaves a parse error on reward_ms
        panel._on_revert()
        assert _editor_text(panel, "target_radius") == "0.015"
        assert _editor_text(panel, "reward_ms") == "100"
        assert panel._rows["reward_ms"].status.text() == ""
        assert controller.pending_params == {}

    def test_revert_leaves_queued_values(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        _type(panel, "reward_ms", "150")
        panel._on_revert()
        assert controller.pending_params == {"target_radius": 0.02}

    def test_restore_stages_setup_value_and_apply_submits_it(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        assert controller.start_first_trial()  # 0.02 takes effect
        assert controller.configured_params["target_radius"] == 0.02
        panel._refresh()
        restore = panel._rows["target_radius"].restore
        assert restore is not None
        restore.click()
        assert _editor_text(panel, "target_radius") == "0.015"
        assert controller.pending_params == {}  # staged, not submitted
        panel._on_apply()
        assert controller.pending_params == {"target_radius": 0.015}

    def test_restore_distribution_uses_setup_value(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        controller.request_param_updates({"hold_time": 0.5})
        assert controller.start_first_trial()
        panel._refresh()
        assert _editor_text(panel, "hold_time") == "0.5"
        restore = panel._rows["hold_time"].restore
        assert restore is not None
        restore.click()
        assert _editor_text(panel, "hold_time") == "{type: uniform, low: 0.3, high: 0.7}"
        panel._on_apply()
        assert controller.pending_params == {"hold_time": _UNIFORM}


class TestRefresh:
    def test_refresh_leaves_changed_row_alone(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.0")
        controller.request_param_updates({"reward_ms": 150})
        panel._refresh()
        assert _editor_text(panel, "target_radius") == "0.0"
        assert panel._rows["reward_ms"].status.text() == "pending: 150"

    def test_refresh_updates_unchanged_rows_after_apply_takes_effect(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        controller.request_param_updates({"reward_ms": 150})
        assert controller.start_first_trial()
        panel._refresh()
        assert panel._rows["reward_ms"].configured.text() == "150"
        assert _editor_text(panel, "reward_ms") == "150"
        assert panel._rows["reward_ms"].status.text() == ""

    def test_refresh_does_not_rebuild_rows(self, panel: ParamsPanel) -> None:
        before = {name: id(row.status) for name, row in panel._rows.items()}
        panel._refresh()
        assert before == {name: id(row.status) for name, row in panel._rows.items()}

    def test_refresh_keeps_error_on_changed_row(self, panel: ParamsPanel) -> None:
        _type(panel, "target_radius", "5.0")
        panel._on_apply()
        panel._refresh()
        assert panel._rows["target_radius"].status.text() != ""

    def test_timer_runs_only_while_bound(
        self, qapp: QApplication, controller: TaskController,
    ) -> None:
        p = ParamsPanel()
        assert not p._timer.isActive()
        p.set_controller(controller)
        assert p._timer.isActive()
        p.set_controller(None)
        assert not p._timer.isActive()
