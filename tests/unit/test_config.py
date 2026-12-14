"""Tests for Pydantic configuration models."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from pydantic import ValidationError

from hapticore.core.config import (
    DhdConfig,
    DisplayConfig,
    EventCodeMap,
    ExperimentConfig,
    HapticConfig,
    RecordingConfig,
    RippleRecordingConfig,
    SubjectConfig,
    SyncConfig,
    TaskConfig,
    TeensyConfig,
    load_config,
    load_session_config,
)

CONFIGS_DIR = Path(__file__).resolve().parents[2] / "configs"
FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "configs"


class TestLoadConfig:
    """Tests for loading configuration from YAML."""

    def test_example_config_loads(self) -> None:
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        assert config.experiment_name == "center_out_reaching"
        assert config.subject.subject_id == "monkey_M"
        assert config.task.task_class == "hapticore.tasks.center_out.CenterOutTask"

    def test_round_trip(self) -> None:
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        dumped = config.model_dump()
        restored = ExperimentConfig.model_validate(dumped)
        assert restored.model_dump() == config.model_dump()


class TestRequiredFields:
    """Tests for required field validation."""

    def test_missing_experiment_name(self) -> None:
        with pytest.raises(ValidationError):
            ExperimentConfig(
                subject=SubjectConfig(subject_id="test"),
                task=TaskConfig(task_class="hapticore.tasks.example.Task"),
            )  # type: ignore[call-arg]

    def test_missing_subject_id(self) -> None:
        with pytest.raises(ValidationError):
            SubjectConfig()  # type: ignore[call-arg]

    def test_missing_task_class(self) -> None:
        with pytest.raises(ValidationError):
            TaskConfig()  # type: ignore[call-arg]


class TestValueConstraints:
    """Tests for field value constraints."""

    def test_force_limit_too_high(self) -> None:
        with pytest.raises(ValidationError):
            DhdConfig(force_limit_n=50.0)

    def test_force_limit_zero(self) -> None:
        with pytest.raises(ValidationError):
            DhdConfig(force_limit_n=0.0)

    def test_negative_refresh_rate(self) -> None:
        from hapticore.core.config import DisplayConfig

        with pytest.raises(ValidationError):
            DisplayConfig(refresh_rate_hz=-1)

    def test_display_screen_negative_raises(self) -> None:
        from hapticore.core.config import DisplayConfig

        with pytest.raises(ValidationError):
            DisplayConfig(screen=-1)

    def test_invalid_randomization(self) -> None:
        with pytest.raises(ValidationError):
            TaskConfig(task_class="hapticore.tasks.example.Task", randomization="invalid")

    def test_num_blocks_none_allowed(self) -> None:
        """num_blocks=None represents an open-ended session."""
        config = TaskConfig(task_class="hapticore.tasks.example.Task", num_blocks=None)
        assert config.num_blocks is None

    def test_num_blocks_zero_raises(self) -> None:
        with pytest.raises(ValidationError):
            TaskConfig(task_class="hapticore.tasks.example.Task", num_blocks=0)

    def test_effector_mass_negative_raises(self) -> None:
        with pytest.raises(ValidationError):
            DhdConfig(effector_mass_kg=-0.1)

    def test_effector_mass_zero_raises(self) -> None:
        with pytest.raises(ValidationError):
            DhdConfig(effector_mass_kg=0.0)

    def test_effector_mass_inf_raises(self) -> None:
        with pytest.raises(ValidationError):
            DhdConfig(effector_mass_kg=float("inf"))

    def test_effector_mass_none_allowed(self) -> None:
        config = DhdConfig(effector_mass_kg=None)
        assert config.effector_mass_kg is None

    def test_effector_mass_requires_gravity_compensation(self) -> None:
        with pytest.raises(ValidationError):
            DhdConfig(effector_mass_kg=0.5, gravity_compensation=False)

    def test_effector_mass_with_gravity_compensation_default_allowed(self) -> None:
        config = DhdConfig(effector_mass_kg=0.5)
        assert config.effector_mass_kg == 0.5
        assert config.gravity_compensation is True


class TestDefaults:
    """Tests for default value application."""

    def test_dhd_defaults(self) -> None:
        config = DhdConfig()
        assert config.force_limit_n == 20.0
        assert config.publish_rate_hz == 200.0
        assert config.effector_mass_kg is None
        assert config.auto_calibrate is True
        assert config.gravity_compensation is True

    def test_experiment_config_defaults(self) -> None:
        config = ExperimentConfig(
            experiment_name="test",
            subject=SubjectConfig(subject_id="test_subject"),
            task=TaskConfig(task_class="hapticore.tasks.example.Task"),
        )
        assert config.haptic.dhd is None
        assert config.recording.data_logging_enabled is True
        assert config.sync.sync_pulse_rate_hz == 1.0
        assert config.zmq.transport == "ipc"

    def test_subject_species_default(self) -> None:
        config = SubjectConfig(subject_id="test")
        assert config.species == "macaque"

    def test_display_screen_default_is_zero(self) -> None:
        from hapticore.core.config import DisplayConfig

        config = DisplayConfig()
        assert config.screen == 0

    def test_display_mirror_flags_default_false(self) -> None:
        from hapticore.core.config import DisplayConfig

        config = DisplayConfig()
        assert config.mirror_horizontal is False
        assert config.mirror_vertical is False


class TestLayeredMerge:
    """Tests for layered YAML configuration merging."""

    def test_rig_subject_task_layers(self) -> None:
        """Load rig + subject + task + experiment YAMLs, all sections present."""
        config = load_config(
            FIXTURES_DIR / "rig.yaml",
            FIXTURES_DIR / "subject.yaml",
            FIXTURES_DIR / "task.yaml",
            FIXTURES_DIR / "experiment.yaml",
        )
        assert config.experiment_name == "test_experiment"
        assert config.subject.subject_id == "test_monkey"
        assert config.task.task_class == "hapticore.tasks.center_out.CenterOutTask"
        assert config.haptic.dhd.force_limit_n == 15.0
        assert config.sync.backend == "mock"
        assert config.sync.teensy is None

    def test_rig_task_no_subject(self) -> None:
        """Load rig + task (no subject YAML), subject from overrides."""
        config = load_config(
            FIXTURES_DIR / "rig.yaml",
            FIXTURES_DIR / "task.yaml",
            FIXTURES_DIR / "experiment.yaml",
            overrides={"subject": {"subject_id": "fallback_monkey"}},
        )
        assert config.subject.subject_id == "fallback_monkey"
        assert config.subject.species == "macaque"  # default
        assert config.haptic.dhd.force_limit_n == 15.0

    def test_later_file_wins(self) -> None:
        """When two files both set haptic.dhd.force_limit_n, the later file wins."""
        config = load_config(
            FIXTURES_DIR / "rig.yaml",
            FIXTURES_DIR / "subject.yaml",
            FIXTURES_DIR / "task.yaml",
            FIXTURES_DIR / "experiment.yaml",
            CONFIGS_DIR / "example_flat_config.yaml",  # sets force_limit_n=20.0
        )
        assert config.haptic.dhd.force_limit_n == 20.0  # example_flat_config overrides rig's 15.0

    def test_deep_merge_preserves_other_fields(self) -> None:
        """Rig sets force_limit_n; task file overrides publish_rate_hz.

        Deep merge ensures force_limit_n from the rig layer
        are preserved even though the later task file also contains a haptic section.
        """
        config = load_config(
            FIXTURES_DIR / "rig.yaml",
            FIXTURES_DIR / "subject.yaml",
            FIXTURES_DIR / "task_with_haptic_override.yaml",
            FIXTURES_DIR / "experiment.yaml",
        )
        # From rig.yaml
        assert config.haptic.dhd.force_limit_n == 15.0
        # From task_with_haptic_override.yaml
        assert config.haptic.dhd.publish_rate_hz == 500.0

    def test_layered_loading_from_configs_dir(self) -> None:
        """Load from the real configs/ layered directory."""
        config = load_config(
            CONFIGS_DIR / "rig" / "rig2.yaml",
            CONFIGS_DIR / "subject" / "example_subject.yaml",
            CONFIGS_DIR / "experiments" / "center_out.yaml",
        )
        assert config.experiment_name == "center_out_reaching"
        assert config.subject.subject_id == "monkey_M"
        assert config.task.task_class == "hapticore.tasks.center_out.CenterOutTask"
        assert config.task.block_size == 8

    def test_overrides_take_priority(self) -> None:
        """Constructor overrides take priority over YAML values."""
        config = load_config(
            CONFIGS_DIR / "example_flat_config.yaml",
            overrides={"experiment_name": "overridden"},
        )
        assert config.experiment_name == "overridden"


class TestEnvVarOverride:
    """Tests for environment variable overrides."""

    def test_env_overrides_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """HAPTICORE_ env vars override YAML values."""
        monkeypatch.setenv("HAPTICORE_HAPTIC__DHD__FORCE_LIMIT_N", "15.0")
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        assert config.haptic.dhd.force_limit_n == 15.0

    def test_env_nested_delimiter(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Double-underscore delimiter works for nested fields."""
        monkeypatch.setenv("HAPTICORE_DISPLAY__REFRESH_RATE_HZ", "120")
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        assert config.display.refresh_rate_hz == 120

    def test_env_does_not_wipe_other_nested_fields(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Setting one nested env var preserves other nested defaults."""
        monkeypatch.setenv("HAPTICORE_HAPTIC__DHD__FORCE_LIMIT_N", "10.0")
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        assert config.haptic.dhd.force_limit_n == 10.0
        assert config.haptic.dhd.publish_rate_hz == 200.0  # preserved from YAML


class TestSerializationCompatibility:
    """Tests for downstream serialization compatibility (SessionManager)."""

    def test_model_dump_json_round_trip(self) -> None:
        """model_dump_json() produces valid JSON that reconstructs the config."""
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        json_str = config.model_dump_json()
        restored = ExperimentConfig.model_validate_json(json_str)
        assert restored.model_dump() == config.model_dump()

    def test_layered_model_dump_json_round_trip(self) -> None:
        """Layered config round-trips through JSON correctly."""
        config = load_config(
            FIXTURES_DIR / "rig.yaml",
            FIXTURES_DIR / "subject.yaml",
            FIXTURES_DIR / "task.yaml",
            FIXTURES_DIR / "experiment.yaml",
        )
        json_str = config.model_dump_json()
        restored = ExperimentConfig.model_validate_json(json_str)
        assert restored.model_dump() == config.model_dump()

    def test_model_dump_contains_all_sections(self) -> None:
        """model_dump() output contains all expected top-level keys."""
        config = load_config(CONFIGS_DIR / "example_flat_config.yaml")
        dumped = config.model_dump()
        expected_keys = {
            "experiment_name", "subject", "haptic", "display",
            "recording", "task", "sync", "zmq", "dashboard", "audio",
        }
        assert set(dumped.keys()) == expected_keys


class TestCliOverride:
    """Tests for CLI argument overrides."""

    def test_cli_overrides_yaml(self) -> None:
        """CLI arguments override YAML values."""
        config = load_config(
            CONFIGS_DIR / "example_flat_config.yaml",
            cli_parse_args=["--haptic.dhd.force_limit_n=30.0"],
        )
        assert config.haptic.dhd.force_limit_n == 30.0

    def test_cli_overrides_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """CLI arguments take precedence over environment variables."""
        monkeypatch.setenv("HAPTICORE_HAPTIC__DHD__FORCE_LIMIT_N", "10.0")
        config = load_config(
            CONFIGS_DIR / "example_flat_config.yaml",
            cli_parse_args=["--haptic.dhd.force_limit_n=30.0"],
        )
        assert config.haptic.dhd.force_limit_n == 30.0


class TestLoadSessionConfig:
    """Tests for load_session_config() with required layers."""

    def test_session_config_loads(self) -> None:
        """All three required layers produce a valid config."""
        config = load_session_config(
            rig=CONFIGS_DIR / "rig" / "rig2.yaml",
            subject=CONFIGS_DIR / "subject" / "example_subject.yaml",
            experiment=CONFIGS_DIR / "experiments" / "center_out.yaml",
        )
        assert config.experiment_name == "center_out_reaching"
        assert config.subject.subject_id == "monkey_M"
        assert config.task.task_class == "hapticore.tasks.center_out.CenterOutTask"

    def test_session_config_missing_rig_raises(self) -> None:
        """Omitting the rig argument raises TypeError at call time."""
        with pytest.raises(TypeError):
            load_session_config(  # type: ignore[call-arg]
                subject=CONFIGS_DIR / "subject" / "example_subject.yaml",
                experiment=CONFIGS_DIR / "experiments" / "center_out.yaml",
            )

    def test_session_config_missing_subject_raises(self) -> None:
        """Omitting the subject argument raises TypeError at call time."""
        with pytest.raises(TypeError):
            load_session_config(  # type: ignore[call-arg]
                rig=CONFIGS_DIR / "rig" / "rig2.yaml",
                experiment=CONFIGS_DIR / "experiments" / "center_out.yaml",
            )

    def test_session_config_missing_experiment_raises(self) -> None:
        """Omitting the experiment argument raises TypeError at call time."""
        with pytest.raises(TypeError):
            load_session_config(  # type: ignore[call-arg]
                rig=CONFIGS_DIR / "rig" / "rig2.yaml",
                subject=CONFIGS_DIR / "subject" / "example_subject.yaml",
            )


class TestEventCodeMap:
    def test_defaults_to_empty_maps(self) -> None:
        m = EventCodeMap()
        assert m.state_codes == {}
        assert m.event_codes == {}

    def test_populated_maps_load_from_dict(self) -> None:
        m = EventCodeMap.model_validate({
            "state_codes": {"reach": 10, "hold": 20},
            "event_codes": {"reward": 100},
        })
        assert m.state_codes == {"reach": 10, "hold": 20}
        assert m.event_codes == {"reward": 100}

    def test_rejects_non_int_state_code_value(self) -> None:
        with pytest.raises(ValidationError):
            EventCodeMap(state_codes={"reach": "ten"})  # type: ignore[dict-item]

    def test_rejects_non_int_event_code_value(self) -> None:
        with pytest.raises(ValidationError):
            EventCodeMap(event_codes={"reward": "one hundred"})  # type: ignore[dict-item]


class TestSyncConfigBackends:
    def test_default_backend_is_mock(self) -> None:
        cfg = SyncConfig()
        assert cfg.backend == "mock"

    def test_default_nested_blocks_are_none(self) -> None:
        cfg = SyncConfig()
        assert cfg.teensy is None

    def test_teensy_backend_with_populated_teensy_block(self) -> None:
        cfg = SyncConfig(
            backend="teensy",
            teensy=TeensyConfig(port="/dev/ttyUSB0", baud=9600),
        )
        assert cfg.backend == "teensy"
        assert cfg.teensy is not None
        assert cfg.teensy.port == "/dev/ttyUSB0"
        assert cfg.teensy.baud == 9600

    def test_invalid_backend_string_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SyncConfig(backend="bluetooth")  # type: ignore[arg-type]

    def test_code_map_round_trips_through_model(self) -> None:
        cfg = SyncConfig(
            code_map=EventCodeMap(
                state_codes={"reach": 10}, event_codes={"reward": 100},
            ),
        )
        dumped = cfg.model_dump()
        restored = SyncConfig.model_validate(dumped)
        assert restored.code_map.state_codes == {"reach": 10}
        assert restored.code_map.event_codes == {"reward": 100}

    def test_teensy_auto_populates_teensy_block(self) -> None:
        cfg = SyncConfig(backend="teensy")
        assert cfg.teensy is not None
        assert cfg.teensy.port == "/dev/ttyACM0"  # default

    def test_mock_backend_leaves_teensy_block_none(self) -> None:
        cfg = SyncConfig(backend="mock")
        assert cfg.teensy is None


class TestRecordingConfigRipple:
    def test_ripple_none_by_default(self) -> None:
        cfg = RecordingConfig()
        assert cfg.ripple is None

    def test_populated_ripple_block(self) -> None:
        cfg = RecordingConfig(
            ripple=RippleRecordingConfig(use_tcp=False, operator_id=200),
        )
        assert cfg.ripple is not None
        assert cfg.ripple.use_tcp is False
        assert cfg.ripple.operator_id == 200
        assert cfg.ripple.auto_stop_time_s == 7200
        assert cfg.ripple.trellis_data_dir == "data"

    def test_operator_id_upper_bound(self) -> None:
        with pytest.raises(ValidationError):
            RippleRecordingConfig(operator_id=256)

    def test_event_code_byte_defaults_to_high(self) -> None:
        assert RippleRecordingConfig().event_code_byte == "high"

    def test_event_code_byte_accepts_low(self) -> None:
        assert RippleRecordingConfig(event_code_byte="low").event_code_byte == "low"

    def test_event_code_byte_rejects_invalid(self) -> None:
        with pytest.raises(ValidationError):
            RippleRecordingConfig(event_code_byte="middle")  # type: ignore[arg-type]

    def test_operator_id_lower_bound(self) -> None:
        with pytest.raises(ValidationError):
            RippleRecordingConfig(operator_id=-1)


class TestHapticConfigBackends:
    def test_default_kind_is_mock(self) -> None:
        cfg = HapticConfig()
        assert cfg.backend == "mock"

    def test_default_nested_dhd_block_is_none(self) -> None:
        cfg = HapticConfig()
        assert cfg.dhd is None

    def test_dhd_kind_auto_populates_dhd_block(self) -> None:
        cfg = HapticConfig(backend="dhd")
        assert cfg.dhd is not None
        assert cfg.dhd.heartbeat_interval_s == 0.2  # default
        assert cfg.dhd.command_timeout_ms == 1000   # default

    def test_dhd_kind_with_explicit_dhd_block(self) -> None:
        cfg = HapticConfig(
            backend="dhd",
            dhd=DhdConfig(heartbeat_interval_s=0.1, command_timeout_ms=500),
        )
        assert cfg.dhd is not None
        assert cfg.dhd.heartbeat_interval_s == 0.1
        assert cfg.dhd.command_timeout_ms == 500

    def test_mock_kind_leaves_dhd_block_none(self) -> None:
        cfg = HapticConfig(backend="mock")
        assert cfg.dhd is None

    def test_invalid_kind_rejected(self) -> None:
        with pytest.raises(ValidationError):
            HapticConfig(backend="realdeal")  # type: ignore[arg-type]

    def test_dhd_heartbeat_interval_rejects_watchdog_violation(self) -> None:
        # lt=0.5 in DhdConfig.heartbeat_interval_s must be enforced.
        with pytest.raises(ValidationError):
            DhdConfig(heartbeat_interval_s=0.5)
        with pytest.raises(ValidationError):
            DhdConfig(heartbeat_interval_s=0.0)

    def test_config_round_trips_through_model(self) -> None:
        cfg = HapticConfig(backend="dhd")
        dumped = cfg.model_dump()
        restored = HapticConfig.model_validate(dumped)
        assert restored.backend == "dhd"
        assert restored.dhd is not None
        assert restored.dhd.heartbeat_interval_s == 0.2


class TestDisplayConfigBackends:
    def test_default_backend_is_mock(self) -> None:
        cfg = DisplayConfig()
        assert cfg.backend == "mock"

    def test_psychopy_backend_accepted(self) -> None:
        cfg = DisplayConfig(backend="psychopy")
        assert cfg.backend == "psychopy"

    def test_mock_backend_accepted(self) -> None:
        cfg = DisplayConfig(backend="mock")
        assert cfg.backend == "mock"

    def test_invalid_backend_rejected(self) -> None:
        with pytest.raises(ValidationError):
            DisplayConfig(backend="cinema")  # type: ignore[arg-type]

    def test_config_round_trips_through_model(self) -> None:
        cfg = DisplayConfig(backend="psychopy", resolution=(1280, 720))
        dumped = cfg.model_dump()
        restored = DisplayConfig.model_validate(dumped)
        assert restored.backend == "psychopy"
        assert restored.resolution == (1280, 720)


class TestFalconConfigs:
    """Tests for the Novint Falcon desktop-development configs."""

    # Nominal Falcon workspace is ~10 cm per axis, so ~±0.05 m from center.
    FALCON_WORKSPACE_HALF_EXTENT_M = 0.05

    def test_desktop_falcon_rig_loads(self) -> None:
        config = load_config(
            CONFIGS_DIR / "rig" / "desktop-falcon.yaml",
            overrides={
                "experiment_name": "test",
                "subject": {"subject_id": "test_subject"},
                "task": {"task_class": "hapticore.tasks.example.Task"},
            },
        )
        assert config.haptic.dhd is not None
        assert config.haptic.dhd.force_limit_n == 8.0
        assert config.haptic.dhd.auto_calibrate is False
        assert config.haptic.dhd.gravity_compensation is False

    def test_falcon_scale_override_layers_onto_center_out(self) -> None:
        """The override must replace conditions, merge into params, and win on
        keys both layers set.

        Three distinct pydantic-settings merge behaviours the Falcon config
        depends on. If lists concatenated, the session would run 16 conditions,
        8 outside the Falcon's reach. If task.params were replaced wholesale,
        params set only by center_out.yaml would silently fall back to
        ParamSpec defaults — invisible today, since center_out.yaml's timing
        values happen to equal those defaults.
        """
        config = load_config(
            CONFIGS_DIR / "rig" / "desktop-falcon.yaml",
            CONFIGS_DIR / "subject" / "example_subject.yaml",
            CONFIGS_DIR / "experiments" / "center_out.yaml",
            CONFIGS_DIR / "overrides" / "falcon-scale.yaml",
        )
        # Survives from center_out.yaml — proves the override didn't clobber
        # the experiment layer wholesale.
        assert config.task.task_class == "hapticore.tasks.center_out.CenterOutTask"
        assert config.experiment_name == "center_out_reaching_falcon"

        assert len(config.task.conditions) == 8
        distance = 0.03  # the ring radius the override's conditions are laid out on
        for condition in config.task.conditions:
            x, y = condition["target_position"]
            magnitude = math.hypot(x, y)
            # Conditions must lie on that ring (diagonals are rounded).
            assert math.isclose(magnitude, distance, rel_tol=1e-3)
            assert magnitude <= self.FALCON_WORKSPACE_HALF_EXTENT_M

        # Override wins on a key both layers set.
        assert config.task.params["target_radius"] == 0.006

        # center_hold_duration and iti_duration are set by center_out.yaml and not by the
        # override. If the merge replaced task.params wholesale instead of
        # merging into it, these keys would be absent.
        assert "center_hold_duration" in config.task.params, (
            "task.params was replaced rather than merged — the override layer "
            "dropped params set only by center_out.yaml"
        )
        assert "iti_duration" in config.task.params, (
            "task.params was replaced rather than merged — the override layer "
            "dropped params set only by center_out.yaml"
        )


class TestTaskParamDistributions:
    """Distribution specs under task.params, loaded through load_config()."""

    @staticmethod
    def _layer(tmp_path: Path, name: str, params_yaml: str) -> Path:
        path = tmp_path / name
        path.write_text(
            "experiment_name: dist_test\n"
            "subject: {subject_id: test_monkey}\n"
            "task:\n"
            "  task_class: hapticore.tasks.center_out.CenterOutTask\n"
            "  params:\n" + params_yaml
        )
        return path

    def test_invalid_spec_fails_at_load_naming_param(self, tmp_path: Path) -> None:
        path = self._layer(
            tmp_path, "a.yaml", "    hold_time: {type: uniform, low: 1.0, high: 0.5}\n"
        )
        with pytest.raises(ValidationError) as excinfo:
            load_config(path)
        message = str(excinfo.value)
        assert "task.params.hold_time" in message
        assert "key by key" in message

    def test_unknown_type_fails_at_load(self, tmp_path: Path) -> None:
        path = self._layer(
            tmp_path, "a.yaml", "    hold_time: {type: gaussian, low: 0.1}\n"
        )
        with pytest.raises(ValidationError, match=r"task\.params\.hold_time"):
            load_config(path)

    def test_valid_spec_stays_plain_dict(self, tmp_path: Path) -> None:
        path = self._layer(
            tmp_path,
            "a.yaml",
            "    hold_time: {type: uniform, low: 0.3, high: 0.7}\n"
            "    reach_time: 1.5\n",
        )
        config = load_config(path)
        spec = {"type": "uniform", "low": 0.3, "high": 0.7}
        assert type(config.task.params["hold_time"]) is dict
        assert config.task.params["hold_time"] == spec
        assert config.task.params["reach_time"] == 1.5
        dumped = config.model_dump(mode="json")
        assert dumped["task"]["params"]["hold_time"] == spec

    def test_override_of_only_high_keeps_rest_of_lower_layer(
        self, tmp_path: Path
    ) -> None:
        base = self._layer(
            tmp_path, "base.yaml", "    hold_time: {type: uniform, low: 0.3, high: 0.7}\n"
        )
        over = self._layer(tmp_path, "over.yaml", "    hold_time: {high: 0.9}\n")
        config = load_config(base, over)
        assert config.task.params["hold_time"] == {
            "type": "uniform", "low": 0.3, "high": 0.9,
        }

    def test_override_high_below_inherited_low_fails(self, tmp_path: Path) -> None:
        base = self._layer(
            tmp_path, "base.yaml", "    hold_time: {type: uniform, low: 0.3, high: 0.7}\n"
        )
        over = self._layer(tmp_path, "over.yaml", "    hold_time: {high: 0.1}\n")
        with pytest.raises(ValidationError, match=r"task\.params\.hold_time"):
            load_config(base, over)

    def test_type_change_with_valid_inherited_keys_loads(self, tmp_path: Path) -> None:
        base = self._layer(
            tmp_path, "base.yaml", "    hold_time: {type: uniform, low: 0.3, high: 0.7}\n"
        )
        over = self._layer(
            tmp_path,
            "over.yaml",
            "    hold_time: {type: truncated_normal, mean: 0.5, std: 0.1}\n",
        )
        config = load_config(base, over)
        assert config.task.params["hold_time"] == {
            "type": "truncated_normal", "mean": 0.5, "std": 0.1,
            "low": 0.3, "high": 0.7,
        }

    def test_type_change_leaving_invalid_key_fails_with_hint(
        self, tmp_path: Path
    ) -> None:
        base = self._layer(
            tmp_path,
            "base.yaml",
            "    hold_time: {type: truncated_normal, mean: 0.5, std: 0.1, "
            "low: 0.3, high: 0.7}\n",
        )
        over = self._layer(
            tmp_path, "over.yaml", "    hold_time: {type: uniform, low: 0.2, high: 0.8}\n"
        )
        with pytest.raises(ValidationError) as excinfo:
            load_config(base, over)
        message = str(excinfo.value)
        assert "task.params.hold_time" in message
        assert "key by key" in message
        assert "mean" in message

    def test_scalar_replaces_spec(self, tmp_path: Path) -> None:
        base = self._layer(
            tmp_path, "base.yaml", "    hold_time: {type: uniform, low: 0.3, high: 0.7}\n"
        )
        over = self._layer(tmp_path, "over.yaml", "    hold_time: 0.5\n")
        assert load_config(base, over).task.params["hold_time"] == 0.5

    def test_spec_replaces_scalar(self, tmp_path: Path) -> None:
        base = self._layer(tmp_path, "base.yaml", "    hold_time: 0.5\n")
        over = self._layer(
            tmp_path, "over.yaml", "    hold_time: {type: uniform, low: 0.3, high: 0.7}\n"
        )
        assert load_config(base, over).task.params["hold_time"] == {
            "type": "uniform", "low": 0.3, "high": 0.7,
        }
