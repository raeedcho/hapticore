"""Parameters panel for the Hapticore Control Center.

Lists every task parameter. The experimenter stages edits to the editable
ones and submits them as one batch with Apply; the controller validates the
batch and applies it at the next trial (ADR-021). Nothing here validates
values itself: parsing turns text into a Python value, and
``TaskController.request_param_updates()`` decides whether it is acceptable.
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
    QVBoxLayout,
    QWidget,
)

from hapticore.tasks.base import ParamSpec
from hapticore.tasks.controller import ParamUpdateError, TaskController

logger = logging.getLogger(__name__)

_REFRESH_INTERVAL_MS = 250  # a few hertz

_ERROR_STYLE = "color: #B00020;"
_PENDING_STYLE = "color: #B36B00;"


def format_value(value: Any) -> str:
    """Text for a parameter value that parses back to the same value.

    Floats use ``repr`` (shortest round-trip form); distributions use a YAML
    flow mapping, the form ``parse_text`` accepts. Never rounds.
    """
    if isinstance(value, dict):
        text = yaml.safe_dump(value, default_flow_style=True, sort_keys=False)
        return text.strip().removesuffix("...").strip()
    if isinstance(value, float):
        return repr(value)
    return str(value)


def parse_text(text: str, spec: ParamSpec) -> Any:
    """Parse editor text into a parameter value.

    Scalars use ``int()`` or ``float()`` according to the parameter's type.
    Randomizable parameters also accept a YAML flow mapping, parsed with
    ``yaml.safe_load`` as config files are. Raises ``ValueError`` with a
    message suitable for display on the row.
    """
    text = text.strip()
    if not text:
        raise ValueError("enter a value")
    if spec.randomizable and text.startswith("{"):
        try:
            loaded = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"invalid YAML mapping: {exc}") from exc
        if not isinstance(loaded, dict):
            raise ValueError("expected a mapping like {type: uniform, low: 0.3, high: 0.7}")
        return loaded
    kind = spec.type
    try:
        return kind(text)
    except ValueError:
        what = "an integer" if kind is int else "a number"
        if spec.randomizable:
            what += " or a {type: ...} mapping"
        raise ValueError(f"expected {what}, got {text!r}") from None


@dataclasses.dataclass
class _Row:
    spec: ParamSpec
    configured: QLabel
    status: QLabel
    editor: QLineEdit | None = None
    restore_btn: QPushButton | None = None
    draw: QLabel | None = None
    widgets: list[QWidget] = dataclasses.field(default_factory=list)
    # True once the user typed in, or restored, this row since the last
    # Apply or Revert. Refresh never touches a changed row.
    changed: bool = False


class ParamsPanel(QWidget):
    """Shows every task parameter and stages mid-session edits."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._controller: TaskController | None = None
        self._rows: dict[str, _Row] = {}

        layout = QVBoxLayout(self)
        self._placeholder = QLabel("Start a session to enable parameters.")
        layout.addWidget(self._placeholder)

        self._grid_host = QWidget()
        self._grid = QGridLayout(self._grid_host)
        self._grid.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._grid_host)

        btn_row = QHBoxLayout()
        self._apply_btn = QPushButton("Apply")
        self._revert_btn = QPushButton("Revert")
        btn_row.addWidget(self._apply_btn)
        btn_row.addWidget(self._revert_btn)
        btn_row.addStretch()
        layout.addLayout(btn_row)
        self._apply_btn.clicked.connect(self.apply)
        self._revert_btn.clicked.connect(self.revert)

        self._message = QLabel("")
        layout.addWidget(self._message)

        self._timer = QTimer(self)
        self._timer.setInterval(_REFRESH_INTERVAL_MS)
        self._timer.timeout.connect(self.refresh)

        self._set_bound_ui(False)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_controller(self, controller: TaskController | None) -> None:
        """Bind or unbind the active task controller.

        Builds one row per parameter, in ``PARAMS`` order, once per session.
        """
        self._timer.stop()
        self._clear_rows()
        self._controller = controller
        self._message.setText("")
        if controller is None:
            self._set_bound_ui(False)
            return
        self._build_rows(controller)
        self._set_bound_ui(True)
        self.refresh()
        self._timer.start()

    def apply(self) -> None:
        """Submit every changed row in one ``request_param_updates()`` call."""
        controller = self._controller
        if controller is None:
            return
        self._message.setText("")
        changed = {n: r for n, r in self._rows.items() if r.changed}
        if not changed:
            return
        for row in self._rows.values():
            self._set_error(row, None)

        updates: dict[str, Any] = {}
        parse_errors: dict[str, str] = {}
        for name, row in changed.items():
            assert row.editor is not None
            try:
                updates[name] = parse_text(row.editor.text(), row.spec)
            except ValueError as exc:
                parse_errors[name] = str(exc)
        if parse_errors:
            self._show_errors(parse_errors)
            return
        try:
            controller.request_param_updates(updates)
        except ParamUpdateError as exc:
            self._show_errors(exc.errors)
            return

        for row in changed.values():
            row.changed = False
        self.refresh()
        self._message.setText(
            f"Queued {len(updates)} change(s); they take effect at the next trial."
        )

    def revert(self) -> None:
        """Reset every changed row to the configured value."""
        self._message.setText("")
        for row in self._rows.values():
            if row.changed:
                row.changed = False
                self._set_error(row, None)
        self.refresh()

    def refresh(self) -> None:
        """Update displayed text from the controller. Never rebuilds rows."""
        controller = self._controller
        if controller is None:
            return
        configured = controller.configured_params
        pending = controller.pending_params
        started = controller.task.trial_number >= 0
        for name, row in self._rows.items():
            current = configured[name]
            row.configured.setText(format_value(current))
            if row.draw is not None:
                row.draw.setText(
                    format_value(controller.task.params[name]) if started else "—"
                )
            if row.changed:
                continue
            if row.editor is not None:
                row.editor.setText(format_value(current))
            if name in pending:
                row.status.setStyleSheet(_PENDING_STYLE)
                row.status.setText(f"pending: {format_value(pending[name])}")
            else:
                row.status.setStyleSheet("")
                row.status.setText("")

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _set_bound_ui(self, bound: bool) -> None:
        self._placeholder.setVisible(not bound)
        self._grid_host.setVisible(bound)
        self._apply_btn.setEnabled(bound)
        self._revert_btn.setEnabled(bound)

    def _clear_rows(self) -> None:
        for row in self._rows.values():
            for widget in row.widgets:
                self._grid.removeWidget(widget)
                widget.deleteLater()
        self._rows = {}
        # Header labels are widgets in the grid too; drop whatever remains.
        while self._grid.count():
            item = self._grid.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()

    def _build_rows(self, controller: TaskController) -> None:
        headers = ["Parameter", "Configured", "This trial", "New value", "", "Status"]
        for col, text in enumerate(headers):
            label = QLabel(f"<b>{text}</b>" if text else "")
            self._grid.addWidget(label, 0, col)
        for index, (name, spec) in enumerate(controller.task.PARAMS.items(), start=1):
            title = f"{name} [{spec.unit}]" if spec.unit else name
            name_label = QLabel(title)
            name_label.setToolTip(spec.description)
            configured = QLabel("")
            status = QLabel("")
            row = _Row(spec=spec, configured=configured, status=status)
            row.widgets = [name_label, configured, status]
            self._grid.addWidget(name_label, index, 0)
            self._grid.addWidget(configured, index, 1)
            if spec.randomizable:
                row.draw = QLabel("—")
                row.widgets.append(row.draw)
                self._grid.addWidget(row.draw, index, 2)
            if spec.editable:
                editor = QLineEdit()
                restore = QPushButton("Restore")
                restore.setToolTip("Stage the value this session started with")
                editor.textEdited.connect(lambda _text, n=name: self._on_edited(n))
                restore.clicked.connect(lambda _checked=False, n=name: self._restore(n))
                row.editor = editor
                row.restore_btn = restore
                row.widgets.extend([editor, restore])
                self._grid.addWidget(editor, index, 3)
                self._grid.addWidget(restore, index, 4)
            self._grid.addWidget(status, index, 5)
            self._rows[name] = row

    def _on_edited(self, name: str) -> None:
        row = self._rows[name]
        row.changed = True
        self._set_error(row, None)

    def _restore(self, name: str) -> None:
        controller = self._controller
        row = self._rows[name]
        if controller is None or row.editor is None:
            return
        row.editor.setText(format_value(controller.setup_params[name]))
        row.changed = True
        self._set_error(row, None)

    def _set_error(self, row: _Row, message: str | None) -> None:
        if message is None:
            if row.status.styleSheet() == _ERROR_STYLE:
                row.status.setText("")
                row.status.setStyleSheet("")
            return
        row.status.setStyleSheet(_ERROR_STYLE)
        row.status.setText(message)

    def _show_errors(self, errors: dict[str, str]) -> None:
        for name, message in errors.items():
            row = self._rows.get(name)
            if row is not None:
                self._set_error(row, message)
        self._message.setText("Nothing was queued; fix the marked rows.")
