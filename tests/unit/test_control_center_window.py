"""Unit tests for the Control Center window layout."""

from __future__ import annotations

import os
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest

pytest.importorskip("PyQt6.QtWidgets", exc_type=ImportError)

from PyQt6.QtGui import QFontMetrics  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QGroupBox,
    QLayout,
    QPushButton,
    QScrollArea,
    QSplitter,
    QWidget,
)

from hapticore.control.app import ControlCenterWindow  # noqa: E402

_CONFIGS = Path(__file__).resolve().parents[2] / "configs"


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    if "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def _layout_widget(layout: QLayout, index: int) -> QWidget | None:
    item = layout.itemAt(index)
    assert item is not None
    return item.widget()


@pytest.fixture()
def window(qapp: QApplication) -> ControlCenterWindow:
    win = ControlCenterWindow(configs_root=_CONFIGS)
    win.show()
    return win


class TestConfigCollapse:
    def test_expanded_initially(self, window: ControlCenterWindow) -> None:
        assert not window.config_panel.isHidden()
        assert window.config_summary.isHidden()

    def test_collapses_on_session_started_and_expands_on_stopped(
        self, window: ControlCenterWindow,
    ) -> None:
        window.session_panel.session_started.emit()
        assert window.config_panel.isHidden()
        assert not window.config_summary.isHidden()
        window.session_panel.session_stopped.emit()
        assert not window.config_panel.isHidden()
        assert window.config_summary.isHidden()

    def test_toggle_shows_and_hides_while_running(
        self, window: ControlCenterWindow,
    ) -> None:
        window.session_panel.session_started.emit()
        window.config_toggle.click()
        assert not window.config_panel.isHidden()
        window.config_toggle.click()
        assert window.config_panel.isHidden()

    def test_summary_names_selected_files(self, window: ControlCenterWindow) -> None:
        panel = window.config_panel
        chosen = []
        for combo in (panel._rig_combo, panel._subject_combo, panel._experiment_combo):
            assert combo.count() > 1
            combo.setCurrentIndex(1)
            chosen.append(combo.currentText())
        assert panel.summary_text() == " · ".join(chosen)
        window.session_panel.session_started.emit()
        assert window.config_summary.full_text() == " · ".join(chosen)

    def test_summary_includes_extra_when_selected(
        self, window: ControlCenterWindow,
    ) -> None:
        panel = window.config_panel
        panel._rig_combo.setCurrentIndex(1)
        panel._extra_combo.addItem("extra.yaml", Path("/tmp/extra.yaml"))
        panel._extra_combo.setCurrentIndex(panel._extra_combo.count() - 1)
        assert panel.summary_text().endswith(" · extra.yaml")


class TestLayout:
    def test_parameters_is_right_pane(self, window: ControlCenterWindow) -> None:
        splitter = window.splitter
        assert isinstance(splitter, QSplitter)
        assert splitter.count() == 2
        assert splitter.widget(1) is window.params_group
        assert splitter.widget(0) is window.left_scroll
        assert not splitter.childrenCollapsible()

    def test_left_pane_holds_groups_in_order(self, window: ControlCenterWindow) -> None:
        content = window.left_scroll.widget()
        assert content is not None
        layout = content.layout()
        assert layout is not None
        titles = [
            cast(QGroupBox, _layout_widget(layout, i)).title()
            for i in range(layout.count())
        ]
        assert titles == [
            "Configuration", "Session Controls", "Recording",
            "Epochs (reserved)", "Notes",
        ]

    def test_apply_and_revert_outside_scroll_area(
        self, window: ControlCenterWindow,
    ) -> None:
        params = window.params_panel
        scroll = params._scroll
        assert isinstance(scroll, QScrollArea)
        for btn in (params._apply_btn, params._revert_btn):
            assert isinstance(btn, QPushButton)
            assert not scroll.isAncestorOf(btn)
        assert not scroll.isAncestorOf(params._message)

    def test_status_strip_above_splitter(self, window: ControlCenterWindow) -> None:
        central = window.centralWidget()
        assert central is not None
        layout = central.layout()
        assert layout is not None
        assert _layout_widget(layout, 0) is window.status_strip
        assert _layout_widget(layout, 1) is window.splitter

    def test_default_size_and_narrow_left_pane_has_no_horizontal_scroll(
        self, window: ControlCenterWindow,
    ) -> None:
        assert (window.width(), window.height()) == (1200, 900)
        window.resize(960, 900)
        QApplication.processEvents()
        left = window.left_scroll
        content = left.widget()
        viewport = left.viewport()
        assert content is not None and viewport is not None
        assert content.minimumSizeHint().width() <= viewport.width()


class TestStatusWiring:
    def test_panel_status_reaches_strip(self, window: ControlCenterWindow) -> None:
        window.session_panel.status_changed.emit("Error: x", True)
        assert window.status_strip._session_label.text() == "Error: x"

    def test_trials_signals_drive_strip_warning(self, window: ControlCenterWindow) -> None:
        from unittest.mock import MagicMock

        session = MagicMock()
        session.is_recording = False
        session.session_id = "s"
        controller = MagicMock()
        controller.trial_manager.current_trial = -1
        window.status_strip.set_session(session, controller)
        window.session_panel.trials_started.emit()
        assert "without recording" in window.status_strip._recording_label.text()
        window.session_panel.trials_stopped.emit()
        assert "without recording" not in window.status_strip._recording_label.text()


def _bind_mock_session(window: ControlCenterWindow) -> MagicMock:
    session = MagicMock()
    session.is_recording = False
    session.session_id = "s"
    session.current_segment_label = "seg-001"
    controller = MagicMock()
    controller.trial_manager.current_trial = -1
    window.status_strip.set_session(session, controller)
    window.recording_panel.set_session(session, controller)
    return session


class TestRecordingWiring:
    def test_start_error_stays_visible_with_warning(
        self, window: ControlCenterWindow,
    ) -> None:
        session = _bind_mock_session(window)
        window.session_panel.trials_started.emit()
        session.start_recording.side_effect = ValueError("duplicate label")
        window.recording_panel._on_start_recording()
        text = window.status_strip._recording_label.full_text()
        assert "duplicate label" in text
        assert "trials running without recording" in text

    def test_successful_start_clears_warning(self, window: ControlCenterWindow) -> None:
        session = _bind_mock_session(window)
        window.session_panel.trials_started.emit()
        assert "without recording" in window.status_strip._recording_label.full_text()
        session.is_recording = True
        window.recording_panel._on_start_recording()
        assert "without recording" not in window.status_strip._recording_label.full_text()


class TestLeftPaneWidth:
    def test_default_width_fits_contents(self, window: ControlCenterWindow) -> None:
        QApplication.processEvents()
        assert window.left_scroll.width() == window.left_scroll.minimumWidth()

    def test_narrowed_splitter_keeps_contents_visible(
        self, window: ControlCenterWindow,
    ) -> None:
        window.splitter.setSizes([100, 1100])
        QApplication.processEvents()
        left = window.left_scroll
        content = left.widget()
        viewport = left.viewport()
        assert content is not None and viewport is not None
        assert content.minimumSizeHint().width() <= viewport.width()


class TestStatusStripFont:
    def test_labels_larger_than_app_font(self, window: ControlCenterWindow) -> None:
        base = QFontMetrics(QApplication.font()).height()
        strip = window.status_strip
        _bind_mock_session(window)
        labels = (
            strip._session_label, strip._id_label, strip._trial_label,
            strip._recording_label,
        )
        for label in labels:
            assert label.fontMetrics().height() > base
        window.session_panel.trials_started.emit()  # warning style
        window.session_panel.status_changed.emit("Error: x", True)  # error style
        for label in labels:
            assert label.fontMetrics().height() > base
