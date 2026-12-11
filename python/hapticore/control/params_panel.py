"""Parameters panel for the Hapticore Control Center (ADR-021).

Lists every task parameter. Editable ones get an editor (a text box, or a
``DistributionEditor`` for randomizable ones); edits are staged per row and
submitted together by Apply through ``TaskController.request_param_updates()``,
which validates the whole batch. Accepted changes stay in their editors,
marked pending, and take effect at the next trial start.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import yaml
from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from hapticore.control.distribution_editor import DistributionEditor, parse_scalar
from hapticore.tasks.base import ParamSpec
from hapticore.tasks.controller import ParamUpdateError, TaskController

logger = logging.getLogger(__name__)

_REFRESH_INTERVAL_MS = 250  # a few hertz
_ERROR_STYLE = "color: #c00;"
_PENDING_STYLE = "color: #b36b00;"
_STAGED_EDITOR_STYLE = "QLineEdit, QComboBox { border: 2px solid #1a6fd1; }"
_PENDING_EDITOR_STYLE = "QLineEdit, QComboBox { background-color: #ffe2a8; }"
_ERROR_EDITOR_STYLE = "QLineEdit, QComboBox { border: 2px solid #c00; }"
_PENDING_TOOLTIP = (
    "Takes effect at the next trial. To cancel, enter the current value and apply."
)
_STAGED_TOOLTIP = (
    "Your edit isn't applied yet. "
    "Until you apply it, the pending value takes effect at the next trial."
)
_PLACEHOLDER = "Start a session to enable parameters."
_CURRENT_MAX_CHARS = 18  # the Current column's cap, in average character widths
_UNSET: Any = object()  # a row's editor has not been set from a target yet


def format_value(value: Any) -> str:
    """Text for a configured value that parses back to exactly that value."""
    if isinstance(value, dict):
        ordered = {"type": value["type"]} if "type" in value else {}
        ordered.update(value)  # "type" first, then the other keys in order
        return yaml.safe_dump(ordered, default_flow_style=True, sort_keys=False).strip()
    return repr(value) if isinstance(value, float) else str(value)


def compact_value(value: Any) -> str:
    """Short text for a scalar or distribution, numbers at full precision."""
    if not isinstance(value, dict):
        return format_value(value)
    n = format_value
    kind = value.get("type")
    if kind == "uniform":
        return f"{n(value['low'])}–{n(value['high'])}"
    if kind == "truncated_normal":
        return (
            f"{n(value['mean'])} ± {n(value['std'])}, "
            f"{n(value['low'])}–{n(value['high'])}"
        )
    if kind == "truncated_exponential":
        return (
            f"scale {n(value['scale'])}, "
            f"{n(value['low'])}–{n(value['high'])}"
        )
    if kind == "choice":
        text = "{" + ", ".join(n(v) for v in value["values"]) + "}"
        return text + (" weighted" if value.get("weights") else "")
    return format_value(value)


def parse_value(spec: ParamSpec, text: str) -> int | float:
    """Parse a plain editor's text into the parameter's scalar type.

    Raises ``ValueError`` with a user-facing message. Never rounds or clamps;
    range and finiteness checks belong to the controller.
    """
    return parse_scalar(spec.type, text)


@dataclasses.dataclass
class _Row:
    name: str
    spec: ParamSpec
    current: QLabel
    status: QLabel
    trial: QLabel | None = None
    editor: QLineEdit | DistributionEditor | None = None
    restore: QToolButton | None = None
    changed: bool = False  # the user has edited or restored this row
    error: str = ""
    target: Any = _UNSET  # the value the editor was last set to from the controller
    shown: tuple[str, str] = ("", "\0")  # (state, status text) last painted


class ParamsPanel(QWidget):
    """Shows every task parameter and stages mid-session edits to editable ones."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller: TaskController | None = None
        self._rows: dict[str, _Row] = {}

        layout = QVBoxLayout(self)
        self._placeholder = QLabel(_PLACEHOLDER)
        layout.addWidget(self._placeholder)
        # Rows scroll; the message and Apply/Revert below stay pinned.
        self._grid_host = QWidget()
        host_layout = QVBoxLayout(self._grid_host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        self._grid = QGridLayout()
        self._grid.setContentsMargins(0, 0, 0, 0)
        host_layout.addLayout(self._grid)
        host_layout.addStretch()
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setWidget(self._grid_host)
        layout.addWidget(self._scroll, 1)

        self._message = QLabel("")
        self._message.setWordWrap(True)
        layout.addWidget(self._message)

        btn_row = QHBoxLayout()
        self._apply_btn = QPushButton("Apply")
        self._revert_btn = QPushButton("Revert")
        btn_row.addWidget(self._apply_btn)
        btn_row.addWidget(self._revert_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)
        self._apply_btn.clicked.connect(self._on_apply)
        self._revert_btn.clicked.connect(self._on_revert)

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self._refresh)

        self._set_bound(False)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_controller(self, controller: TaskController | None) -> None:
        """Bind a set-up controller (builds the rows) or unbind with None."""
        self._timer.stop()
        self._clear_rows()
        self._controller = controller
        self._message.setText("")
        if controller is None:
            self._set_bound(False)
            return
        self._build_rows(controller)
        self._set_bound(True)
        self._refresh()
        self._timer.start()

    # ------------------------------------------------------------------
    # Row construction
    # ------------------------------------------------------------------

    def _set_bound(self, bound: bool) -> None:
        self._placeholder.setVisible(not bound)
        self._scroll.setVisible(bound)
        self._apply_btn.setEnabled(bound)
        self._revert_btn.setEnabled(bound)

    def _clear_rows(self) -> None:
        self._rows.clear()
        while (item := self._grid.takeAt(0)) is not None:
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _build_rows(self, controller: TaskController) -> None:
        for col, title in enumerate(
            ["Parameter", "Current", "This trial", "Random", "Edit", "", "Status"],
        ):
            header = QLabel(f"<b>{title}</b>" if title else "")
            self._grid.addWidget(header, 0, col)
        grid_row = 1
        for name, spec in controller.task.PARAMS.items():
            label = f"{name} ({spec.unit})" if spec.unit else name
            name_label = QLabel(label)
            if spec.description:
                name_label.setToolTip(spec.description)
            row = _Row(name=name, spec=spec, current=QLabel(), status=QLabel())
            row.status.setWordWrap(True)
            self._grid.addWidget(name_label, grid_row, 0)
            self._grid.addWidget(row.current, grid_row, 1)
            self._grid.addWidget(row.status, grid_row, 6)
            if spec.randomizable:
                row.trial = QLabel()
                self._grid.addWidget(row.trial, grid_row, 2)
            if spec.editable:
                row.restore = QToolButton()
                row.restore.setText("↺")
                row.restore.setToolTip("Stage the value this session started with")
                row.restore.clicked.connect(lambda _checked=False, r=row: self._restore(r))
                if spec.randomizable:
                    # Main line: checkbox, head, restore. The fields line sits
                    # below, starting under the Current column.
                    dist_editor = DistributionEditor(spec)
                    dist_editor.edited.connect(lambda r=row: self._on_edited(r))
                    row.editor = dist_editor
                    self._grid.addWidget(dist_editor.checkbox, grid_row, 3)
                    self._grid.addWidget(dist_editor.head, grid_row, 4)
                    self._grid.addWidget(row.restore, grid_row, 5)
                    self._grid.addWidget(dist_editor.fields_line, grid_row + 1, 1, 1, 6)
                else:
                    line_editor = QLineEdit()
                    line_editor.textEdited.connect(lambda _text, r=row: self._on_edited(r))
                    row.editor = line_editor
                    self._grid.addWidget(line_editor, grid_row, 4)
                    self._grid.addWidget(row.restore, grid_row, 5)
            grid_row += 2 if spec.randomizable and spec.editable else 1
            self._rows[name] = row

    # ------------------------------------------------------------------
    # Editor access
    # ------------------------------------------------------------------

    @staticmethod
    def _write_editor(row: _Row, value: Any) -> None:
        if isinstance(row.editor, DistributionEditor):
            row.editor.set_value(value)
        elif row.editor is not None:
            row.editor.setText(format_value(value))

    @staticmethod
    def _read_editor(row: _Row) -> Any:
        if isinstance(row.editor, DistributionEditor):
            return row.editor.value()
        assert row.editor is not None
        return parse_value(row.spec, row.editor.text())

    def _show_target(self, row: _Row, target: Any) -> None:
        """Put the controller's value in an unchanged row's editor."""
        self._write_editor(row, target)
        row.target = target

    # ------------------------------------------------------------------
    # Refresh (never rebuilds rows or touches changed rows)
    # ------------------------------------------------------------------

    def _refresh(self) -> None:
        controller = self._controller
        if controller is None:
            return
        configured = controller.configured_params
        pending = controller.pending_params
        trial_started = controller.task.trial_number >= 0
        for name, row in self._rows.items():
            value = configured[name]
            self._show_current(row, compact_value(value))
            row.current.setToolTip(format_value(value))
            if row.trial is not None:
                if trial_started:
                    drawn = controller.task.params[name]
                    row.trial.setText(
                        format(drawn, ".3g") if isinstance(drawn, float) else format_value(drawn)
                    )
                    row.trial.setToolTip(format_value(drawn))
                else:
                    row.trial.setText("–")
                    row.trial.setToolTip("")
            target = pending.get(name, value)
            if (
                row.editor is not None
                and not row.changed
                and (row.target is _UNSET or row.target != target)
            ):
                self._show_target(row, target)
            self._show_status(row, pending)

    @staticmethod
    def _show_current(row: _Row, text: str) -> None:
        """Set the Current label, elided to the column's width cap."""
        metrics = row.current.fontMetrics()
        width = metrics.averageCharWidth() * _CURRENT_MAX_CHARS
        row.current.setMaximumWidth(width)
        row.current.setText(
            metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
        )

    def _show_status(self, row: _Row, pending: dict[str, Any]) -> None:
        if row.error:
            state, text = "error", row.error
        elif row.changed:
            state, text = "staged", "not applied"
            if row.name in pending:
                text += f" (pending: {compact_value(pending[row.name])})"
        elif row.name in pending:
            state, text = "pending", f"pending: {compact_value(pending[row.name])}"
        else:
            state, text = "", ""
        if row.shown == (state, text):
            return
        row.shown = (state, text)
        row.status.setText(text)
        row.status.setStyleSheet(
            {"error": _ERROR_STYLE, "pending": _PENDING_STYLE}.get(state, "")
        )
        if state == "pending":
            row.status.setToolTip(
                f"{_PENDING_TOOLTIP}\n{format_value(pending[row.name])}"
            )
        elif state == "staged" and row.name in pending:
            row.status.setToolTip(_STAGED_TOOLTIP)
        else:
            row.status.setToolTip(text if state == "error" else "")
        style = {
            "staged": _STAGED_EDITOR_STYLE,
            "pending": _PENDING_EDITOR_STYLE,
            "error": _ERROR_EDITOR_STYLE,
        }.get(state, "")
        if isinstance(row.editor, DistributionEditor):
            row.editor.head.setStyleSheet(style)
            row.editor.fields_line.setStyleSheet(style)
            if state == "error":
                row.editor.set_fields_open(True)
        elif row.editor is not None:
            row.editor.setStyleSheet(style)

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def _on_edited(self, row: _Row) -> None:
        row.changed = True
        row.error = ""
        self._show_status(row, self._pending())

    def _pending(self) -> dict[str, Any]:
        return self._controller.pending_params if self._controller is not None else {}

    def _restore(self, row: _Row) -> None:
        if self._controller is None or row.editor is None:
            return
        value = self._controller.setup_params[row.name]
        self._write_editor(row, value)
        if isinstance(row.editor, DistributionEditor) and isinstance(value, dict):
            row.editor.set_fields_open(True)
        self._on_edited(row)

    def _on_revert(self) -> None:
        if self._controller is None:
            return
        configured = self._controller.configured_params
        pending = self._controller.pending_params
        for name, row in self._rows.items():
            if not row.changed or row.editor is None:
                continue
            self._show_target(row, pending.get(name, configured[name]))
            row.changed = False
            row.error = ""
        self._message.setText("")
        self._refresh()

    def _on_apply(self) -> None:
        controller = self._controller
        if controller is None:
            return
        changed = [r for r in self._rows.values() if r.changed and r.editor is not None]
        updates: dict[str, Any] = {}
        parse_failed = False
        for row in changed:
            try:
                updates[row.name] = self._read_editor(row)
                row.error = ""
            except ValueError as exc:
                row.error = str(exc)
                parse_failed = True
        if parse_failed:
            self._message.setText("Nothing applied: fix the marked parameters.")
            self._refresh()
            return
        if not updates:
            self._message.setText("No changes to apply.")
            return
        try:
            controller.request_param_updates(updates)
        except ParamUpdateError as exc:
            for row in changed:
                row.error = exc.errors.get(row.name, "")
            self._message.setText("Nothing applied: fix the marked parameters.")
            self._refresh()
            return
        for row in changed:
            row.changed = False
            row.error = ""
            row.target = _UNSET  # refresh re-shows the (normalized) target
        self._message.setText("Applied; changes take effect at the next trial.")
        self._refresh()
