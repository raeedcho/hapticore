"""Integration tests for Hapticore CLI commands."""

from __future__ import annotations

import os
import tempfile
import time
from argparse import Namespace
from pathlib import Path

import pytest


class TestCLIGraphTask:
    """Tests for the graph-task subcommand."""

    def test_graph_task_produces_valid_png(self) -> None:
        """Verify graph-task outputs a real PNG, not DOT source text."""
        from hapticore.cli import _graph_task

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            output_path = f.name

        try:
            args = Namespace(
                task_class="hapticore.tasks.center_out.CenterOutTask",
                output=output_path,
            )
            _graph_task(args)

            with open(output_path, "rb") as f:
                header = f.read(8)
            assert header[:4] == b"\x89PNG", "Output is not a valid PNG file"
        finally:
            os.unlink(output_path)

    def test_graph_task_produces_svg(self) -> None:
        """Verify graph-task can output SVG format."""
        from hapticore.cli import _graph_task

        with tempfile.NamedTemporaryFile(suffix=".svg", delete=False) as f:
            output_path = f.name

        try:
            args = Namespace(
                task_class="hapticore.tasks.center_out.CenterOutTask",
                output=output_path,
            )
            _graph_task(args)

            with open(output_path, "r") as f:
                content = f.read()
            assert "<svg" in content, "Output is not a valid SVG file"
        finally:
            os.unlink(output_path)


class TestCLIRun:
    """Integration tests for the CLI run command."""

    def test_fast_run_completes_quickly(self) -> None:
        """End-to-end: _run with --fast finishes in seconds via the factory path."""
        from hapticore.cli import _run

        configs = Path(__file__).parents[2] / "configs"
        args = Namespace(
            rig=str(configs / "rig" / "ci.yaml"),
            subject=str(configs / "subject" / "example_subject.yaml"),
            experiment=str(configs / "experiments" / "center_out.yaml"),
            extra_config=[],
            experiment_name=None, fast=True, lab=None,
        )

        start = time.monotonic()
        _run(args)
        elapsed = time.monotonic() - start

        assert elapsed < 10.0, (
            f"Fast run took {elapsed:.1f}s — timing overrides "
            f"are probably not being applied"
        )

    def test_lab_flag_passes_file_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """--lab PATH reaches load_session_config and lands in config.lab."""
        import hapticore.core.config as config_module
        from hapticore.cli import _run

        configs = Path(__file__).parents[2] / "configs"
        loaded: list[config_module.ExperimentConfig] = []
        real_load = config_module.load_session_config

        def recording_load(**kwargs: object) -> config_module.ExperimentConfig:
            config = real_load(**kwargs)  # type: ignore[arg-type]
            loaded.append(config)
            return config

        monkeypatch.setattr(config_module, "load_session_config", recording_load)
        args = Namespace(
            rig=str(configs / "rig" / "ci.yaml"),
            subject=str(configs / "subject" / "example_subject.yaml"),
            experiment=str(configs / "experiments" / "center_out.yaml"),
            extra_config=[],
            experiment_name=None, fast=True, lab=str(configs / "lab.yaml"),
        )
        _run(args)
        assert loaded[0].lab is not None
        assert loaded[0].lab.lab == "SMILE"

    def test_run_mouse_input_with_mock_display_fails(
        self, capsys: pytest.CaptureFixture[str], tmp_path: Path,
    ) -> None:
        """haptic.dhd.mouse_input=True + display.backend='mock' must exit(1)."""
        from hapticore.cli import _run

        configs = Path(__file__).parents[2] / "configs"
        override = tmp_path / "force_mouse_input.yaml"
        override.write_text(
            "haptic:\n  backend: dhd\n  dhd:\n    mouse_input: true\n"
            "display:\n  backend: mock\n"
        )

        args = Namespace(
            rig=str(configs / "rig" / "ci.yaml"),
            subject=str(configs / "subject" / "example_subject.yaml"),
            experiment=str(configs / "experiments" / "center_out.yaml"),
            extra_config=[str(override)],
            experiment_name=None, fast=False, lab=None,
        )
        with pytest.raises(SystemExit) as exc_info:
            _run(args)
        assert exc_info.value.code == 1
        assert "mouse_input" in capsys.readouterr().err

    def test_run_without_rig_layers_fails(
        self, capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Running without --rig/--subject/--experiment must exit(1) with a helpful message."""
        from hapticore.cli import _run

        args = Namespace(
            rig=None, subject=None, experiment=None, extra_config=[],
            experiment_name=None, fast=False, lab=None,
        )
        with pytest.raises(SystemExit) as exc_info:
            _run(args)
        assert exc_info.value.code == 1
        err = capsys.readouterr().err
        assert "--rig" in err
        assert "load_config" in err  # points to the Python-side escape hatch



class TestSessionLogs:
    def test_ci_session_writes_main_and_data_logger_logs(self, tmp_path: Path) -> None:
        """A recorded ci.yaml session leaves logs/main.log and logs/data_logger.log."""
        import logging

        from hapticore.core.config import load_session_config
        from hapticore.session import SessionManager

        configs = Path(__file__).parents[2] / "configs"
        config = load_session_config(
            rig=configs / "rig" / "ci.yaml",
            subject=configs / "subject" / "example_subject.yaml",
            experiment=configs / "experiments" / "center_out.yaml",
            overrides={"recording": {"save_dir": str(tmp_path), "data_logging_enabled": True}},
        )
        root = logging.getLogger()
        before = list(root.handlers)
        level, hap_level = root.level, logging.getLogger("hapticore").level
        from hapticore.core.log_setup import setup_console_logging

        setup_console_logging()
        try:
            with SessionManager(config) as session:
                session.start_recording(segment_label="seg-001")
                session.stop_recording()
            logs = session.session_dir / "logs"  # type: ignore[operator]
            main = (logs / "main.log").read_text()
            assert "Recording started" in main
            assert (logs / "data_logger.log").read_text().strip()
        finally:
            for h in list(root.handlers):
                if h not in before:
                    root.removeHandler(h)
                    h.close()
            root.setLevel(level)
            logging.getLogger("hapticore").setLevel(hap_level)
