"""Unknown keys fail at every config layer; shipped configs load; Scout input map."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from hapticore.core.config import (
    ExperimentConfig,
    RippleRecordingConfig,
    SyncConfig,
    TeensyConfig,
    load_config,
    load_session_config,
)

CONFIGS_DIR = Path(__file__).resolve().parents[2] / "configs"
RIGS = sorted((CONFIGS_DIR / "rig").glob("*.yaml"))
EXPERIMENTS = sorted((CONFIGS_DIR / "experiments").glob("*.yaml"))
SUBJECT = CONFIGS_DIR / "subject" / "example_subject.yaml"

MINIMAL = (
    "experiment_name: t\n"
    "subject: {subject_id: s}\n"
    "task: {task_class: a.b.C}\n"
)


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text)
    return path


class TestUnknownKeysFail:
    def test_nested_model_direct(self) -> None:
        with pytest.raises(ValidationError, match="event_code_bytes"):
            RippleRecordingConfig(event_code_bytes="low")  # type: ignore[call-arg]

    def test_misspelled_known_field(self) -> None:
        with pytest.raises(ValidationError, match="camera_trigger_rate"):
            SyncConfig(camera_trigger_rate=30)  # type: ignore[call-arg]

    def test_unknown_top_level_key(self) -> None:
        with pytest.raises(ValidationError, match="nonsense_top"):
            ExperimentConfig(  # type: ignore[call-arg]
                experiment_name="t",
                subject={"subject_id": "s"},  # type: ignore[arg-type]
                task={"task_class": "a.b.C"},  # type: ignore[arg-type]
                nonsense_top=1,
            )

    def test_yaml_through_load_config(self, tmp_path: Path) -> None:
        path = _write(
            tmp_path, "c.yaml",
            MINIMAL + "recording:\n  ripple:\n    event_code_bytes: low\n",
        )
        with pytest.raises(ValidationError, match="event_code_bytes"):
            load_config(path)

    def test_yaml_unknown_top_level(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "c.yaml", MINIMAL + "nonsense_top: 1\n")
        with pytest.raises(ValidationError, match="nonsense_top"):
            load_config(path)

    def test_layered_session_config(self, tmp_path: Path) -> None:
        rig = _write(tmp_path, "rig.yaml", "sync:\n  backend: mock\n  bogus_key: 1\n")
        with pytest.raises(ValidationError, match="bogus_key"):
            load_session_config(
                rig=rig, subject=SUBJECT, experiment=EXPERIMENTS[0],
            )

    def test_env_var(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        path = _write(tmp_path, "c.yaml", MINIMAL)
        monkeypatch.setenv("HAPTICORE_HAPTIC__NONSENSE_FIELD", "1")
        with pytest.raises(ValidationError, match="nonsense_field"):
            load_config(path)

    def test_cli_argument(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    ) -> None:
        path = _write(tmp_path, "c.yaml", MINIMAL)
        # Observed: the CLI source is argparse-based, so an unknown option
        # exits with SystemExit(2) and an "unrecognized arguments" message
        # naming the key. It never reaches pydantic and raises no
        # ValidationError. The key is still rejected at load.
        with pytest.raises(SystemExit) as excinfo:
            load_config(path, cli_parse_args=["--haptic.nonsense_field=1"])
        assert excinfo.value.code == 2
        assert "nonsense_field" in capsys.readouterr().err

    def test_removed_sync_pulse_rate_hz(self, tmp_path: Path) -> None:
        path = _write(
            tmp_path, "c.yaml", MINIMAL + "sync:\n  sync_pulse_rate_hz: 1.0\n",
        )
        with pytest.raises(ValidationError, match="sync_pulse_rate_hz"):
            load_config(path)


class TestShippedConfigs:
    @pytest.mark.parametrize("rig", RIGS, ids=lambda p: p.name)
    @pytest.mark.parametrize("experiment", EXPERIMENTS, ids=lambda p: p.name)
    def test_rig_subject_experiment(self, rig: Path, experiment: Path) -> None:
        config = load_session_config(rig=rig, subject=SUBJECT, experiment=experiment)
        assert config.experiment_name

    def test_flat_example(self) -> None:
        load_config(CONFIGS_DIR / "example_flat_config.yaml")

    def test_falcon_override(self) -> None:
        load_session_config(
            rig=CONFIGS_DIR / "rig" / "desktop-falcon.yaml",
            subject=SUBJECT,
            experiment=CONFIGS_DIR / "experiments" / "center_out.yaml",
            extra=[CONFIGS_DIR / "overrides" / "falcon-scale.yaml"],
        )

    def test_rig2_declares_sync_input(self) -> None:
        config = load_session_config(
            rig=CONFIGS_DIR / "rig" / "rig2.yaml",
            subject=SUBJECT,
            experiment=EXPERIMENTS[0],
        )
        assert config.recording.ripple is not None
        assert config.recording.ripple.sma_inputs == {"sync": 1}
        snapshot = config.model_dump(mode="json")
        assert snapshot["recording"]["ripple"]["sma_inputs"] == {"sync": 1}


class TestSmaInputs:
    def test_default_empty(self) -> None:
        assert RippleRecordingConfig().sma_inputs == {}

    def test_accepts_declared_roles(self) -> None:
        cfg = RippleRecordingConfig(
            sma_inputs={"sync": 1, "camera_strobe": 2, "reward": 3, "photodiode": 4},
        )
        assert cfg.sma_inputs["camera_strobe"] == 2

    def test_rejects_shared_input(self) -> None:
        with pytest.raises(ValidationError, match="share Scout input 1"):
            RippleRecordingConfig(sma_inputs={"sync": 1, "reward": 1})

    @pytest.mark.parametrize("bad", [0, 5])
    def test_rejects_input_out_of_range(self, bad: int) -> None:
        with pytest.raises(ValidationError):
            RippleRecordingConfig(sma_inputs={"sync": bad})  # type: ignore[dict-item]

    def test_rejects_unknown_role(self) -> None:
        with pytest.raises(ValidationError):
            RippleRecordingConfig(sma_inputs={"bogus": 1})  # type: ignore[dict-item]


class TestCameraRate:
    @pytest.mark.parametrize("bad", [0, 501])
    def test_range(self, bad: int) -> None:
        with pytest.raises(ValidationError):
            SyncConfig(camera_trigger_rate_hz=bad)

    def test_default(self) -> None:
        assert SyncConfig().camera_trigger_rate_hz == 60
        assert TeensyConfig().baud > 0
