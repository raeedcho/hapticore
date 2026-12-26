"""Pydantic v2 configuration models for experiment setup.

All nested config models use Pydantic BaseModel with Field() constraints.
The top-level ExperimentConfig uses pydantic-settings BaseSettings for
layered configuration from YAML files, environment variables, and CLI args.
Invalid configs fail at load time, not during an experiment.
Load from YAML with load_config().
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    CliSettingsSource,
    SettingsConfigDict,
    YamlConfigSettingsSource,
)

from hapticore.core.distributions import format_distribution_error, parse_distribution


class HapticoreBaseModel(BaseModel):
    """Base for every nested config model: unknown keys fail at load time."""

    model_config = ConfigDict(extra="forbid")


class ZMQConfig(HapticoreBaseModel):
    """ZeroMQ socket addresses."""

    event_pub_address: str = "ipc:///tmp/hapticore_events"
    haptic_state_address: str = "ipc:///tmp/hapticore_haptic_state"
    haptic_command_address: str = "ipc:///tmp/hapticore_haptic_cmd"
    display_event_address: str = "ipc:///tmp/hapticore_display_events"
    sync_event_address: str = "ipc:///tmp/hapticore_sync_events"
    transport: str = "ipc"


class ArrayConfig(HapticoreBaseModel):
    """One implanted electrode array.

    ``name`` becomes the array's NWB electrode group. ``first_channel`` and
    ``n_channels`` give the contiguous range of Ripple front-end channels the
    array is wired to.
    """

    name: str = Field(..., min_length=1, description="Array name, e.g. 'M1'")
    location: str = Field(
        ..., min_length=1, description="Brain area, e.g. 'primary motor cortex'",
    )
    hemisphere: Literal["left", "right"]
    device: str = Field(
        ..., min_length=1,
        description="Device description, e.g. 'Blackrock Utah array, 96 channels'",
    )
    first_channel: int = Field(..., ge=1, description="First Ripple front-end channel")
    n_channels: int = Field(..., ge=1, description="Number of contiguous channels")

    @property
    def last_channel(self) -> int:
        """Last channel of the range (inclusive)."""
        return self.first_channel + self.n_channels - 1


_BINOMIAL_PATTERN = re.compile(r"[A-Z][a-z]+ [a-z]+")


class SubjectConfig(HapticoreBaseModel):
    """Subject/animal information, including the metadata NWB and DANDI need."""

    subject_id: str = Field(..., min_length=1, description="Subject identifier")
    species: str = Field(
        default="Macaca mulatta",
        description="Binomial species name: capitalized genus, lowercase species",
    )
    sex: Literal["M", "F", "U", "O"] = Field(
        default="U", description="NWB sex: male, female, unknown, or other",
    )
    date_of_birth: datetime.date | None = None
    arrays: list[ArrayConfig] = Field(default_factory=list)

    @field_validator("species")
    @classmethod
    def _species_is_binomial(cls, value: str) -> str:
        if not _BINOMIAL_PATTERN.fullmatch(value):
            raise ValueError(
                f"species must be a binomial like 'Macaca mulatta' "
                f"(capitalized genus, one space, lowercase species), got {value!r}"
            )
        return value

    @model_validator(mode="after")
    def _arrays_are_distinct(self) -> Self:
        names: set[str] = set()
        for array in self.arrays:
            if array.name in names:
                raise ValueError(f"duplicate array name {array.name!r}")
            names.add(array.name)
        ordered = sorted(self.arrays, key=lambda a: a.first_channel)
        for prev, nxt in zip(ordered, ordered[1:], strict=False):
            if nxt.first_channel <= prev.last_channel:
                raise ValueError(
                    f"arrays {prev.name!r} (channels {prev.first_channel}-"
                    f"{prev.last_channel}) and {nxt.name!r} (channels "
                    f"{nxt.first_channel}-{nxt.last_channel}) have overlapping channels"
                )
        return self


class LabConfig(HapticoreBaseModel):
    """Lab identity, loaded from the installation's ``lab.yaml``."""

    institution: str = Field(..., min_length=1)
    lab: str = Field(..., min_length=1)


class DhdConfig(HapticoreBaseModel):
    """Delta.3 haptic client settings.

    Used when ``HapticConfig.backend == 'dhd'``. The client connects to a
    running C++ haptic server via ZMQ; addresses live in ``ZMQConfig``.
    These fields tune the client's command and heartbeat behavior, the
    server's force/rate parameters (passed through when the factory
    spawns the server), and let the factory spawn the server itself
    (auto_start=True, the default).
    """

    force_limit_n: float = Field(
        default=20.0, gt=0, le=40.0, description="Maximum force in Newtons"
    )
    publish_rate_hz: float = Field(
        default=200.0, gt=0, le=1000.0,
        description="Rate at which to publish haptic state updates",
    )
    heartbeat_interval_s: float = Field(
        default=0.2, gt=0.0, lt=0.5,
        description="Heartbeat period in seconds. Must be strictly less "
                    "than the server's 500 ms watchdog timeout.",
    )
    command_timeout_ms: int = Field(
        default=1000, gt=0,
        description="Timeout in milliseconds for a single command round-trip.",
    )
    auto_start: bool = Field(
        default=True,
        description="If no server is detected at the configured ZMQ "
                    "addresses, spawn one from server_binary (or the "
                    "HAPTICORE_HAPTIC_SERVER_BIN environment variable). "
                    "If a server is already running, the factory always "
                    "attaches and leaves it running on exit, regardless "
                    "of this flag. Set to False to enforce that someone "
                    "explicitly started the server (i.e. fail loudly "
                    "instead of spawning).",
    )
    server_binary: Path | None = Field(
        default=None,
        description="Path to the haptic_server binary. Used only when "
                    "auto_start=True and the HAPTICORE_HAPTIC_SERVER_BIN "
                    "environment variable is not set. The env var takes "
                    "precedence so rig-specific paths can be overridden "
                    "without editing config files.",
    )
    startup_timeout_s: float = Field(
        default=20.0, gt=0,
        description="Maximum time to wait for a spawned server's first "
                    "state message (probe to pass). The default covers "
                    "the slow path where the device requires fresh "
                    "calibration on power-on (~5–10 s on the delta.3) "
                    "with margin.",
    )
    mouse_input: bool = Field(
        default=False,
        description="Drive the mock haptic server from mouse cursor position. "
                    "When True, the CLI creates a mouse position queue, the "
                    "display process reads PsychoPy mouse input into it, and "
                    "a MouseBridge thread forwards positions to the server as "
                    "set_mock_position / set_mock_velocity commands. Requires "
                    "display.backend='psychopy'.",
    )
    effector_mass_kg: float | None = Field(
        default=None,
        gt=0.0,
        allow_inf_nan=False,
        description="End-effector mass in kg for gravity compensation. "
                    "Set this when using a modified end-effector (e.g. with "
                    "a safety shield). When None, the SDK uses its built-in "
                    "default for the stock end-effector.",
    )
    auto_calibrate: bool = Field(
        default=True,
        description="Run the device's DRD auto-calibration at server startup. "
                    "True for the delta.3, which requires calibration once per "
                    "power-on. Set False for devices whose SDK rejects "
                    "drdAutoInit() (e.g. the Novint Falcon), where the attempt "
                    "would abort startup. Passed to the server as "
                    "--no-calibrate when False.",
    )
    gravity_compensation: bool = Field(
        default=True,
        description="Enable the SDK's host-side gravity compensation. True for "
                    "the delta.3, whose handle sags without it. Set False for "
                    "devices that don't implement dhdSetGravityCompensation(). "
                    "Passed to the server as --no-gravity-comp when False.",
    )

    @model_validator(mode="after")
    def _check_effector_mass_requires_gravity_comp(self) -> Self:
        if self.effector_mass_kg is not None and not self.gravity_compensation:
            raise ValueError(
                "effector_mass_kg is only used by the SDK's gravity "
                "compensation, which is disabled by gravity_compensation=False. "
                "Remove effector_mass_kg or enable gravity_compensation."
            )
        return self


class HapticConfig(HapticoreBaseModel):
    """Haptic interface configuration."""

    backend: Literal["dhd", "mock"] = "mock"

    dhd: DhdConfig | None = None

    @model_validator(mode="after")
    def _populate_selected_backend(self) -> Self:
        if self.backend == "dhd" and self.dhd is None:
            self.dhd = DhdConfig()
        return self


class DisplayConfig(HapticoreBaseModel):
    """Visual display configuration."""

    backend: Literal["psychopy", "mock"] = "mock"

    resolution: tuple[int, int] = (1920, 1080)
    refresh_rate_hz: int = Field(default=60, gt=0, le=240)
    monitor_distance_cm: float = Field(default=50.0, gt=0)
    monitor_width_cm: float = Field(default=53.0, gt=0, description="Physical screen width in cm")
    background_color: list[float] = Field(default_factory=lambda: [0.0, 0.0, 0.0])
    photodiode_enabled: bool = Field(
        default=True, description="Enable photodiode timing patch"
    )
    photodiode_corner: str = Field(
        default="bottom_left",
        pattern=r"^(bottom_left|bottom_right|top_left|top_right)$",
        description="Screen corner for photodiode patch",
    )
    cursor_radius: float = Field(default=0.005, gt=0, description="Cursor radius in meters")
    cursor_color: list[float] = Field(
        default_factory=lambda: [1.0, 1.0, 1.0], description="Cursor RGB color"
    )
    cursor_visible: bool = Field(default=True, description="Whether cursor is drawn")
    cursor_interpolation: bool = Field(
        default=False, description="Interpolate cursor position between haptic state updates"
    )
    display_scale: float = Field(
        default=1.0,
        description="Workspace scale factor (dimensionless, meters→meters). "
        "1.0 = haptic workspace maps 1:1 onto display workspace. "
        "2.0 = everything appears twice as large on screen.",
    )
    display_offset: list[float] = Field(
        default_factory=lambda: [0.0, 0.0],
        description="Display offset in meters [x, y] for co-location calibration",
    )
    screen: int = Field(
        default=0, ge=0,
        description="Monitor index for PsychoPy window placement (0-based). "
                    "On Linux/X11, use 'xrandr' to identify monitor indices. "
                    "In Zaphod multi-screen setups, screen 0 is the control-room "
                    "monitor and screen 1 is the rig monitor.",
    )
    window_gui: bool = Field(
        default=False,
        description="Allow the window manager's title bar and borders on the window. "
                    "True allows dragging the window or seeing its title bar for debugging. "
                    "False for a clean and locked borderless display."
    )
    mirror_horizontal: bool = Field(
        default=False,
        description="Mirror the rendered image across the vertical axis. Use "
                    "when the subject views the monitor via a canted mirror that "
                    "reflects the image left-right. See docs/rig-setup.md.",
    )
    mirror_vertical: bool = Field(
        default=False,
        description="Mirror the rendered image across the horizontal axis.",
    )


EventCodeByte = Literal["low", "high"]
ScoutInputRole = Literal["sync", "camera_strobe", "reward", "photodiode"]
ScoutInput = Literal[1, 2, 3, 4]


class RippleRecordingConfig(HapticoreBaseModel):
    """Ripple Grapevine recording-control settings.

    Controls the xipppy connection used to start and stop Trellis
    recording via ``trial()`` and to read digital inputs (where the
    Teensy's event strobe and sync pulses land). Sync-pulse and event-code
    *generation* are the Teensy's responsibility (ADR-013); this config
    covers only the recording side.
    """

    use_tcp: bool = Field(
        default=False,
        description="Connect in TCP mode. Must match the network mode of the Ripple "
                    "processor and Trellis; UDP is Ripple's default.",
    )
    operator_id: int = Field(
        default=129, ge=0, le=255,
        description="Trellis operator address (last octet of Trellis IPv4).",
    )
    auto_stop_time_s: int = Field(
        default=7200, ge=0,
        description="Safety auto-stop in seconds. 0 = disabled. "
                    "Prevents runaway recordings if stop_recording never arrives.",
    )
    trellis_data_dir: str = Field(
        default="data",
        description="Base directory for Trellis recording files, as a path "
                    "on the machine running Trellis. When Trellis is co-located "
                    "on the rig (Linux), this is a normal Linux path. When "
                    "Trellis runs on a separate Windows PC, this is a Windows "
                    "path (e.g. 'C:\\\\Users\\\\Trellis\\\\dataFiles'). "
                    "SessionManager (Phase 5C) combines this with the session "
                    "subdirectory to build file_name_base for xipppy.trial().",
    )
    event_code_byte: EventCodeByte = Field(
        default="high",
        description="Which byte of the Scout's 16-bit parallel word carries the "
                    "Teensy's 8 event-code bits. Teensy bit k sets parallel-word "
                    "bit k for 'low' (Grapevine input D(k+1)), or bit k+8 for "
                    "'high' (input D(k+9)). Must match the rig's D-sub cable. "
                    "See docs/adr/020-ripple-event-code-byte.md.",
    )
    sma_inputs: dict[ScoutInputRole, ScoutInput] = Field(
        default_factory=dict,
        description="Which Scout SMA input (1-4) carries each signal, e.g. "
                    "{sync: 1}. Declare only inputs that are wired. No two "
                    "roles may share an input. Receipts carry the map via "
                    "config_snapshot so a recording can be decoded from its "
                    "receipt alone.",
    )

    @model_validator(mode="after")
    def _check_sma_inputs_unique(self) -> Self:
        by_input: dict[int, list[str]] = {}
        for role, input_number in self.sma_inputs.items():
            by_input.setdefault(input_number, []).append(role)
        for number, roles in by_input.items():
            if len(roles) > 1:
                raise ValueError(
                    f"sma_inputs: roles {sorted(roles)} share Scout input "
                    f"{number}; each input can carry only one signal."
                )
        return self


class RecordingConfig(HapticoreBaseModel):
    """Neural recording configuration.

    Presence of a nested block indicates the corresponding system is in use
    for this session; ``None`` (default) means not in use.
    """

    save_dir: Path = Field(default=Path("data"))
    granularity: Literal["session", "block", "trial"] = "session"
    data_logging_enabled: bool = Field(
        default=True,
        description="Write behavioral events (TSV) and haptic state "
                    "(binary) to the session's behavior/ directory during "
                    "recording.",
    )
    ripple: RippleRecordingConfig | None = None


class TaskConfig(HapticoreBaseModel):
    """Behavioral task configuration."""

    task_class: str = Field(
        ...,
        description="Dotted path to task class, e.g. 'hapticore.tasks.center_out.CenterOutTask'",
    )
    params: dict[str, Any] = Field(default_factory=dict)
    conditions: list[dict[str, Any]] = Field(default_factory=list)
    block_size: int = Field(default=20, gt=0)
    # None means open-ended (run until request_stop is called). When an integer
    # is provided Pydantic enforces gt=0; the constraint is not applied to None.
    num_blocks: int | None = Field(default=10, gt=0)
    randomization: str = Field(
        default="pseudorandom", pattern=r"^(pseudorandom|sequential|latin_square)$"
    )
    seed: int | None = Field(
        default=None,
        ge=0,
        lt=2**32,
        description="Session seed. None means SessionManager draws one from OS "
                    "entropy and records it in the receipts' config_snapshot.",
    )

    @field_validator("params")
    @classmethod
    def _check_distribution_specs(cls, params: dict[str, Any]) -> dict[str, Any]:
        """Validate every mapping-valued param as a distribution (ADR-018).

        Valid specs stay plain dicts so the config remains JSON-native.
        """
        for name, value in params.items():
            if not isinstance(value, Mapping):
                continue
            try:
                parse_distribution(value)
            except ValidationError as exc:
                details = format_distribution_error(exc)
                raise ValueError(
                    f"task.params.{name} is not a valid distribution spec: "
                    f"{details}. Config layers merge mappings key by key, so "
                    f"some keys of this spec may come from a lower layer (for "
                    f"example, an inherited key the new type doesn't accept, "
                    f"inherited weights that no longer match an overridden "
                    f"values, or an overridden high below an inherited low)."
                ) from exc
        return params


class TeensyConfig(HapticoreBaseModel):
    """Teensy 4.1 sync hub settings.

    Used when ``SyncConfig.backend == 'teensy'``. The Teensy 4.1 is
    the centralized hardware timing source for all rig TTL signals —
    sync pulse, camera trigger, event codes, and reward. See ADR-013.
    """

    port: str = "/dev/ttyACM0"
    baud: int = Field(default=115200, gt=0)


class SyncConfig(HapticoreBaseModel):
    """Sync backend settings.

    Backend-specific knobs are nested under ``teensy``. When the
    ``teensy`` backend is selected, the nested block is auto-populated
    with defaults if not provided explicitly, so the config is always
    internally consistent after validation. See ADR-013 (Teensy sync hub)
    for why Teensy is the sole hardware sync source.
    """

    backend: Literal["mock", "teensy"] = "mock"
    camera_trigger_rate_hz: int = Field(
        default=60, ge=1, le=500,
        description="Camera frame-trigger rate in Hz. SyncProcess sends "
                    "C<rate> before T1 on start_camera_trigger. The range "
                    "matches what the firmware accepts.",
    )
    teensy: TeensyConfig | None = None

    @model_validator(mode="after")
    def _populate_selected_backend(self) -> Self:
        if self.backend == "teensy" and self.teensy is None:
            self.teensy = TeensyConfig()
        return self


class DashboardConfig(HapticoreBaseModel):
    """Configuration for the control-room monitoring dashboard.

    Presence of this block in the rig config enables the workspace mirror.
    When ``None`` (the default in ``ExperimentConfig``), no dashboard is
    launched.  When present, ``SessionManager`` starts a
    ``WorkspaceMirrorProcess`` on the configured screen.
    """

    screen: int = Field(
        default=0, ge=0,
        description="Monitor index for the workspace mirror window (0-based). "
                    "Typically 0 (control-room monitor) in a Zaphod dual-screen setup.",
    )
    resolution: tuple[int, int] = (1920, 1080)
    background_color: list[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0],
    )
    window_gui: bool = Field(
        default=True,
        description="Allow the window manager's title bar and borders on the window. "
                    "True allows dragging the window or seeing its title bar for debugging. "
                    "False for a clean and locked borderless display."
    )
    mirror_horizontal: bool = Field(
        default=False,
        description="Mirror the workspace view horizontally. Default False: "
                    "experimenter sees the workspace as the hand moves (rightward "
                    "hand = rightward cursor), NOT as the subject sees it through "
                    "the canted mirror.",
    )
    trail_length: int = Field(
        default=40, ge=0, le=200,
        description="Number of past positions to show in the position trail. "
                    "At 200 Hz haptic state, 40 samples is approx 200 ms.",
    )
    trail_color: list[float] = Field(
        default_factory=lambda: [0.3, 0.8, 1.0],
        description="RGB color for the position trail dots.",
    )
    force_arrow_scale: float = Field(
        default=0.01, gt=0,
        description="Meters of arrow length per Newton of force. "
                    "At 0.01, a 5 N force produces a 5 cm arrow.",
    )
    force_arrow_color: list[float] = Field(
        default_factory=lambda: [1.0, 0.3, 0.3],
        description="RGB color for the force vector arrow.",
    )
    status_enabled: bool = Field(
        default=True,
        description="Launch the Qt status dashboard window showing state machine "
                    "and trial/block progress. Set to False to disable the status "
                    "dashboard.",
    )


class AudioConfig(HapticoreBaseModel):
    """Audio cue playback configuration.

    ``backend`` and ``device`` are rig-level settings; ``cues`` maps
    logical cue names to audio file paths and is typically set in the
    experiment config.  Paths are resolved relative to the current
    working directory (the project root when launched via ``hapticore
    run``).
    """

    backend: Literal["sounddevice", "mock"] = "mock"
    device: str | int | None = Field(
        default=None,
        description="PortAudio output device name or index. "
                    "None uses the system default.",
    )
    cues: dict[str, str] = Field(
        default_factory=dict,
        description="Map of cue names to audio file paths "
                    "(WAV, FLAC, OGG). Paths relative to project root.",
    )


class ExperimentConfig(BaseSettings):
    """Top-level experiment configuration.

    Composes all sub-configurations. Uses pydantic-settings for layered
    configuration from YAML files, environment variables (HAPTICORE_ prefix,
    __ delimiter), and CLI arguments.

    Load from YAML with load_config().
    """

    model_config = SettingsConfigDict(
        env_prefix="HAPTICORE_",
        env_nested_delimiter="__",
        extra="forbid",
        nested_model_default_partial_update=True,
        cli_parse_args=False,
    )

    experiment_name: str
    experimenter: list[str] = Field(
        default_factory=list,
        description="Experimenter names written 'Last, First', as NWB expects",
    )
    description: str = ""
    lab: LabConfig | None = None
    subject: SubjectConfig
    haptic: HapticConfig = Field(default_factory=HapticConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)
    task: TaskConfig
    sync: SyncConfig = Field(default_factory=SyncConfig)
    zmq: ZMQConfig = Field(default_factory=ZMQConfig)
    dashboard: DashboardConfig | None = None
    audio: AudioConfig = Field(default_factory=AudioConfig)


def load_config(
    *yaml_paths: str | Path,
    overrides: dict[str, Any] | None = None,
    cli_parse_args: bool | list[str] | tuple[str, ...] | None = None,
) -> ExperimentConfig:
    """Load experiment config from layered YAML files.

    Files are merged left-to-right (later files override earlier ones).
    Environment variables (HAPTICORE_ prefix, __ delimiter) override YAML values.
    CLI arguments override everything when ``cli_parse_args`` is set.

    Priority order (highest wins first):

    1. CLI arguments (if cli_parse_args is set)
    2. Constructor kwargs (overrides dict)
    3. Environment variables (HAPTICORE_ prefix, __ delimiter)
    4. YAML files (layered with deep merge, later files win)
    5. Field defaults in the Pydantic models

    Typical usage::

        config = load_config(
            "configs/rig/default.yaml",
            "configs/subject/example_subject.yaml",
            "configs/experiments/center_out.yaml",
        )

    A single flat YAML file also works::

        config = load_config("configs/example_config.yaml")

    Args:
        *yaml_paths: YAML file paths, merged left-to-right.
        overrides: Dict of keyword overrides (highest priority after CLI).
        cli_parse_args: If truthy, parse CLI arguments via pydantic-settings.
    """
    yaml_file_list = [str(Path(p)) for p in yaml_paths]
    init_kwargs: dict[str, Any] = overrides or {}

    class _ConfigWithSources(ExperimentConfig):
        """Dynamic subclass with customised settings sources.

        Uses the public ``settings_customise_sources`` hook to inject
        YAML file paths and CLI args at runtime.
        """

        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: Any,
            env_settings: Any,
            dotenv_settings: Any,
            file_secret_settings: Any,
            **kwargs: Any,
        ) -> tuple[Any, ...]:
            sources: list[Any] = []

            if cli_parse_args:
                sources.append(
                    CliSettingsSource(
                        settings_cls, cli_parse_args=cli_parse_args,
                    ),
                )

            sources.append(init_settings)
            sources.append(env_settings)

            if yaml_file_list:
                sources.append(
                    YamlConfigSettingsSource(
                        settings_cls,
                        yaml_file=yaml_file_list,
                        deep_merge=True,
                    ),
                )

            return tuple(sources)

    return _ConfigWithSources(**init_kwargs)


def load_session_config(
    *,
    rig: str | Path,
    subject: str | Path,
    experiment: str | Path,
    lab: str | Path | None = None,
    extra: Sequence[str | Path] = (),
    overrides: dict[str, Any] | None = None,
    cli_parse_args: bool | list[str] | tuple[str, ...] | None = None,
) -> ExperimentConfig:
    """Load a complete session config with all required layers.

    This is the primary entry point for real experiment sessions.
    All parameters are keyword-only to prevent accidentally omitting or
    mis-ordering a config file.

    For flexible or testing use, use ``load_config(*yaml_paths)`` directly.

    Args:
        rig: Path to rig config YAML (haptic, display, sync, ZMQ settings).
        subject: Path to subject config YAML (subject_id, species, sex, date_of_birth, arrays).
        experiment: Path to experiment config YAML
            (experiment_name + task: {task_class, params, conditions}).
        lab: Optional path to the lab config YAML (``lab:`` block with
            institution and lab). It merges before every other layer, so the
            order is lab, rig, subject, experiment, extra, then overrides.
        extra: Additional YAML files merged on top (later files win). Pass as a
            list or tuple, e.g. ``extra=["configs/overrides.yaml"]``.
        overrides: Dict of keyword overrides (highest priority after CLI).
        cli_parse_args: If truthy, parse CLI arguments via pydantic-settings.
    """
    layers = [] if lab is None else [lab]
    return load_config(
        *layers, rig, subject, experiment, *extra,
        overrides=overrides, cli_parse_args=cli_parse_args,
    )
