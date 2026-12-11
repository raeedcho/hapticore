"""Structured editor for a randomizable parameter (ADR-018, ADR-021).

A Randomize checkbox switches between a plain number box and a distribution
editor: a type dropdown plus one box per field of that type. The editor never
invents numbers; new fields start blank.

The editor is a ``QObject`` that builds three widgets for the parameters panel
to place in different grid cells: ``checkbox``, ``head`` (the number box, or
the type dropdown and a show/hide toggle) and ``fields_line`` (every field of
the selected type on one line, collapsible).

``edited`` fires only for user edits. The editor connects to ``clicked``,
``activated`` and ``textEdited``, never to ``toggled``,
``currentIndexChanged`` or ``textChanged``, because those also fire when
``set_value()`` changes controls in code.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QStackedWidget,
    QToolButton,
    QWidget,
)

from hapticore.tasks.base import ParamSpec

# Dropdown labels, in dropdown order.
DISTRIBUTION_LABELS: dict[str, str] = {
    "uniform": "Uniform",
    "truncated_normal": "Normal",
    "truncated_exponential": "Exponential",
    "choice": "Choice",
}

# Full names, shown as the dropdown items' tooltips.
_FULL_NAMES: dict[str, str] = {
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


class DistributionEditor(QObject):
    """Number box, or distribution type and fields, for one randomizable parameter."""

    edited = pyqtSignal()

    def __init__(self, spec: ParamSpec, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._kind: type = spec.type
        self._types = list(_INT_TYPES) if spec.type is int else list(DISTRIBUTION_LABELS)
        self._range = f"[{spec.min}, {spec.max}]"
        self._open = False  # the fields line is expanded (when Randomize is on)

        # Never shown; owns the widgets until the panel places them in its grid,
        # so showing one before then cannot open a stray top-level window.
        self._host = QWidget()

        self._randomize = QCheckBox(self._host)
        self._randomize.setToolTip("Draw this parameter from a distribution each trial")

        self._head = QWidget(self._host)
        head_layout = QHBoxLayout(self._head)
        head_layout.setContentsMargins(0, 0, 0, 0)
        self._number = QLineEdit()
        self._combo = QComboBox()
        for index, name in enumerate(self._types):
            self._combo.addItem(DISTRIBUTION_LABELS[name], name)
            self._combo.setItemData(
                index, _FULL_NAMES[name], Qt.ItemDataRole.ToolTipRole,
            )
        self._toggle = QToolButton()
        self._toggle.setCheckable(True)
        self._toggle.setAutoRaise(True)
        self._toggle.setToolTip("Show or hide the distribution fields")
        head_layout.addWidget(self._number)
        head_layout.addWidget(self._combo)
        head_layout.addWidget(self._toggle)

        self._fields_line = QWidget(self._host)
        line_layout = QHBoxLayout(self._fields_line)
        line_layout.setContentsMargins(0, 0, 0, 0)
        self._pages = QStackedWidget()
        self._fields: dict[str, dict[str, QLineEdit]] = {}
        for name in self._types:
            self._pages.addWidget(self._build_page(name))
        line_layout.addWidget(self._pages)

        self._randomize.clicked.connect(self._on_randomize_clicked)
        self._combo.activated.connect(self._on_type_activated)
        self._number.textEdited.connect(self._on_text_edited)
        self._toggle.clicked.connect(self._on_toggle_clicked)
        self._show_mode(False)

    @property
    def checkbox(self) -> QCheckBox:
        """The Randomize checkbox; it has no text, the panel's header labels it."""
        return self._randomize

    @property
    def head(self) -> QWidget:
        """The number box, or the type dropdown and the show/hide toggle."""
        return self._head

    @property
    def fields_line(self) -> QWidget:
        """The selected type's fields on one line; hidden while collapsed."""
        return self._fields_line

    @property
    def fields_open(self) -> bool:
        return self._open

    def set_fields_open(self, is_open: bool) -> None:
        """Expand or collapse the fields line. Never emits ``edited``."""
        self._open = is_open
        self._toggle.setChecked(is_open)
        self._toggle.setArrowType(
            Qt.ArrowType.DownArrow if is_open else Qt.ArrowType.RightArrow
        )
        self._fields_line.setVisible(is_open and self._randomize.isChecked())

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
        page_layout = QHBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        edits: dict[str, QLineEdit] = {}
        for field in DISTRIBUTION_FIELDS[kind]:
            label = QLabel(field)
            edit = QLineEdit()
            tip = self._tooltip(field)
            label.setToolTip(tip)
            edit.setToolTip(tip)
            edit.textEdited.connect(self._on_text_edited)
            edits[field] = edit
            page_layout.addWidget(label)
            page_layout.addWidget(edit)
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
        self._toggle.setVisible(randomize)
        self.set_fields_open(self._open)  # keeps the open state, updates visibility

    # ------------------------------------------------------------------
    # User edits
    # ------------------------------------------------------------------

    def _on_randomize_clicked(self, checked: bool) -> None:
        self._clear_fields()
        self._number.setText("")
        if checked:
            self._select_type(self._types[0])
        if checked:
            self._open = True
        self._show_mode(checked)
        self.edited.emit()

    def _on_type_activated(self, index: int) -> None:
        old = self._fields[self._current_type_of_page()]
        carried = {field: edit.text() for field, edit in old.items()}
        new_kind = self._types[index]
        self._select_type(new_kind)
        for field, edit in self._fields[new_kind].items():
            edit.setText(carried.get(field, ""))
        self.set_fields_open(True)
        self.edited.emit()

    def _current_type_of_page(self) -> str:
        return self._types[self._pages.currentIndex()]

    def _on_toggle_clicked(self, checked: bool) -> None:
        self.set_fields_open(checked)  # a view change, not an edit

    def _on_text_edited(self, _text: str) -> None:
        self.edited.emit()
