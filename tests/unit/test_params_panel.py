"""Unit tests for ParamsPanel, using a real TaskController on mocks."""

from __future__ import annotations

import os
import random
from collections.abc import Iterator
from typing import Any

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication, QLineEdit  # noqa: E402

from hapticore.audio.mock import MockAudio  # noqa: E402
from hapticore.control.distribution_editor import DistributionEditor  # noqa: E402
from hapticore.control.params_panel import (  # noqa: E402
    ParamsPanel,
    compact_value,
    format_value,
)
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
            conditions=[
                {"target_id": i, "target_position": [0.08, 0.0]} for i in range(4)
            ],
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
    ctrl = _make_controller({"center_hold_duration": _UNIFORM})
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
    assert isinstance(editor, QLineEdit)
    editor.setText(text)
    editor.textEdited.emit(text)  # setText alone is not a user edit


def _editor_text(panel: ParamsPanel, name: str) -> str:
    editor = panel._rows[name].editor
    assert isinstance(editor, QLineEdit)
    return editor.text()


def _dist_editor(panel: ParamsPanel, name: str) -> DistributionEditor:
    editor = panel._rows[name].editor
    assert isinstance(editor, DistributionEditor)
    return editor


def _type_field(panel: ParamsPanel, name: str, field: str, text: str) -> None:
    editor = _dist_editor(panel, name)
    edit = editor._fields[editor._current_type()][field]
    edit.setText(text)
    edit.textEdited.emit(text)


def _status(panel: ParamsPanel, name: str) -> str:
    return panel._rows[name].status.text()


class TestRows:
    def test_one_row_per_param_in_params_order(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        assert list(panel._rows) == list(controller.task.PARAMS)

    def test_non_editable_rows_have_no_editor(self, panel: ParamsPanel) -> None:
        for name in ("channel_stiffness", "channel_damping"):
            row = panel._rows[name]
            assert row.editor is None
            assert row.restore is None
        for name in ("target_radius", "reward_ms", "reach_timeout", "center_hold_duration"):
            assert panel._rows[name].editor is not None

    def test_randomizable_rows_put_checkbox_and_head_on_main_line(
        self, panel: ParamsPanel,
    ) -> None:
        grid = panel._grid

        def cell(widget: Any) -> tuple[int | None, int | None]:
            pos = grid.getItemPosition(grid.indexOf(widget))
            return pos[0], pos[1]

        headers = [grid.itemAtPosition(0, c).widget().text() for c in range(7)]  # type: ignore[union-attr]
        assert headers[2:5] == ["<b>This trial</b>", "<b>Random</b>", "<b>Edit</b>"]
        for name, row in panel._rows.items():
            if not row.spec.editable:
                assert row.editor is None, name
                continue
            main, col = cell(row.status)
            assert main is not None
            assert col == 6
            if row.spec.randomizable:
                editor = row.editor
                assert isinstance(editor, DistributionEditor)
                assert cell(editor.checkbox) == (main, 3)
                assert editor.checkbox.text() == ""
                assert cell(editor.head) == (main, 4)
                assert row.restore is not None
                assert cell(row.restore) == (main, 5)
                fields_row, fields_col = cell(editor.fields_line)
                assert (fields_row, fields_col) == (main + 1, 1)
            else:
                assert isinstance(row.editor, QLineEdit), name
                assert cell(row.editor) == (main, 4)
                assert row.restore is not None
                assert cell(row.restore) == (main, 5)


class TestFieldsLine:
    def test_starts_hidden_even_for_a_distribution(self, panel: ParamsPanel) -> None:
        editor = _dist_editor(panel, "center_hold_duration")
        assert editor.value() == _UNIFORM
        assert editor.fields_line.isHidden()
        assert not editor.fields_open

    def test_toggle_shows_and_hides_without_editing(self, panel: ParamsPanel) -> None:
        editor = _dist_editor(panel, "center_hold_duration")
        row = panel._rows["center_hold_duration"]
        editor._toggle.click()
        assert not editor.fields_line.isHidden()
        assert editor.fields_open
        editor._toggle.click()
        assert editor.fields_line.isHidden()
        assert not row.changed
        assert _status(panel, "center_hold_duration") == ""

    def test_checking_randomize_opens(self, panel: ParamsPanel) -> None:
        editor = _dist_editor(panel, "center_hold_duration")
        editor.set_value(0.5)
        assert not editor.checkbox.isChecked()
        assert editor.fields_line.isHidden()
        editor.checkbox.click()
        assert not editor.fields_line.isHidden()

    def test_picking_a_type_opens(self, panel: ParamsPanel) -> None:
        editor = _dist_editor(panel, "center_hold_duration")
        assert editor.fields_line.isHidden()
        editor._combo.setCurrentIndex(1)
        editor._combo.activated.emit(1)
        assert not editor.fields_line.isHidden()

    def test_restoring_a_distribution_opens(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        controller.request_param_updates({"center_hold_duration": 0.5})
        assert controller.start_first_trial()
        panel._refresh()
        editor = _dist_editor(panel, "center_hold_duration")
        assert editor.fields_line.isHidden()
        restore = panel._rows["center_hold_duration"].restore
        assert restore is not None
        restore.click()
        assert not editor.fields_line.isHidden()

    def test_error_opens(self, panel: ParamsPanel) -> None:
        _type_field(panel, "center_hold_duration", "high", "")
        _dist_editor(panel, "center_hold_duration").set_fields_open(False)
        panel._on_apply()
        assert panel._rows["center_hold_duration"].shown[0] == "error"
        assert not _dist_editor(panel, "center_hold_duration").fields_line.isHidden()

    def test_set_value_and_refresh_leave_open_state(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        editor = _dist_editor(panel, "center_hold_duration")
        editor.set_value(0.5)
        editor.set_value(_UNIFORM)
        assert editor.fields_line.isHidden()
        editor._toggle.click()
        controller.request_param_updates({"center_hold_duration": {**_UNIFORM, "high": 0.9}})
        panel._refresh()  # shows the new target in the unchanged row
        assert editor.value()["high"] == 0.9
        assert not editor.fields_line.isHidden()
        editor.set_value(_UNIFORM)
        assert not editor.fields_line.isHidden()

    def test_styles_reach_head_and_fields_line(self, panel: ParamsPanel) -> None:
        editor = _dist_editor(panel, "center_hold_duration")
        _type_field(panel, "center_hold_duration", "low", "0.2")
        assert "1a6fd1" in editor.head.styleSheet()
        assert "1a6fd1" in editor.fields_line.styleSheet()

    def test_only_randomizable_rows_show_trial_value(self, panel: ParamsPanel) -> None:
        assert panel._rows["center_hold_duration"].trial is not None
        assert panel._rows["target_radius"].trial is None

    def test_trial_value_hidden_until_first_trial(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        trial = panel._rows["center_hold_duration"].trial
        assert trial is not None
        assert trial.text() == "–"
        assert controller.start_first_trial()
        panel._refresh()
        drawn = controller.task.params["center_hold_duration"]
        assert trial.text() == format(drawn, ".3g")
        assert trial.toolTip() == repr(drawn)

    def test_trial_value_rounded_to_3_significant_figures(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        assert controller.start_first_trial()
        controller.task.params["center_hold_duration"] = 0.48173629481726
        panel._refresh()
        trial = panel._rows["center_hold_duration"].trial
        assert trial is not None
        assert trial.text() == "0.482"
        assert trial.toolTip() == "0.48173629481726"

    def test_long_current_text_is_elided_with_full_tooltip(
        self, qapp: QApplication,
    ) -> None:
        spec = {"type": "choice", "values": [0.11 * i for i in range(1, 13)]}
        ctrl = _make_controller({"center_hold_duration": spec})
        p = ParamsPanel()
        try:
            p.set_controller(ctrl)
            current = p._rows["center_hold_duration"].current
            assert current.text().endswith("…")
            assert current.text() != compact_value(spec)
            assert current.toolTip() == format_value(spec)
            assert "{type: choice" in current.toolTip()
        finally:
            p.set_controller(None)
            ctrl.teardown()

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

    @pytest.mark.parametrize(
        ("value", "text"),
        [
            ({"type": "uniform", "low": 0.3, "high": 0.7}, "0.3–0.7"),
            (
                {"type": "truncated_normal", "mean": 1.0, "std": 0.2, "low": 0.6, "high": 1.4},
                "1.0 ± 0.2, 0.6–1.4",
            ),
            (
                {"type": "truncated_exponential", "scale": 0.4, "low": 0.5, "high": 2.0},
                "scale 0.4, 0.5–2.0",
            ),
            ({"type": "choice", "values": [2, 4, 8]}, "{2, 4, 8}"),
            (
                {"type": "choice", "values": [2, 4], "weights": [1.0, 3.0]},
                "{2, 4} weighted",
            ),
            (0.015, "0.015"),
        ],
    )
    def test_compact_value(self, value: Any, text: str) -> None:
        assert compact_value(value) == text

    def test_display_and_round_trip_of_0_015(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        assert _editor_text(panel, "target_radius") == "0.015"
        assert panel._rows["target_radius"].current.text() == "0.015"
        panel._on_apply()  # nothing changed
        _type(panel, "target_radius", "0.015")
        panel._on_apply()
        assert controller.pending_params == {}  # equal to configured

    def test_distribution_row_shows_compact_current_and_full_tooltip(
        self, panel: ParamsPanel,
    ) -> None:
        row = panel._rows["center_hold_duration"]
        assert row.current.text() == "0.3–0.7"
        assert row.current.toolTip() == "{type: uniform, low: 0.3, high: 0.7}"
        assert _dist_editor(panel, "center_hold_duration").value() == _UNIFORM


class TestApply:
    def test_apply_queues_scalar_change_and_box_keeps_value(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        row = panel._rows["target_radius"]
        assert controller.pending_params == {"target_radius": 0.02}
        assert _status(panel, "target_radius") == "pending: 0.02"
        assert not row.changed
        assert _editor_text(panel, "target_radius") == "0.02"
        assert "ffe2a8" in row.editor.styleSheet()  # type: ignore[union-attr]
        assert "next trial" in row.status.toolTip()
        panel._refresh()
        assert _editor_text(panel, "target_radius") == "0.02"

    def test_pending_clears_at_trial_boundary_but_box_keeps_value(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        assert controller.start_first_trial()
        panel._refresh()
        row = panel._rows["target_radius"]
        assert controller.pending_params == {}
        assert _status(panel, "target_radius") == ""
        assert row.editor.styleSheet() == ""  # type: ignore[union-attr]
        assert _editor_text(panel, "target_radius") == "0.02"
        assert row.current.text() == "0.02"

    def test_second_apply_with_no_edits_queues_nothing(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        pending = controller.pending_params
        panel._on_apply()
        assert controller.pending_params == pending
        assert _status(panel, "target_radius") == "pending: 0.02"
        assert _editor_text(panel, "target_radius") == "0.02"

    def test_staged_pending_and_error_rows_look_different(
        self, panel: ParamsPanel,
    ) -> None:
        _type(panel, "reward_ms", "150")
        panel._on_apply()
        _type(panel, "target_radius", "0.02")  # staged
        _type(panel, "reach_timeout", "99.0")  # above max
        panel._on_apply()  # controller rejects the whole batch
        _type(panel, "target_radius", "0.03")  # staged again after the failed batch
        statuses = {
            name: (panel._rows[name].shown[0], _status(panel, name))
            for name in ("reward_ms", "target_radius", "reach_timeout")
        }
        assert statuses["target_radius"] == ("staged", "not applied")
        assert statuses["reach_timeout"][0] == "error"
        assert statuses["reach_timeout"][1] not in ("", "not applied")
        assert statuses["reward_ms"] == ("pending", "pending: 150")
        styles = {
            name: panel._rows[name].editor.styleSheet()  # type: ignore[union-attr]
            for name in ("target_radius", "reach_timeout")
        }
        assert styles["target_radius"] != styles["reach_timeout"]
        assert all(styles.values())

    def test_staged_row_with_pending_value_shows_it(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        _type(panel, "target_radius", "0.03")
        assert _status(panel, "target_radius") == "not applied (pending: 0.02)"
        row = panel._rows["target_radius"]
        assert row.shown[0] == "staged"
        assert "1a6fd1" in row.editor.styleSheet()  # type: ignore[union-attr]
        assert row.status.toolTip() == (
            "Your edit isn't applied yet. "
            "Until you apply it, the pending value takes effect at the next trial."
        )
        panel._on_revert()
        assert _status(panel, "target_radius") == "pending: 0.02"

    def test_apply_queues_randomizable_spec_from_fields(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type_field(panel, "center_hold_duration", "low", "0.2")
        _type_field(panel, "center_hold_duration", "high", "0.4")
        panel._on_apply()
        assert controller.pending_params == {
            "center_hold_duration": {"type": "uniform", "low": 0.2, "high": 0.4},
        }
        assert _status(panel, "center_hold_duration") == "pending: 0.2–0.4"

    def test_apply_submits_only_changed_rows_in_one_batch(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        calls: list[dict[str, Any]] = []
        original = controller.request_param_updates

        def spy(updates: Any) -> None:
            calls.append(dict(updates))
            original(updates)

        controller.request_param_updates = spy  # type: ignore[method-assign]
        _type(panel, "reward_ms", "150")
        panel._on_apply()
        _type(panel, "target_radius", "0.02")
        _type(panel, "reach_timeout", "3.0")
        panel._on_apply()
        assert calls == [
            {"reward_ms": 150},
            {"target_radius": 0.02, "reach_timeout": 3.0},
        ]
        assert controller.pending_params == {
            "reward_ms": 150, "target_radius": 0.02, "reach_timeout": 3.0,
        }

    def test_controller_error_shown_on_row_and_nothing_queued(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150")
        _type(panel, "target_radius", "5.0")  # above max
        panel._on_apply()
        assert controller.pending_params == {}
        assert "target_radius" in _status(panel, "target_radius")
        assert _status(panel, "reward_ms") == "not applied"

    def test_parse_error_shown_on_row_and_nothing_queued(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150")
        _type(panel, "target_radius", "abc")
        panel._on_apply()
        assert controller.pending_params == {}
        assert "abc" in _status(panel, "target_radius")

    def test_blank_required_field_is_parse_error_naming_field(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type_field(panel, "center_hold_duration", "high", "")
        panel._on_apply()
        assert controller.pending_params == {}
        assert "high" in _status(panel, "center_hold_duration")
        assert panel._rows["center_hold_duration"].shown[0] == "error"

    def test_bad_number_in_field_is_parse_error_naming_field(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150")
        _type_field(panel, "center_hold_duration", "low", "abc")
        panel._on_apply()
        assert controller.pending_params == {}
        assert "low" in _status(panel, "center_hold_duration")

    def test_low_not_below_high_shows_one_line_controller_message(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type_field(panel, "center_hold_duration", "low", "0.7")
        _type_field(panel, "center_hold_duration", "high", "0.3")
        panel._on_apply()
        assert controller.pending_params == {}
        text = _status(panel, "center_hold_duration")
        assert "\n" not in text
        assert "low must be less than high" in text
        assert "errors.pydantic.dev" not in text

    def test_int_param_rejects_float_text(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "reward_ms", "150.5")
        panel._on_apply()
        assert controller.pending_params == {}
        assert _status(panel, "reward_ms") != "not applied"
        assert panel._rows["reward_ms"].shown[0] == "error"

    def test_error_clears_when_row_edited_again(self, panel: ParamsPanel) -> None:
        _type(panel, "target_radius", "5.0")
        panel._on_apply()
        _type(panel, "target_radius", "0.02")
        assert _status(panel, "target_radius") == "not applied"

    def test_nan_text_is_rejected_by_controller(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "nan")
        panel._on_apply()
        assert controller.pending_params == {}
        assert panel._rows["target_radius"].shown[0] == "error"

    def test_applying_current_text_withdraws_pending(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        _type(panel, "target_radius", "0.015")
        panel._on_apply()
        assert controller.pending_params == {}
        assert _status(panel, "target_radius") == ""
        assert _editor_text(panel, "target_radius") == "0.015"


class TestRevertAndRestore:
    def test_revert_resets_changed_rows_to_current(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        _type(panel, "reward_ms", "abc")
        panel._on_apply()  # leaves a parse error on reward_ms
        panel._on_revert()
        assert _editor_text(panel, "target_radius") == "0.015"
        assert _editor_text(panel, "reward_ms") == "100"
        assert _status(panel, "reward_ms") == ""
        assert controller.pending_params == {}

    def test_revert_restores_pending_value_when_one_exists(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.02")
        panel._on_apply()
        _type(panel, "target_radius", "0.03")
        panel._on_revert()
        assert _editor_text(panel, "target_radius") == "0.02"
        assert _status(panel, "target_radius") == "pending: 0.02"
        assert controller.pending_params == {"target_radius": 0.02}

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
        controller.request_param_updates({"center_hold_duration": 0.5})
        assert controller.start_first_trial()
        panel._refresh()
        editor = _dist_editor(panel, "center_hold_duration")
        assert editor.value() == 0.5
        restore = panel._rows["center_hold_duration"].restore
        assert restore is not None
        restore.click()
        assert editor.value() == _UNIFORM
        assert _status(panel, "center_hold_duration") == "not applied"
        panel._on_apply()
        assert controller.pending_params == {"center_hold_duration": _UNIFORM}


class TestRefresh:
    def test_refresh_leaves_changed_row_alone(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        _type(panel, "target_radius", "0.0")
        controller.request_param_updates({"reward_ms": 150})
        panel._refresh()
        assert _editor_text(panel, "target_radius") == "0.0"
        assert _status(panel, "reward_ms") == "pending: 150"
        assert _editor_text(panel, "reward_ms") == "150"  # unchanged row shows target

    def test_refresh_updates_unchanged_rows_after_apply_takes_effect(
        self, panel: ParamsPanel, controller: TaskController,
    ) -> None:
        controller.request_param_updates({"reward_ms": 150})
        assert controller.start_first_trial()
        panel._refresh()
        assert panel._rows["reward_ms"].current.text() == "150"
        assert _editor_text(panel, "reward_ms") == "150"
        assert _status(panel, "reward_ms") == ""

    def test_refresh_does_not_rebuild_rows(self, panel: ParamsPanel) -> None:
        before = {name: id(row.status) for name, row in panel._rows.items()}
        panel._refresh()
        assert before == {name: id(row.status) for name, row in panel._rows.items()}

    def test_refresh_keeps_error_on_changed_row(self, panel: ParamsPanel) -> None:
        _type(panel, "target_radius", "5.0")
        panel._on_apply()
        panel._refresh()
        assert panel._rows["target_radius"].shown[0] == "error"

    def test_refresh_does_not_rewrite_unchanged_editor_when_target_same(
        self, panel: ParamsPanel,
    ) -> None:
        editor = panel._rows["reward_ms"].editor
        assert isinstance(editor, QLineEdit)
        editor.setCursorPosition(1)
        before = editor.text()
        panel._refresh()
        assert editor.text() == before
        assert editor.cursorPosition() == 1

    def test_timer_runs_only_while_bound(
        self, qapp: QApplication, controller: TaskController,
    ) -> None:
        p = ParamsPanel()
        assert not p._timer.isActive()
        p.set_controller(controller)
        assert p._timer.isActive()
        p.set_controller(None)
        assert not p._timer.isActive()
