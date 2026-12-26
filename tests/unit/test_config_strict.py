"""Unknown keys fail at every config layer; shipped configs load; Scout input map."""

from __future__ import annotations

import datetime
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
LAB = CONFIGS_DIR / "lab.yaml"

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
        config = load_session_config(lab=LAB, rig=rig, subject=SUBJECT, experiment=experiment)
        assert config.experiment_name

    def test_flat_example(self) -> None:
        load_config(CONFIGS_DIR / "example_flat_config.yaml")

    def test_falcon_override(self) -> None:
        load_session_config(
            lab=LAB,
            rig=CONFIGS_DIR / "rig" / "desktop-falcon.yaml",
            subject=SUBJECT,
            experiment=CONFIGS_DIR / "experiments" / "center_out.yaml",
            extra=[CONFIGS_DIR / "overrides" / "falcon-scale.yaml"],
        )

    def test_rig2_declares_sync_input(self) -> None:
        config = load_session_config(
            lab=LAB,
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



def _subject_text(arrays: list[tuple[str, int, int]]) -> str:
    text = "subject:\n  subject_id: s\n  arrays:\n"
    for name, first, n in arrays:
        text += (
            f"    - {{name: {name}, location: x, hemisphere: left, device: d, "
            f"first_channel: {first}, n_channels: {n}}}\n"
        )
    return text


def _load_subject(tmp_path: Path, subject_text: str) -> ExperimentConfig:
    rest = "experiment_name: t\ntask: {task_class: a.b.C}\n"
    return load_config(
        _write(tmp_path, "s.yaml", subject_text), _write(tmp_path, "e.yaml", rest),
    )


class TestSubjectMetadata:
    def test_species_binomial_loads(self, tmp_path: Path) -> None:
        config = _load_subject(tmp_path, "subject: {subject_id: s, species: Macaca mulatta}\n")
        assert config.subject.species == "Macaca mulatta"

    def test_species_default(self, tmp_path: Path) -> None:
        assert _load_subject(tmp_path, "subject: {subject_id: s}\n").subject.species == (
            "Macaca mulatta"
        )

    def test_species_common_name_fails(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="species"):
            _load_subject(tmp_path, "subject: {subject_id: s, species: macaque}\n")

    @pytest.mark.parametrize("sex", ["M", "F", "U", "O"])
    def test_sex_accepted(self, tmp_path: Path, sex: str) -> None:
        config = _load_subject(tmp_path, f"subject: {{subject_id: s, sex: {sex}}}\n")
        assert config.subject.sex == sex

    def test_sex_rejected(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="sex"):
            _load_subject(tmp_path, "subject: {subject_id: s, sex: male}\n")

    def test_date_of_birth_parses(self, tmp_path: Path) -> None:
        config = _load_subject(
            tmp_path, "subject: {subject_id: s, date_of_birth: 2015-03-01}\n",
        )
        assert config.subject.date_of_birth == datetime.date(2015, 3, 1)

    def test_date_of_birth_default_none(self, tmp_path: Path) -> None:
        assert _load_subject(tmp_path, "subject: {subject_id: s}\n").subject.date_of_birth is None


class TestArrays:
    def test_valid_arrays_load(self, tmp_path: Path) -> None:
        config = _load_subject(
            tmp_path, _subject_text([("M1", 1, 96), ("PMd", 97, 96)]),
        )
        assert [a.name for a in config.subject.arrays] == ["M1", "PMd"]

    def test_duplicate_names_fail(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="duplicate array name"):
            _load_subject(tmp_path, _subject_text([("M1", 1, 96), ("M1", 97, 96)]))

    def test_overlapping_channels_fail(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="overlapping"):
            _load_subject(tmp_path, _subject_text([("M1", 1, 96), ("PMd", 96, 96)]))

    def test_channel_bounds(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="first_channel"):
            _load_subject(tmp_path, _subject_text([("M1", 0, 96)]))

    def test_implant_info_is_unknown_key(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="implant_info"):
            _load_subject(tmp_path, "subject: {subject_id: s, implant_info: {a: 1}}\n")


class TestLabLayer:
    def test_lab_file_populates_config(self) -> None:
        config = load_session_config(
            lab=LAB, rig=RIGS[0], subject=SUBJECT, experiment=EXPERIMENTS[0],
        )
        assert config.lab is not None
        assert (config.lab.institution, config.lab.lab) == ("University of Pittsburgh", "SMILE")

    def test_no_lab_file_gives_none(self) -> None:
        config = load_session_config(rig=RIGS[0], subject=SUBJECT, experiment=EXPERIMENTS[0])
        assert config.lab is None

    def test_empty_lab_field_fails(self, tmp_path: Path) -> None:
        lab = _write(tmp_path, "lab.yaml", 'lab: {institution: "", lab: L}\n')
        with pytest.raises(ValidationError, match="institution"):
            load_session_config(
                lab=lab, rig=RIGS[0], subject=SUBJECT, experiment=EXPERIMENTS[0],
            )

    def test_lab_merges_before_other_layers(self, tmp_path: Path) -> None:
        override = _write(tmp_path, "o.yaml", "lab: {institution: Other, lab: L2}\n")
        config = load_session_config(
            lab=LAB, rig=RIGS[0], subject=SUBJECT, experiment=EXPERIMENTS[0],
            extra=[override],
        )
        assert config.lab is not None
        assert config.lab.institution == "Other"


class TestExperimentFields:
    def test_experimenter_and_description_load(self, tmp_path: Path) -> None:
        config = load_config(_write(
            tmp_path, "c.yaml",
            MINIMAL + 'experimenter: ["Chowdhury, Raeed"]\ndescription: "A session."\n',
        ))
        assert config.experimenter == ["Chowdhury, Raeed"]
        assert config.description == "A session."

    def test_defaults(self, tmp_path: Path) -> None:
        config = load_config(_write(tmp_path, "c.yaml", MINIMAL))
        assert config.experimenter == []
        assert config.description == ""

    def test_shipped_experiments_have_description(self) -> None:
        for experiment in EXPERIMENTS:
            config = load_session_config(rig=RIGS[0], subject=SUBJECT, experiment=experiment)
            assert config.description
            assert config.experimenter == []
