# Hapticore Architecture

## Overview

Hapticore is a three-tier system for primate neurophysiology experiments involving haptic interaction, visual stimuli, and neural recording. The tiers are separated by timing requirements: sub-millisecond hardware real-time, 1–17 ms soft real-time task control, and 10–100 ms recording and analysis.

```
┌────────────── TIER 1: HARD REAL-TIME (sub-ms) ──────────────┐
│                                                               │
│  C++ Haptic Server (4 kHz)         Teensy Sync (µs-precise)  │
│  - Force Dimension DHD SDK         - TTL event codes          │
│  - Parameterized force fields      - 1 Hz sync square wave    │
│  - Box2D physics for collisions    - Serial from Python       │
│  - Safety retract (ADR-019)        - To Ripple + SpikeGLX     │
│  - ZMQ PUB: state at 200 Hz        - Reward TTL               │
│  - ZMQ ROUTER: commands            - 30-120 Hz Camera trigger │
│                                                               │
│  Ripple Code-on-the-Box (optional)                            │
│  - Closed-loop stim on NIP RT Linux                           │
│  - Configured via xipppy from Tier 2                          │
└──────────────────┬────────────────────┬───────────────────────┘
                   │ ZMQ (ipc://)       │ USB Serial
┌──────────────────▼────────────────────▼───────────────────────┐
│           TIER 2: SOFT REAL-TIME TASK CONTROL (1-17 ms)       │
│                                                               │
│  TaskController process          DisplayProcess               │
│  - transitions state machine     - PsychoPy (OpenGL main thr) │
│  - TrialManager (conditions,     - ZMQ SUB: state + display   │
│    blocks, randomization)        - Frame-locked rendering     │
│  - TimerManager (monotonic)      - Photodiode trigger         │
│  - ZMQ PUB: events                                            │
│  - ZMQ DEALER: haptic commands                                │
│                                                               │
│  SyncProcess                     HapticClientProcess          │
│  - Teensy serial wrapper         - ZMQ SUB: haptic state      │
│  - Event code translation        - ZMQ DEALER: commands       │
│  - Camera/sync TTL commands      - Bridges C++ ↔ Python       │
└──────────────────┬────────────────────────────────────────────┘
                   │ ZMQ PUB-SUB
┌──────────────────▼────────────────────────────────────────────┐
│            TIER 3: RECORDING & ANALYSIS (10-100 ms)           │
│                                                               │
│  RippleProcess           SpikeGLXProcess      DataLoggerProcess│
│  - xipppy API            - SpikeGLX SDK       - ZMQ SUB       │
│  - Start/stop recording  - Start/stop run     - Events TSV     │
│  - NEV/NS* files         - Binary files       - Haptic msgpack │
│                                                               │
│  Camera recording                                             │
│  - separate repository                                        │
│  - H.264 video                                                │
│  - Timestamp CSVs                                             │
│                                                               │
│  Ripple + SpikeGLX record the Teensy 1 Hz sync.               │
│  Camera 1 strobe feeds Ripple for frame-to-neural alignment.  │
│  8-bit event codes land in both neural streams (ADR-014).     │
│                                                               │
└───────────────────────────────────────────────────────────────┘
```

## Tier 1: Hardware

### C++ haptic server

The haptic server is a standalone C++ executable with three threads.

**Haptic thread** (SCHED_FIFO priority 80, pinned CPU core): Runs at 4 kHz. Each tick: read device position/velocity via `dhdGetPosition()`/`dhdGetLinearVelocity()` → evaluate the active `ForceField::compute(pos, vel, dt)` → clamp forces to device limits → apply via `dhdSetForce()` → write state to a triple buffer. Uses `clock_nanosleep()` for precise timing and `mlockall()` to prevent page faults. Note: the SDK transparently adds gravity compensation forces on top of the application's force vector inside `dhdSetForce()`. The force computed by `ForceField::compute()` represents the task-level force only; the actual force applied to the device includes gravity compensation computed by the SDK based on the current joint configuration.

**Publisher thread**: Reads latest state from the triple buffer at a configurable rate (default 200 Hz). Serializes with msgpack (named keys via `MSGPACK_DEFINE_MAP`). Sends on ZMQ PUB socket.

**Command thread**: Listens on ZMQ ROUTER socket. Deserializes incoming commands, atomically swaps force field parameters into the haptic thread's parameter buffer. Never blocks the haptic thread.

**Force fields** inherit from a `ForceField` base class:
- `NullField`: F = 0 (safe default)
- `SpringDamperField`: F = −K(pos − center) − B·vel
- `ConstantField`: F = constant vector
- `WorkspaceLimitField`: spring forces at boundaries
- `ChannelField`: spring damper field along one or two dimensions
- `CartPendulumField`: virtual-coupling simulation of cup-and-ball dynamics. The device connects to a simulated cart through a spring-damper coupler; the cart-pendulum ODE is integrated internally with RK4. Virtual mass lives entirely in the simulation, avoiding the instability of direct F=M·a rendering. Returns coupling force to the device.
- `PhysicsField`: wraps a Box2D world for rigid-body dynamics and collision (see ADR-007). Supports polygons, circles, revolute/prismatic joints, and static obstacles. Used for tasks involving collisions (e.g., Tetris-like block placement, air hockey) and underactuated dynamics (e.g., pivoted rod navigation). The monkey controls a kinematic body; Box2D computes reaction forces from contacts and constraints.
- `CompositeField`: sum of multiple fields

**Safety**: force clamping every tick, communication timeout (revert to NullField + damping if no heartbeat in 500 ms), maximum stiffness enforcement, auto-calibration at startup (with `--no-calibrate` override). Handle-release safety, a retract glide triggered by the handle input the Teensy reads, is planned; see ADR-019.

**Key design principle**: Python never sends raw force values. Python sends *field parameters* (spring constant, target position, pendulum length, or a full physics world specification). The C++ thread evaluates forces at 4 kHz using these parameters. This decouples the 4 kHz control rate from the ~100 Hz Python rate. See ADR-002 for rationale.

**Dependencies**: Force Dimension SDK (DHD for haptic control, DRD for startup calibration), Box2D v3.0 (via CPM.cmake), cppzmq, msgpack-cxx, pthreads/rt.

#### Device type and mass rendering constraint
 
The Force Dimension delta.3 is an **impedance-type** haptic device: it measures position/velocity (via encoders) and commands force (via back-drivable actuators). This contrasts with **admittance-type** devices (e.g., the FCS HapticMaster used for the original cart-pendulum task), which measure force and command position. Impedance devices excel at rendering springs, dampers, and free-space motion but cannot stably render large virtual masses through direct `F = M·a` feedback — double-differentiating sampled position data to estimate acceleration amplifies noise catastrophically at 4 kHz, and the passivity-guaranteed renderable mass is orders of magnitude below what tasks like the cart-pendulum require.
 
This constraint is why force fields that involve virtual inertia (e.g., `CartPendulumField`) use a **virtual coupling** architecture: the dynamics are simulated internally and connected to the physical device through a spring-damper coupler. The device only ever renders spring and damper forces, which are well within its stability envelope. See ADR-010 for the full rationale and literature references.

### Teensy 4.1 sync hub
 
A Teensy 4.1 microcontroller serves as the centralized timing hub for the entire rig, generating all TTL sync and trigger signals from a single crystal oscillator. It is connected to the haptic control rig via USB serial and controlled by Hapticore's `SyncProcess`.
 
#### Output signals
 
| Signal (`pins.h` name) | Rate | Destination |
|---|---|---|
| Camera frame trigger (`CAMERA_TRIGGER`) | 30–120 Hz | All 5 cameras, Line 3 (parallel wired) |
| Cross-system sync (`SYNC_PULSE`) | 1 Hz, 50% duty cycle | BNC T-split → Ripple Scout Digital I/O BNC input + SpikeGLX-side digital input (planned) |
| Behavioral event code (`EVENT_CODE_BIT0`–`BIT7` + `EVENT_CODE_STROBE`) | On demand | 25-pin D-sub → Ripple Scout parallel digital input, plus a parallel 9-conductor run to the SpikeGLX-side acquisition hardware (planned) |
| Reward TTL (`REWARD`) | On demand | Solenoid driver circuit |

Pin numbers are defined only in `firmware/teensy/src/pins.h`. For the pin map and step-by-step wiring tests, see `docs/teensy-bringup.md`.

The 1 Hz sync uses one Teensy output pin split to both recording systems with a BNC T-connector, so both systems see identical edge timing with zero inter-pin skew. Event codes are 8 data lines plus a strobe, wired to Ripple's parallel input and in parallel to the SpikeGLX side, so both systems record each code at the same strobe edge (ADR-014).
 
#### Serial protocol
 
`SyncProcess` sends ASCII commands over USB serial:
- `S1` / `S0` — start/stop 1 Hz sync pulse generation
- `C<rate>` — set camera trigger rate (e.g., `C60` for 60 Hz)
- `T1` / `T0` — start/stop camera trigger generation
- `E<code>` — emit a behavioral event code (8-bit parallel, per ADR-014)
- `R<duration_ms>` — pulse reward TTL for specified duration; ignored while a reward is already in progress

Every line `SyncProcess` writes, including the `S0` and `T0` it sends on shutdown, goes through one write method. Right after the write returns, it publishes a `TeensyCommand` (`timestamp` from `time.monotonic()`, a `sequence` counter from 0 so gaps reveal dropped messages, and the `command` without its newline) on the `b"event"` topic of a dedicated `sync_event_address` PUB socket, plus a `SyncHeartbeat` every 100 ms so subscribers can prove the subscription is live. `DataLoggerProcess` writes each `TeensyCommand` to `{prefix}_teensy_commands.tsv`; heartbeats are never written. Offline alignment matches each `E` line to its strobe in the neural recording. A session without a `SyncProcess` (mock sync) gets a header-only file.

#### Firmware location
 
Teensy firmware lives in `hapticore/firmware/teensy/` and builds with PlatformIO, which pixi installs (see `firmware/teensy/README.md`). The firmware, event code definitions, and `SyncProcess` are maintained together in the monorepo because they share message schemas and must evolve atomically (see ADR-006, ADR-013).
 
#### Hardware notes
 
- Teensy 4.1 outputs 3.3V logic. Blackfly S Line 3 input threshold is 2.6V — direct connection works. Ripple Scout and NI-DAQ LVTTL inputs accept 3.3V (TTL high threshold is 2.0V). If any downstream device requires 5V, add a 74AHCT125 level-shifting buffer.
- Camera trigger uses a hardware IntervalTimer (PIT-based, ~6.67 ns resolution) for jitter-free pulse generation independent of serial command processing.
- The 1 Hz sync also uses a hardware timer, not a software delay loop.

### Camera subsystem (separate repository)
 
Five synchronized Blackfly S cameras capture markerless motion data for 3D pose estimation. The camera system runs on a **dedicated camera PC** and is maintained in a separate repository (see ADR-012). It has no runtime coupling to Hapticore — the integration is purely through hardware sync signals and post-hoc file alignment.
 
#### Hardware trigger architecture
 
All five Blackfly S cameras operate in external trigger mode. The Teensy sync hub emits a single frame-trigger signal (30–120 Hz, configurable per session) that is wired in parallel to Line 3 of every camera. Every rising edge captures one frame on all five cameras simultaneously. Inter-camera synchronization is therefore a hardware property — sub-microsecond by construction, because all cameras receive the same physical edge.

Because the five cameras are hardware-locked by the shared trigger, one return signal to the neural recording is sufficient to anchor camera timing in neural time. Camera 1's exposure-active strobe (Line 1 or Line 2, configured in Spinnaker) is wired back to a Ripple Scout SMA input and produces one neural-side pulse per captured frame. The Spinnaker hardware frame counter on the camera PC remains the authoritative source for per-camera drop detection; the neural-side strobe loopback provides alignment, not redundant drop detection.

Camera-PC clock to neural-clock alignment uses the strobe loopback itself: each captured frame has a Spinnaker timestamp on the camera PC and a strobe edge on Ripple, and a linear fit of paired timestamps maps between the two clocks. The 1 Hz cross-system sync is not separately wired to the camera PC — it does not need to be, because the per-frame strobe pairs already over-determine the clock mapping at 30–120 Hz.
 
#### Interface contract
 
The camera system writes:
- Per-camera compressed video files (H.264 NVENC)
- Per-camera timestamp CSVs with columns: `frame_number`, `hardware_timestamp`, `system_timestamp`, `exposure_time_us`
- A session metadata JSON with camera serial numbers, resolution, frame rate, trigger source, and Spinnaker SDK version
These files are placed in a session directory following the same naming convention as Hapticore's session data. Post-hoc alignment pairs each camera frame's Spinnaker timestamp with its strobe edge on Ripple, producing a linear map between the camera PC's clock and neural time.

## Tier 2: Python task control

### Inter-process communication

All processes communicate via ZeroMQ with msgpack serialization. See ADR-001 for rationale.

- **Event distribution** (PUB-SUB): One-to-many broadcast. The TaskController publishes state transitions and trial events. Multiple subscribers (DisplayProcess, SyncProcess, RecordingProcesses) each receive a copy. Topic-filtered multipart messages: `[topic_bytes, msgpack_payload]`.
- **Command/response** (DEALER-ROUTER): Point-to-point. TaskController sends commands to the haptic server (set force field, move to position). Asynchronous—DEALER doesn't block waiting for reply.
- **Transport**: `ipc://` by default for same-machine (15–30 µs latency). `tcp://` available for cross-machine.

### Task controller

The `TaskController` process is the experiment orchestrator. It creates a `transitions.Machine` from the task's declared STATES and TRANSITIONS, wires `on_enter_<state>`/`on_exit_<state>` callbacks, and runs a main loop that polls ZeroMQ for haptic state and dispatches state machine triggers. Every state transition publishes an event on the bus. Every state entry sends the state's declared code from `STATE_CODES` through `sync.send_event_code()`, and the `StateTransition` it publishes carries the same code (ADR-022). A rejected or unanswered `set_force_field` ends the trial with outcome `field_error`. Three such trials in a row, or one unanswered command, stop trials (ADR-024). The production path selects between `HapticClient` (real delta.3, and mock C++ server for laptop development with `dhd.mouse_input=True`) and `MockHapticInterface` (CI/simulation) via the `backend` field of `HapticConfig`, using the `make_haptic_interface()` factory in `hapticore.haptic`. Laptop development uses `backend=dhd` with `dhd.mouse_input=True`, which starts a `MouseBridge` thread forwarding mouse positions to the mock C++ server. Both `HapticClient` and all mock interfaces satisfy the `HapticInterface` Protocol. The display path is selected analogously: `DisplayConfig.backend` chooses between `psychopy` (real `DisplayProcess` + `DisplayClient`) and `mock` (in-process `MockDisplay`), via the `make_display_interface()` factory in `hapticore.display`. The audio path is **in-process**: `AudioConfig.backend` chooses between `sounddevice` (real `AudioPlayer`) and `mock` (in-process `MockAudio`), via `make_audio_interface()` in `hapticore.audio`. Audio has no subprocess or ZMQ topic — `play_cue()` is a direct method call in the `TaskController` process that submits the pre-loaded buffer to PortAudio and returns immediately while the callback thread handles output.

**Hardware interface summary:**

| Interface | Protocol | Real backend | Mock backend | Transport |
|-----------|----------|-------------|-------------|-----------|
| `HapticInterface` | `hapticore.core.interfaces` | `HapticClient` (ZMQ to C++ server) | `MockHapticInterface` | ZMQ PUB/ROUTER |
| `DisplayInterface` | `hapticore.core.interfaces` | `DisplayClient` (ZMQ to `DisplayProcess`) | `MockDisplay` | ZMQ PUB |
| `SyncInterface` | `hapticore.core.interfaces` | `TeensySync` (ZMQ to `SyncProcess`) | `MockSync` | ZMQ PUB |
| `AudioInterface` | `hapticore.core.interfaces` | `AudioPlayer` (PortAudio via sounddevice) | `MockAudio` | In-process (no ZMQ) |

### Display process

PsychoPy runs in a dedicated process (`DisplayProcess`). OpenGL calls must happen in the main thread. The frame loop: drain ZMQ subscriber queue (non-blocking) → update stimulus positions → update from field state → draw → `win.flip()`. Stimulus onset timestamps captured via `win.callOnFlip()`.

**Display command protocol:** The TaskController sends commands on the `b"display"` topic via the `EventPublisher`. Commands are msgpack-encoded dicts with an `"action"` key:
- `"show"` — create/replace a stimulus (`stim_id`, `params` with `"type"` key)
- `"hide"` — remove a stimulus (`stim_id`)
- `"clear"` — remove all stimuli
- `"update_scene"` — update properties of existing stimuli (`params` dict of `{stim_id: {property: value}}`)

**Timing events:** After each `win.flip()` in which at least one display command (`show`, `hide`, `clear`, or `update_scene`, including `__cursor` visibility) was applied without raising, the display process publishes one `DisplayFlip` on the `b"event"` topic via the dedicated `display_event_address` PUB socket. It carries the flip time (`win.callOnFlip()`, `time.monotonic()`, the same clock as `events.tsv`), a `sequence` counter from 0 so gaps reveal dropped messages, the earliest `command_timestamp`, the `photodiode` state drawn in that frame (`1`/`0`, or `None` when disabled), and the ordered `changes` list. Frames with no applied command publish nothing. The process also publishes a `DisplayHeartbeat` every 100 ms on the same socket so subscribers can prove the subscription is live. `DataLoggerProcess` writes each `DisplayFlip` to `{prefix}_display.tsv` (columns `flip_time_s`, `sequence`, `command_time_s`, `photodiode`, `changes`); heartbeats are never written. Rows are matched to trials by timestamp.

**Unit system:** All spatial values throughout the system — including display command parameters and `DisplayConfig` fields — use meters (SI). The PsychoPy window uses `units="cm"` internally. The `DisplayProcess` is the sole conversion boundary: it applies `display_scale` (a dimensionless workspace multiplier, default 1.0) and a fixed ×100 meters→cm factor to all spatial parameters before rendering. `display_offset` is in meters and specifies the display origin shift for co-location calibration. This conversion applies to haptic state cursor positions, field-state body positions, and all spatial parameters in `"show"` / `"update_scene"` display commands (`position`, `radius`, `width`, `height`, `start`, `end`, `vertices`). Non-spatial parameters (`color`, `opacity`, `orientation`, `line_width`) pass through unchanged. See ADR-011.

**Photodiode patch:** A corner patch toggles black/white on every frame in which at least one display command was applied, so every changed frame yields exactly one photodiode edge and one `display.tsv` row. Frames with no applied command don't toggle. The photodiode, recorded on the Teensy uplink and the neural recording systems, validates the 1 Hz sync alignment. Drawn last, on top of all stimuli. Configured via `DisplayConfig.photodiode_enabled` and `photodiode_corner`.

**Field-state rendering:** The frame loop dispatches to field-specific renderers based on `active_field` in the haptic state, but only updates positions of stimuli that already exist. Tasks are responsible for creating and removing field-state visuals via `display.show_cart_pendulum()` / `display.hide_cart_pendulum()` or `display.show_physics_bodies()` / `display.hide_physics_bodies()`. This decouples visual lifecycle from the haptic field — a task can show the pendulum visuals during a preview state while the field is still `null`, or hide visuals during a "blind" condition without changing the haptic field.

- **`cart_pendulum`:** Updates cup (`__cup`), ball (`__ball`), and string (`__string`) positions. Ball color changes to red when `spilled=True`. All positions from `field_state` are converted via `_effective_scale()` (= `display_scale × _METERS_TO_CM`) and `_effective_offset_cm()`.
- **`physics_world`:** Updates positions and angles of `__body_<id>` stimuli. The task controller creates the visual appearance during state entry callbacks; the renderer only updates positions (scaled) and orientations (radians→degrees).
- Other field types (null, spring_damper, etc.): no continuous visual updates — the task controller manages discrete stimuli via show/hide commands.

Reserved stimulus IDs (prefixed `__`): `__cup`, `__ball`, `__string` (cart_pendulum); `__body_<id>` (physics_world).

For tasks using PhysicsField (Tetris, air hockey, rod navigation), the display process reads the full set of body positions and angles from the `field_state` dict in the published `HapticState`. It renders all bodies without knowing anything about the physics — just positions and shapes.

### BaseTask structure

Every task is a Python class that declares:
- `PARAMS`: dict of parameter specifications (type, default, range, unit, `randomizable` for parameters a config may vary per trial, and `editable` for parameters the experimenter may change mid-session; see [ADR-018](adr/018-per-trial-parameter-distributions.md) and [ADR-021](adr/021-mid-session-parameter-editing.md))
- `STATES`: list of state names
- `TRANSITIONS`: list of transition dicts in `transitions` library format
- `HARDWARE`: dict mapping logical names to Protocol types
- State callbacks: `on_enter_<state>()`, `on_exit_<state>()` methods

See `docs/task_authoring_guide.md` for the full task creation workflow.

## Tier 3: Recording and synchronization

### Timestamp alignment

Host time is the anchor (ADR-025). Every behavior file is stamped on the host's monotonic clock, and the host knows when it wrote each event code to the Teensy. Those codes tie the host clock to each recording system, because each system records the same codes: a robust linear fit per segment maps a recording clock onto host time. Sync edges tie the recording systems to each other: both record the Teensy's 1 Hz sync pulses, and the codes settle which edge is which. The host records no sync edges. The alignment itself isn't built yet; see ADR-025 for the methods.

### Data directory structure

`SessionManager` creates one session directory per run and one subdirectory per recording segment. Segments are labeled `seg-001`, `seg-002`, and so on unless the experimenter gives a custom label. When `recording.data_logging_enabled` is true, `DataLoggerProcess` writes the behavioral files, named `{session_id}_{segment}_*`.

```
{recording.save_dir}/sub-{subject}/ses-{YYYYMMDD}_{NNN}/
├── session_receipt.json                # written at start (complete: false), rewritten after each segment and at stop (complete: true): data_format_version, software, clock pairs, timing, event codes, config snapshot, segment list, trial summary; parameter changes are in each segment's *_params.tsv
├── notes.tsv                           # experimenter notes (timestamp_s, time_utc, trial_number, segment, text), written by SessionManager
├── logs/                               # one file per process: main.log, display.log, sync.log, ripple.log, data_logger.log, status_dashboard.log, workspace_mirror.log, haptic_server.log
└── {segment}/                          # seg-001, seg-002, … or a custom label
    ├── segment_receipt.json            # written at segment start (complete: false), rewritten at stop (complete: true): data_format_version, software, clock pairs, event codes, parameter specs, config snapshot, trial summary, and recording settings for this segment
    ├── behavior/
    │   ├── *_events.tsv                # all state transitions and events (timestamp, trial, msg_type, name, event_code, trigger for states, data as JSON for events)
    │   ├── *_trials.tsv                # per-trial summary, including the parameter values each trial used
    │   ├── *_params.tsv                # applied parameter changes (timestamp, first trial using the new value, param, old/new value as JSON)
    │   ├── *_display.tsv               # one row per changed display frame (flip time, sequence, command time, photodiode state, changes as JSON)
    │   ├── *_fields.tsv                # one row per force-field command and the server's response (time, trial, success, no_reply, error, field as JSON)
    │   ├── *_audio.tsv                 # one row per audio cue played (time, cue); header only with mock audio
    │   ├── *_teensy_commands.tsv       # one row per line written to the Teensy (time, sequence, command); header only with mock sync
    │   └── *_haptic.msgpack            # every HapticState as published (msgpack maps)
    └── neural/
        ├── ripple/                     # Trellis NEV/NS* files (created when Ripple is configured)
        └── spikeglx/                   # SpikeGLX binary files (planned)
```

Both receipts carry `data_format_version` (`DATA_FORMAT_VERSION` in `hapticore/data_format/__init__.py`, currently 2), `software` (`hapticore_version`, and `git_commit` and `git_dirty`, which are `null` when git or the repository is unavailable), and `clocks`: `start` and `stop` pairs of `monotonic_s` and `utc` read back to back, with `stop` `null` until the receipt is complete. Both receipts also carry `event_codes` and `param_specs`: one entry per task parameter, sorted by name, with `name`, `type` (the type's name, such as `"float"`), `unit`, `description`, `min`, `max`, `randomizable`, and `editable` (`default` is left out, since `config_snapshot` and the recorded values say what was used). Version 2 added `param_specs` and dropped the empty `sync/` directory; `hapticore.io` reads versions 1 and 2, and `param_specs` is `None` for a version-1 recording. Receipts are written atomically (temporary file, then `os.replace()`). `tests/integration/test_data_format.py` compares the files, TSV headers, and receipt keys of a mock session with `hapticore/data_format/v{N}.json` and fails on any structural change without a version bump.

**Reading sessions.** `hapticore.io` reads a session directory: one reader per TSV, `read_haptic()` for the haptic state stream (`Segment.haptic`, one DataFrame on the host clock, field state flattened by position), `read_receipt()`, and the lazy `Segment` and `Session` objects (`load_session()`, `load_segment()`). It checks each receipt's `data_format_version` and each TSV header against the snapshot, and needs the `io` extra (pandas). It imports no rig-only modules. 

`hapticore export-nwb SESSION_DIR OUT_PATH [--overwrite]` (or `hapticore.io.export_nwb(session_dir, out_path, overwrite=False)`) exports a session to one NWB file and never writes into the session directory; an existing `OUT_PATH` is refused without `--overwrite`. The file holds the session metadata (subject, lab, experimenters, and the receipts as JSON text in an `ndx-hapticore` `HapticoreMetadata` object), a `trials` table with one row per `trials.tsv` row, an `epochs` table with one row per segment, and one `EventsTable` each for task states (with an event-code meanings table), trial events, Teensy commands, rewards, display flips, audio cues, parameter changes, notes, and force-field commands. It also holds the haptic stream: hand kinematics (`hand_position`, `hand_velocity`, `commanded_force`, `haptic_sequence`) in `processing["behavior"]`, the state of every force field under readable names such as `cart_pendulum/phi` in `processing["haptic_fields"]` (field-state units and descriptions are in `descriptions.py`; physics fields are skipped), and an `active_fields` table of the periods each force-field command governed. Every timestamp is host seconds counted from the session receipt's start clock pair, and `session_start_time` is that pair's UTC time. Missing DANDI metadata (unknown sex, no date of birth, no experimenters, no lab or institution, an empty description) warns once per item with `MissingMetadataWarning`; run `dandi validate` before uploading. Descriptions of every table and column live in `hapticore/io/nwb/descriptions.py`; the extension spec is generated by `pixi run generate-ndx-hapticore`. Ripple data joins the file in a later issue. See ADR-025 for the layers around it (clock alignment).

`save_dir` must be a local disk: the main process writes `logs/main.log` synchronously on the Control Center's tick thread. Files record `hapticore.*` loggers at DEBUG and all other loggers at WARNING; the console shows INFO and above. Each line carries the UTC time, the process's `time.monotonic()` value, level, process name, logger name, and message. Each file has a single writer (the per-segment `DataLoggerProcess` instances run one after another and append to `data_logger.log`). Logs are not rotated. Output that bypasses Python logging (PsychoPy, Qt, OpenGL drivers, xipppy, the C++ server) is not captured.

**After a crash.** In every case, each process's log keeps every line written before the crash, a segment keeps each TSV row written before the crash (rows are line-buffered), and `haptic.msgpack` minus at most its last buffer (the last map may be truncated; a reader stops at the last complete one). If the main process died, its child processes notice within about a second and shut down through their normal paths, so the logger's files are closed; the receipts written at start remain, with `complete: false`, `null` for the fields known only at stop, and the `config_snapshot` and `event_codes` needed to decode the files. If the logger died, `segment_receipt.json` records `data_logger_complete: false`.

## Message schemas

Defined as Python dataclasses in `hapticore/core/messages.py`--see source code for full list of messages.

The `field_state` dict within `HapticState` carries force-field-specific state. For `PhysicsField`, this includes positions and angles of all dynamic bodies — enough for the display process to render the full scene.

## Configuration

The configuration system uses `pydantic-settings` for layered composition from multiple sources. The top-level `ExperimentConfig` (a `BaseSettings` subclass) composes: SubjectConfig, HapticConfig, DisplayConfig, RecordingConfig, TaskConfig, SyncConfig, ZMQConfig, AudioConfig, and an optional DashboardConfig (present only when the config includes a `dashboard:` block). All nested models inherit `HapticoreBaseModel` (`extra="forbid"`), and `ExperimentConfig` forbids extras too, so a misspelled or removed key fails at load. The Pydantic models and per-trial distribution schemas (ADR-018) are validated at load time; task parameter names, types, and bounds are checked in `TaskController.setup()`. The resolved config is saved as `config_snapshot` in every session and segment receipt. It holds the effective session seed (`task.seed`; drawn from OS entropy when unset, so a session's trial order can be replayed from its receipt) and only the session-start configuration; later parameter changes are in `*_params.tsv`.

**Source priority** (highest wins):

1. CLI arguments (via `cli_parse_args` parameter to `load_config()`)
2. Constructor kwargs (`overrides` dict passed to `load_config()`)
3. Environment variables (`HAPTICORE_` prefix, `__` double-underscore delimiter)
4. YAML files (layered with deep merge — later files override earlier ones)
5. Field defaults in the Pydantic models

**Layered YAML structure**:

```
configs/
├── lab.yaml               # institution, lab (one per installation)
├── rig/
│   ├── rig2.yaml          # real Rig 2 hardware (delta.3, two monitors)
│   ├── ci.yaml            # mock-everything for automated testing
│   └── dev-mouse.yaml     # mouse-driven haptic for laptop development
├── subject/
│   └── example_subject.yaml  # subject_id, species, sex, date_of_birth, arrays
└── experiments/
    ├── center_out.yaml       # experiment_name, task_class, params, conditions
    └── cup_task.yaml         # experiment_name, task_class, params, conditions
```

Each layer file contains only the keys it owns. Deep merge combines them.

**Merge order** (later layers win): lab, rig, subject, experiment, `extra`, then environment variables, `overrides`, and CLI arguments. The lab layer (`configs/lab.yaml`) owns the `lab:` block (`institution`, `lab`) and is optional: pass it as `lab=` to `load_session_config()` or `--lab` to `hapticore run`. Without it, `config.lab` is `None`. The Control Center loads `lab.yaml` from its configs root when the file exists. The subject layer carries the NWB/DANDI metadata (`species` as a binomial, `sex`, `date_of_birth`, and an `arrays` list with each array's name, location, hemisphere, device, and Ripple channel range); the experiment layer adds `experimenter` ("Last, First") and `description`.

**Session loading** (preferred for real experiments):

```python
config = load_session_config(
    rig="configs/rig/rig2.yaml",
    subject="configs/subject/example_subject.yaml",
    experiment="configs/experiments/center_out.yaml",
)
```

`load_session_config()` requires rig, subject, and experiment paths as **keyword-only** arguments — omitting one raises `TypeError` before any config loading happens. This prevents silently running with default rig values when a layer file is forgotten. Additional YAML files can be passed as `extra=[...]`. The experiment config provides `experiment_name` alongside the task definition.

**Flexible loading** (for tests and scripting):

```python
config = load_config(
    "configs/rig/rig2.yaml",
    "configs/subject/example_subject.yaml",
    "configs/experiments/center_out.yaml",
)
```

A single flat YAML still works for simple setups: `load_config("configs/my_experiment.yaml")`.

**CLI usage**:

```bash
hapticore run \
    --rig configs/rig/rig2.yaml \
    --subject configs/subject/example_subject.yaml \
    --experiment configs/experiments/center_out.yaml
```

See ADR-009 for the rationale behind this design.
