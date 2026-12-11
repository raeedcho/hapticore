"""Unit tests for DistributionEditor."""

from __future__ import annotations

import os
import typing
from typing import Any

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtWidgets import QApplication  # noqa: E402

from hapticore.control.distribution_editor import (  # noqa: E402
    DISTRIBUTION_FIELDS,
    DISTRIBUTION_LABELS,
    DistributionEditor,
)
from hapticore.core import distributions  # noqa: E402
from hapticore.tasks.base import ParamSpec  # noqa: E402

_FLOAT = ParamSpec(type=float, default=0.5, min=0.0, max=10.0, randomizable=True)
_INT = ParamSpec(type=int, default=3, min=0, max=10, randomizable=True)


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


@pytest.fixture()
def editor(qapp: QApplication) -> DistributionEditor:
    return DistributionEditor(_FLOAT)


def _user_types(edit: Any, text: str) -> None:
    edit.setText(text)
    edit.textEdited.emit(text)


def _user_picks_type(editor: DistributionEditor, kind: str) -> None:
    index = editor._types.index(kind)
    editor._combo.setCurrentIndex(index)
    editor._combo.activated.emit(index)


def _distribution_classes() -> tuple[Any, ...]:
    union = typing.get_args(distributions.Distribution)[0]
    return typing.get_args(union)


class TestFieldTable:
    def test_table_matches_distribution_models(self) -> None:
        models = {cls.model_fields["type"].default: cls for cls in _distribution_classes()}
        assert set(DISTRIBUTION_FIELDS) == set(models)
        assert set(DISTRIBUTION_LABELS) == set(models)
        for kind, cls in models.items():
            assert set(DISTRIBUTION_FIELDS[kind]) == set(cls.model_fields) - {"type"}, kind


class TestRoundTrip:
    @pytest.mark.parametrize(
        "value",
        [
            {"type": "uniform", "low": 0.3, "high": 0.7},
            {"type": "truncated_normal", "mean": 1.0, "std": 0.2, "low": 0.6, "high": 1.4},
            {"type": "truncated_exponential", "scale": 0.4, "low": 0.5, "high": 2.0},
            {"type": "choice", "values": [0.1, 0.2, 0.5]},
            {"type": "choice", "values": [0.1, 0.2], "weights": [1.0, 3.0]},
            0.123456789,
        ],
    )
    def test_float_param_reads_back_exactly(
        self, editor: DistributionEditor, value: Any,
    ) -> None:
        editor.set_value(value)
        assert editor.value() == value

    def test_int_param_choice_and_scalar(self, qapp: QApplication) -> None:
        ed = DistributionEditor(_INT)
        spec = {"type": "choice", "values": [2, 4, 8], "weights": [1.0, 2.0, 3.0]}
        ed.set_value(spec)
        assert ed.value() == spec
        assert all(isinstance(v, int) for v in ed.value()["values"])
        ed.set_value(5)
        assert ed.value() == 5
        assert isinstance(ed.value(), int)

    def test_int_param_offers_only_choice(self, qapp: QApplication) -> None:
        ed = DistributionEditor(_INT)
        assert [ed._combo.itemData(i) for i in range(ed._combo.count())] == ["choice"]
        assert ed._types == ["choice"]

    def test_float_param_offers_every_type(self, editor: DistributionEditor) -> None:
        assert [editor._combo.itemData(i) for i in range(editor._combo.count())] == list(
            DISTRIBUTION_LABELS
        )

    def test_int_param_rejects_float_value_text(self, qapp: QApplication) -> None:
        ed = DistributionEditor(_INT)
        ed.set_value({"type": "choice", "values": [2, 4]})
        _user_types(ed._fields["choice"]["values"], "2, 4.5")
        with pytest.raises(ValueError, match="values"):
            ed.value()


class TestParsingErrors:
    def test_blank_required_field_names_field(self, editor: DistributionEditor) -> None:
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        _user_types(editor._fields["uniform"]["high"], "")
        with pytest.raises(ValueError, match="high"):
            editor.value()

    def test_bad_number_names_field(self, editor: DistributionEditor) -> None:
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        _user_types(editor._fields["uniform"]["low"], "abc")
        with pytest.raises(ValueError, match="low.*abc"):
            editor.value()

    def test_bad_weights_names_field(self, editor: DistributionEditor) -> None:
        editor.set_value({"type": "choice", "values": [1.0, 2.0]})
        _user_types(editor._fields["choice"]["weights"], "1, x")
        with pytest.raises(ValueError, match="weights"):
            editor.value()

    def test_blank_weights_means_none(self, editor: DistributionEditor) -> None:
        editor.set_value({"type": "choice", "values": [1.0, 2.0], "weights": [1.0, 1.0]})
        _user_types(editor._fields["choice"]["weights"], "  ")
        assert "weights" not in editor.value()

    def test_bad_scalar(self, editor: DistributionEditor) -> None:
        editor.set_value(1.0)
        _user_types(editor._number, "abc")
        with pytest.raises(ValueError, match="abc"):
            editor.value()


class TestPrefill:
    def test_switching_type_keeps_shared_fields_and_blanks_new(
        self, editor: DistributionEditor,
    ) -> None:
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        _user_picks_type(editor, "truncated_normal")
        fields = editor._fields["truncated_normal"]
        assert fields["low"].text() == "0.3"
        assert fields["high"].text() == "0.7"
        assert fields["mean"].text() == ""
        assert fields["std"].text() == ""

    def test_checking_randomize_starts_blank_with_first_type(
        self, editor: DistributionEditor,
    ) -> None:
        editor.set_value(0.5)
        editor._randomize.click()
        assert editor._current_type() == "uniform"
        assert all(e.text() == "" for e in editor._fields["uniform"].values())
        assert not editor._combo.isHidden()
        assert editor._number.isHidden()
        assert not editor.fields_line.isHidden()

    def test_unchecking_randomize_starts_blank_number(
        self, editor: DistributionEditor,
    ) -> None:
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        editor._randomize.click()
        assert not editor._randomize.isChecked()
        assert editor._number.text() == ""
        assert not editor._number.isHidden()
        assert editor._combo.isHidden()

    def test_set_value_fills_every_control(self, editor: DistributionEditor) -> None:
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        editor.set_value({"type": "truncated_exponential", "scale": 0.4, "low": 0.5, "high": 2.0})
        assert editor._current_type() == "truncated_exponential"
        assert editor._fields["uniform"]["low"].text() == ""  # stale text cleared


class TestLabels:
    def test_compact_labels_with_full_name_tooltips(self, editor: DistributionEditor) -> None:
        labels = [editor._combo.itemText(i) for i in range(editor._combo.count())]
        assert labels == ["Uniform", "Normal", "Exponential", "Choice"]
        tips = [editor._combo.itemData(i, 3) for i in range(editor._combo.count())]
        assert tips[1:3] == ["Truncated normal", "Truncated exponential"]


class TestSignals:
    def test_toggle_and_open_emit_nothing(self, editor: DistributionEditor) -> None:
        seen: list[int] = []
        editor.edited.connect(lambda: seen.append(1))
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        editor._toggle.click()
        editor._toggle.click()
        editor.set_fields_open(True)
        assert seen == []

    def test_set_value_emits_nothing(self, editor: DistributionEditor) -> None:
        seen: list[int] = []
        editor.edited.connect(lambda: seen.append(1))
        editor.set_value({"type": "choice", "values": [1.0, 2.0], "weights": [1.0, 1.0]})
        editor.set_value(0.5)
        editor.set_value({"type": "uniform", "low": 0.3, "high": 0.7})
        assert seen == []

    def test_user_edits_emit(self, editor: DistributionEditor) -> None:
        seen: list[int] = []
        editor.edited.connect(lambda: seen.append(1))
        editor.set_value(0.5)
        _user_types(editor._number, "0.6")
        editor._randomize.click()
        _user_picks_type(editor, "choice")
        _user_types(editor._fields["choice"]["values"], "1, 2")
        assert len(seen) == 4
