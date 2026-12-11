"""Structured editor for a randomizable parameter (ADR-018, ADR-021).

A Randomize checkbox switches between a plain number box and a distribution
editor: a type dropdown plus one box per field of that type. The editor never
invents numbers; new fields start blank.

``edited`` fires only for user edits. The editor connects to ``clicked``,
``activated`` and ``textEdited``, never to ``toggled``,
``currentIndexChanged`` or ``textChanged``, because those also fire when
``set_value()`` changes controls in code.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from hapticore.tasks.base import ParamSpec

# Dropdown labels, in dropdown order.
DISTRIBUTION_LABELS: dict[str, str] = {
    "uniform": "Uniform",
    "truncated_normal": "Truncated normal",
    "truncated_exponential": "Truncated exponential",
    "choice": "Choice",
}

# The fields each type takes. A test keeps this in step with core/distributions.py.
DISTRIBUTION_FIELDS: dict[str, tuple[str, ...]] = {
    "uniform": ("low", "high"),
    "truncated_normal": ("mean", "std", "low", "high"),
    "truncated_exponential": ("scale", "low", "high"),
    "choice": ("values", "weights"),
}

# Fields that may be left blank.
OPTIONAL_FIELDS = frozenset({"weights"})

# Which fields share a line, top to bottom.
_LINES: dict[str, tuple[tuple[str, ...], ...]] = {
    "uniform": (("low", "high"),),
    "truncated_normal": (("mean", "std"), ("low", "high")),
    "truncated_exponential": (("scale",), ("low", "high")),
    "choice": (("values",), ("weights",)),
}

_INT_TYPES = ("choice",)  # ADR-018: int parameters take only choice


def format_number(value: int | float) -> str:
    """Text for a number that parses back to exactly that number."""
    return repr(value) if isinstance(value, float) else str(value)


def parse_scalar(kind: type, text: str) -> int | float:
    """Parse a number box; raises ``ValueError`` with a user-facing message."""
    try:
        return int(text.strip()) if kind is int else float(text.strip())
    except ValueError:
        noun = "an integer" if kind is int else "a number"
        raise ValueError(f"expected {noun}, got {text.strip()!r}") from None


def _parse_field(field: str, kind: type, text: str) -> Any:
    text = text.strip()
    if not text:
        if field in OPTIONAL_FIELDS:
            return None
        raise ValueError(f"{field} is required")
    if field in ("values", "weights"):
        convert: Callable[[str], int | float] = int if field == "values" and kind is int else float
        noun = "integers" if convert is int else "numbers"
        items: list[int | float] = []
        for part in text.split(","):
            try:
                items.append(convert(part.strip()))
            except ValueError:
                raise ValueError(
                    f"{field}: expected comma-separated {noun}, got {part.strip()!r}"
                ) from None
        return items
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"{field}: expected a number, got {text!r}") from None


class DistributionEditor(QWidget):
    """Number box, or distribution type and fields, for one randomizable parameter."""

    edited = pyqtSignal()

    def __init__(self, spec: ParamSpec, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind: type = spec.type
        self._types = list(_INT_TYPES) if spec.type is int else list(DISTRIBUTION_LABELS)
        self._range = f"[{spec.min}, {spec.max}]"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        top = QHBoxLayout()
        self._randomize = QCheckBox("Randomize")
        self._number = QLineEdit()
        self._combo = QComboBox()
        for name in self._types:
            self._combo.addItem(DISTRIBUTION_LABELS[name], name)
        top.addWidget(self._randomize)
        top.addWidget(self._number)
        top.addWidget(self._combo)
        top.addStretch()
        layout.addLayout(top)

        self._pages = QStackedWidget()
        self._fields: dict[str, dict[str, QLineEdit]] = {}
        for name in self._types:
            self._pages.addWidget(self._build_page(name))
        layout.addWidget(self._pages)

        self._randomize.clicked.connect(self._on_randomize_clicked)
        self._combo.activated.connect(self._on_type_activated)
        self._number.textEdited.connect(self._on_text_edited)
        self._show_mode(False)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def set_value(self, value: Any) -> None:
        """Show a scalar or a distribution mapping. Never emits ``edited``."""
        self._clear_fields()
        if isinstance(value, dict):
            kind = value["type"]
            if kind not in self._types:
                raise ValueError(f"'{kind}' distributions are not offered for this parameter")
            self._number.setText("")
            self._randomize.setChecked(True)
            self._select_type(kind)
            edits = self._fields[kind]
            for field in DISTRIBUTION_FIELDS[kind]:
                item = value.get(field)
                if item is None:
                    continue
                if isinstance(item, (list, tuple)):
                    edits[field].setText(", ".join(format_number(v) for v in item))
                else:
                    edits[field].setText(format_number(item))
            self._show_mode(True)
        else:
            self._randomize.setChecked(False)
            self._select_type(self._types[0])
            self._number.setText(format_number(value))
            self._show_mode(False)

    def value(self) -> Any:
        """The scalar or distribution mapping shown. Raises ``ValueError``.

        The message names the offending field.
        """
        if not self._randomize.isChecked():
            return parse_scalar(self._kind, self._number.text())
        kind = self._current_type()
        result: dict[str, Any] = {"type": kind}
        for field in DISTRIBUTION_FIELDS[kind]:
            parsed = _parse_field(field, self._kind, self._fields[kind][field].text())
            if parsed is not None:
                result[field] = parsed
        return result

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def _build_page(self, kind: str) -> QWidget:
        page = QWidget()
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        edits: dict[str, QLineEdit] = {}
        for line in _LINES[kind]:
            row = QHBoxLayout()
            for field in line:
                label = QLabel(field)
                edit = QLineEdit()
                tip = self._tooltip(field)
                label.setToolTip(tip)
                edit.setToolTip(tip)
                edit.textEdited.connect(self._on_text_edited)
                edits[field] = edit
                row.addWidget(label)
                row.addWidget(edit)
            page_layout.addLayout(row)
        self._fields[kind] = edits
        return page

    def _tooltip(self, field: str) -> str:
        if field in ("low", "high"):
            return f"Allowed range for this parameter: {self._range}"
        if field in ("mean", "std"):
            return f"{field} of the parent normal, not of the truncated result"
        if field == "scale":
            return "The realized mean is below low + scale"
        if field == "values":
            return "Comma-separated list"
        return "Comma-separated list, one per value; leave blank for equal weights"

    # ------------------------------------------------------------------
    # State helpers (none of these emit edited)
    # ------------------------------------------------------------------

    def _current_type(self) -> str:
        return str(self._combo.currentData())

    def _select_type(self, kind: str) -> None:
        index = self._types.index(kind)
        self._combo.setCurrentIndex(index)
        self._pages.setCurrentIndex(index)

    def _clear_fields(self) -> None:
        for edits in self._fields.values():
            for edit in edits.values():
                edit.setText("")

    def _show_mode(self, randomize: bool) -> None:
        self._number.setVisible(not randomize)
        self._combo.setVisible(randomize)
        self._pages.setVisible(randomize)

    # ------------------------------------------------------------------
    # User edits
    # ------------------------------------------------------------------

    def _on_randomize_clicked(self, checked: bool) -> None:
        self._clear_fields()
        self._number.setText("")
        if checked:
            self._select_type(self._types[0])
        self._show_mode(checked)
        self.edited.emit()

    def _on_type_activated(self, index: int) -> None:
        old = self._fields[self._current_type_of_page()]
        carried = {field: edit.text() for field, edit in old.items()}
        new_kind = self._types[index]
        self._select_type(new_kind)
        for field, edit in self._fields[new_kind].items():
            edit.setText(carried.get(field, ""))
        self.edited.emit()

    def _current_type_of_page(self) -> str:
        return self._types[self._pages.currentIndex()]

    def _on_text_edited(self, _text: str) -> None:
        self.edited.emit()
