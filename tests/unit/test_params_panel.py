"""Unit tests for ParamsPanel (offscreen Qt, real TaskController on mocks)."""

from __future__ import annotations

import os
from typing import Any

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication  # noqa: E402

from hapticore.audio.mock import MockAudio  # noqa: E402
from hapticore.control.params_panel import ParamsPanel, format_value, parse_text  # noqa: E402
from hapticore.display.mock import MockDisplay  # noqa: E402
from hapticore.haptic.mock import MockHapticInterface  # noqa: E402
from hapticore.sync.mock import MockSync  # noqa: E402
from hapticore.tasks.base import BaseTask, ParamSpec  # noqa: E402
from hapticore.tasks.controller import TaskController  # noqa: E402
from hapticore.tasks.trial_manager import TrialManager  # noqa: E402


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


class _PanelTask(BaseTask):
    PARAMS = {
        "radius": ParamSpec(
            type=float, default=0.015, unit="m", min=0.001, max=0.05, editable=True,
        ),
        "hold_time": ParamSpec(
            type=float, default=0.5, unit="s", min=0.0, max=10.0, randomizable=True,
        ),
        "reward_ms": ParamSpec(type=int, default=100, min=1, max=1000, editable=True),
        "distance": ParamSpec(type=float, default=0.08, unit="m", min=0.0, max=1.0),
    }
    STATES = ["iti", "active"]
    TRANSITIONS = [{"trigger": "trial_begin", "source": "iti", "dest": "active"}]
    INITIAL_STATE = "iti"


class _Publisher:
    def publish(self, topic: str, payload: bytes) -> None:
        pass


@pytest.fixture()
def controller() -> TaskController:
    controller = TaskController(
        task=_PanelTask(),
        haptic=MockHapticInterface(),
        display=MockDisplay(),
        sync=MockSync(),
        audio=MockAudio(),
        event_publisher=_Publisher(),  # type: ignore[arg-type]
        trial_manager=TrialManager(
            conditions=[{"target_id": i} for i in range(3)],
            block_size=3,
            num_blocks=1,
            randomization="sequential",
        ),
    )
    controller.setup()
    return controller


@pytest.fixture()
def panel(qapp: QApplication, controller: TaskController) -> ParamsPanel:
    panel = ParamsPanel()
    panel.set_controller(controller)
    return panel


def _type(panel: ParamsPanel, name: str, text: str) -> None:
    editor = panel._rows[name].editor
    assert editor is not None
    editor.setText(text)
    editor.textEdited.emit(text)  # setText alone does not emit textEdited


class TestFormatting:
    def test_float_round_trips(self) -> None:
        assert format_value(0.015) == "0.015"
        spec = _PanelTask.PARAMS["radius"]
        assert parse_text(format_value(0.015), spec) == 0.015

    def test_distribution_round_trips(self) -> None:
        spec = _PanelTask.PARAMS["hold_time"]
        dist = {"type": "uniform", "low": 0.3, "high": 0.7}
        assert parse_text(format_value(dist), spec) == dist

    def test_small_float_round_trips(self) -> None:
        spec = _PanelTask.PARAMS["radius"]
        assert parse_text(format_value(1e-5), spec) == 1e-5

    def test_int_param_rejects_float_text(self) -> None:
        with pytest.raises(ValueError, match="integer"):
            parse_text("1.5", _PanelTask.PARAMS["reward_ms"])

    def test_mapping_rejected_on_non_randomizable(self) -> None:
        with pytest.raises(ValueError):
            parse_text("{type: uniform, low: 0.1, high: 0.2}", _PanelTask.PARAMS["radius"])


class TestRows:
    def test_one_row_per_param_in_order(self, panel: ParamsPanel) -> None:
        assert list(panel._rows) == ["radius", "hold_time", "reward_ms", "distance"]

    def test_displays_configured_value_exactly(self, panel: ParamsPanel) -> None:
        row = panel._rows["radius"]
        assert row.configured.text() == "0.015"
        assert row.editor is not None and row.editor.text() == "0.015"

    def test_non_editable_row_has_no_editor(self, panel: ParamsPanel) -> None:
        row = panel._rows["distance"]
        assert row.editor is None and row.restore_btn is None
        assert row.configured.text() == "0.08"

    def test_draw_shown_only_after_first_trial(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        row = panel._rows["hold_time"]
        assert row.draw is not None and row.draw.text() == "—"
        assert panel._rows["radius"].draw is None
        assert controller.start_first_trial()
        panel.refresh()
        assert row.draw.text() == format_value(controller.task.params["hold_time"])

    def test_unbind_removes_rows(self, panel: ParamsPanel) -> None:
        panel.set_controller(None)
        assert panel._rows == {}
        assert not panel._apply_btn.isEnabled()


class TestApply:
    def test_apply_queues_changed_rows_only(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.02")
        _type(panel, "reward_ms", "150")
        panel.apply()
        assert controller.pending_params == {"radius": 0.02, "reward_ms": 150}
        assert panel._rows["radius"].status.text() == "pending: 0.02"
        assert not panel._rows["radius"].changed

    def test_apply_distribution(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "hold_time", "{type: uniform, low: 0.3, high: 0.7}")
        panel.apply()
        assert controller.pending_params == {
            "hold_time": {"type": "uniform", "low": 0.3, "high": 0.7},
        }

    def test_controller_error_shown_on_row_and_nothing_queued(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.02")
        _type(panel, "reward_ms", "5000")
        panel.apply()
        assert controller.pending_params == {}
        assert "maximum" in panel._rows["reward_ms"].status.text()
        assert panel._rows["radius"].status.text() == ""
        assert panel._rows["radius"].changed and panel._rows["reward_ms"].changed

    def test_parse_error_shown_and_nothing_queued(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.02")
        _type(panel, "reward_ms", "abc")
        panel.apply()
        assert controller.pending_params == {}
        assert "integer" in panel._rows["reward_ms"].status.text()

    def test_applied_change_takes_effect_at_next_trial(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.02")
        panel.apply()
        assert controller.start_first_trial()
        panel.refresh()
        assert controller.task.params["radius"] == 0.02
        assert panel._rows["radius"].configured.text() == "0.02"
        assert panel._rows["radius"].status.text() == ""


class TestRevertRestoreRefresh:
    def test_revert_resets_changed_rows_to_configured(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.02")
        panel.apply()  # pending 0.02, configured still 0.015
        _type(panel, "radius", "0.03")
        _type(panel, "reward_ms", "abc")
        panel.apply()  # error on reward_ms
        panel.revert()
        assert panel._rows["radius"].editor.text() == "0.015"  # type: ignore[union-attr]
        assert panel._rows["reward_ms"].editor.text() == "100"  # type: ignore[union-attr]
        assert panel._rows["reward_ms"].status.text() == ""
        assert not any(r.changed for r in panel._rows.values())
        assert controller.pending_params == {"radius": 0.02}  # revert queues nothing

    def test_restore_stages_setup_value_and_apply_submits_it(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.02")
        panel.apply()
        assert controller.start_first_trial()
        controller.trial_manager.request_stop(after="trial")
        panel.refresh()
        assert controller.configured_params["radius"] == 0.02
        row = panel._rows["radius"]
        assert row.restore_btn is not None
        row.restore_btn.click()
        assert row.editor is not None and row.editor.text() == "0.015"
        assert row.changed
        assert controller.pending_params == {}  # staged, not submitted
        panel.apply()
        assert controller.pending_params == {"radius": 0.015}

    def test_refresh_leaves_changed_row_alone(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "radius", "0.0")
        panel.refresh()
        row = panel._rows["radius"]
        assert row.editor is not None and row.editor.text() == "0.0"
        assert row.changed
        editor_before = row.editor
        panel.refresh()
        assert panel._rows["radius"].editor is editor_before  # rows not rebuilt

    def test_refresh_updates_untouched_rows_from_controller(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        controller.request_param_updates({"reward_ms": 200})
        panel.refresh()
        assert panel._rows["reward_ms"].status.text() == "pending: 200"
        assert panel._rows["reward_ms"].editor.text() == "100"  # type: ignore[union-attr]

    def test_non_editable_value_cannot_be_submitted(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        panel.apply()  # nothing changed: no call, no error
        assert controller.pending_params == {}
        assert "distance" not in {n for n, r in panel._rows.items() if r.editor}
