"""Parameters panel for the Hapticore Control Center (ADR-021).

Lists every task parameter. Editable ones get a text field; edits are staged
per row and submitted together by Apply through
``TaskController.request_param_updates()``, which validates the whole batch.
Accepted changes take effect at the next trial start.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

import yaml
from PyQt6.QtCore import QTimer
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

from hapticore.tasks.base import ParamSpec
from hapticore.tasks.controller import ParamUpdateError, TaskController

logger = logging.getLogger(__name__)

_REFRESH_INTERVAL_MS = 250  # a few hertz
_ERROR_STYLE = "color: #c00;"
_PENDING_STYLE = "color: #b36b00;"
_PLACEHOLDER = "Start a session to enable parameters."


def format_value(value: Any) -> str:
    """Text for a configured value that parses back to exactly that value."""
    if isinstance(value, dict):
        ordered = {"type": value["type"]} if "type" in value else {}
        ordered.update(value)  # "type" first, then the other keys in order
        return yaml.safe_dump(ordered, default_flow_style=True, sort_keys=False).strip()
    return repr(value) if isinstance(value, float) else str(value)


def parse_value(spec: ParamSpec, text: str) -> Any:
    """Parse editor text into a scalar or, if randomizable, a distribution mapping.

    Raises ``ValueError`` with a user-facing message. Never rounds or clamps;
    range and finiteness checks belong to the controller.
    """
    text = text.strip()
    if spec.randomizable and text.startswith("{"):
        try:
            value = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"invalid distribution: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError("a distribution must be a mapping like {type: uniform, ...}")
        return value
    parse = int if spec.type is int else float
    try:
        return parse(text)
    except ValueError:
        kind = "an integer" if spec.type is int else "a number"
        suffix = " or a {type: ...} distribution" if spec.randomizable else ""
        raise ValueError(f"expected {kind}{suffix}, got {text!r}") from None


@dataclasses.dataclass
class _Row:
    name: str
    spec: ParamSpec
    configured: QLabel
    status: QLabel
    trial: QLabel | None = None
    editor: QLineEdit | None = None
    restore: QToolButton | None = None
    changed: bool = False  # the user has edited or restored this row
    error: str = ""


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
            ["Parameter", "Configured", "This trial", "Edit", "", "Status"],
        ):
            header = QLabel(f"<b>{title}</b>" if title else "")
            self._grid.addWidget(header, 0, col)
        for i, (name, spec) in enumerate(controller.task.PARAMS.items(), start=1):
            label = f"{name} ({spec.unit})" if spec.unit else name
            name_label = QLabel(label)
            if spec.description:
                name_label.setToolTip(spec.description)
            row = _Row(name=name, spec=spec, configured=QLabel(), status=QLabel())
            row.status.setWordWrap(True)
            self._grid.addWidget(name_label, i, 0)
            self._grid.addWidget(row.configured, i, 1)
            if spec.randomizable:
                row.trial = QLabel()
                self._grid.addWidget(row.trial, i, 2)
            if spec.editable:
                row.editor = QLineEdit()
                row.editor.textEdited.connect(
                    lambda _text, r=row: self._on_edited(r),
                )
                row.restore = QToolButton()
                row.restore.setText("↺")
                row.restore.setToolTip("Stage the value this session started with")
                row.restore.clicked.connect(lambda _checked=False, r=row: self._restore(r))
                self._grid.addWidget(row.editor, i, 3)
                self._grid.addWidget(row.restore, i, 4)
            self._grid.addWidget(row.status, i, 5)
            self._rows[name] = row

    # ------------------------------------------------------------------
    # Refresh (text only; never rebuilds rows or touches changed rows)
    # ------------------------------------------------------------------

    def _refresh(self) -> None:
        controller = self._controller
        if controller is None:
            return
        configured = controller.configured_params
        pending = controller.pending_params
        trial_started = controller.task.trial_number >= 0
        for name, row in self._rows.items():
            text = format_value(configured[name])
            row.configured.setText(text)
            if row.trial is not None:
                row.trial.setText(
                    format_value(controller.task.params[name]) if trial_started else "–"
                )
            if row.editor is not None and not row.changed and row.editor.text() != text:
                row.editor.setText(text)
            self._show_status(row, pending)

    def _show_status(self, row: _Row, pending: dict[str, Any]) -> None:
        if row.error:
            row.status.setStyleSheet(_ERROR_STYLE)
            row.status.setText(row.error)
        elif row.name in pending:
            row.status.setStyleSheet(_PENDING_STYLE)
            row.status.setText(f"pending: {format_value(pending[row.name])}")
        else:
            row.status.setStyleSheet("")
            row.status.setText("")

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
        row.editor.setText(format_value(self._controller.setup_params[row.name]))
        self._on_edited(row)

    def _on_revert(self) -> None:
        if self._controller is None:
            return
        configured = self._controller.configured_params
        for name, row in self._rows.items():
            if not row.changed or row.editor is None:
                continue
            row.editor.setText(format_value(configured[name]))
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
            assert row.editor is not None
            try:
                updates[row.name] = parse_value(row.spec, row.editor.text())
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
        self._message.setText("Applied; changes take effect at the next trial.")
        self._refresh()
