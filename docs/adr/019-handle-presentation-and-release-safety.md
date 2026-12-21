# ADR-019: Handle presentation and handle-release safety

**Status:** Accepted. ADR-024 builds its trial-abort path ahead of the session phases and adds rejected force fields as a second trigger.
**Date:** 2026-12-16
**Supersedes:** the FT232H beam-break paragraph of ADR-013 ("What stays out of the Teensy path")

## Context

The handle is the one part of the rig the monkey touches, and it sits in front of a mechanism the monkey can damage. The main goal is to protect the robot from the monkey. The rig should do three things with the handle:

- make it available only while trials run;
- take it away when the monkey lets go or something fails;
- offer it back later.

None of these moves should startle the animal. A monkey that lets go is usually just taking a break.

Nothing in the stack does this today:

- **Startup.** The haptic server starts in `NullField`, and its heartbeat watchdog arms only after the first heartbeat. The handle is free from server start until a task commands a field.
- **Heartbeat loss.** The watchdog swaps in a damping-only field (B = 10 N·s/m), which stays active until the next command. Nothing moves the handle away.
- **A dead session.**
  - With `auto_start`, the session spawns the server with `--die-with-parent`. If the Python process dies, the server receives SIGTERM, shuts down, and disables forces. The handle goes limp rather than retracting.
  - A server started separately survives the session and falls back to the watchdog's damping field.
- **No smooth moves.** `set_force_field` swaps fields atomically. A spring-damper aimed at a new point starts with a force step of K·d and moves fastest at the outset.
- **No handle sensing.** Trials start and stop only on experimenter commands: Start Trials and the graceful stops (after trial, after block) in the Control Center, or `hapticore run`. Nothing knows whether the monkey is holding the handle.

ADR-013 planned to sense handle release with a beam-break sensor read through an FTDI FT232H directly into the C++ server, on the grounds that the safety response needed sub-0.5 ms latency. That latency claim doesn't hold:

- An FT232H GPIO read is a USB request/response round trip. The FTDI latency timer has a 1 ms floor and defaults to 16 ms.
- A blocking USB read can't run inside the 250 µs haptic tick. A real implementation would poll from a separate thread into an atomic flag, giving roughly 1–3 ms of freshness, not 0.25 ms.

The hazards also have very different time budgets:

| Hazard | Budget | What covers it |
|---|---|---|
| **A.** The monkey reaches into the mechanism after letting go | Hundreds of ms (a macaque reach takes roughly 150–400 ms; estimate) | The windshield behind the handle, then the retract glide below |
| **B.** A released handle runs away under commanded force | Tens of ms (about 1 cm of travel in 15 ms at the 20 N force limit; estimate) | The delta.3 controller's velocity monitoring. Per the manual, above the programmed speed limit the controller cuts forces, and moving the end-effector then meets viscous resistance. Not yet verified on the rig. |
| **C.** The monkey bats at or re-grabs the handle | Not latency-sensitive | The retract glide, the abort timeout, and the arming rule below |

A handle-contact sensor is the wrong instrument for hazard B anyway. The handle can run away with a hand still on it, for example through an unstable `cart_pendulum` coupling. Handle-release sensing therefore only has to meet hazard A's budget.

The first handle-contact input is an experimenter-held deadman switch (a hand switch or foot pedal), so training doesn't have to wait for the handle design. A beam-break sensor on the handle replaces it once that design is final.

## Decision

### Sensing and routing

- **Through the Teensy.** Handle-contact inputs connect to the Teensy, not to a separate GPIO adapter or to the recording system. The FT232H is dropped from the design.
  - The Teensy debounces the input and reports handle state to `SyncProcess` over its existing USB serial link.
  - Each report carries the Teensy's own timestamp of the debounced edge.
  - `SyncProcess` publishes each report as a new `SafetyState` message on its own event socket, `sync_event_address`. That socket was added by RC.1, the Teensy command log (#226); `SyncProcess` can't publish on the main event bus, which has a single publisher in the main process. The TaskController subscribes to that socket.
- **Fail-safe deadman wiring.** The switch connects a Teensy input pin to GND and is read with `INPUT_PULLUP`.
  - Held reads LOW.
  - An open circuit reads HIGH, which means released. That covers a released switch, an unplugged connector, and a broken wire.
  - The polarity is fixed in firmware, not configurable, and the deadman's connector carries no supply voltage.
- **Fail-safe beam-break geometry.**
  - The beam-break sensor needs power, so its geometry has to supply the fail-safe. A held reading must require an active, intact signal. Emitter failure, loss of power, or a broken wire must all read as released.
  - The preferred geometry is one where the handle's presence unblocks the beam.
- **Asymmetric debounce.** A release is accepted within about 1–2 ms, while a hold requires a stable window of about 20–50 ms. The firmware is quick to declare unsafe and slow to declare safe.
- **Silence counts as released.** The Teensy reports on every debounced change and also sends periodic affirmations.
  - If the Teensy goes quiet, `SyncProcess` publishes released.
  - The TaskController treats a stale `SafetyState` as released.

### Session phases

Safety is a session concern, kept separate from task logic. The TaskController runs a phase machine around the task's own state machine:

| Phase | Handle | Display | Leaves when |
|---|---|---|---|
| `stopped` | Glides to the retract pose and holds there | Blank, cursor hidden | Start Trials → `presenting` |
| `presenting` | Glides to the presentation pose and holds there | Blank until the glide finishes, then the cursor appears as the cue that the handle is available | A fresh hold → `active`; presentation timeout → `abort_timeout`; Stop → `stopped` |
| `active` | The task owns the field | The task owns the display | A release → `abort_timeout`; a graceful stop at its trial or block boundary → `stopped`; the trial sequence runs out → `stopped` |
| `abort_timeout` | Glides to the retract pose and holds there | Blank, cursor hidden | The timeout (for example, 15 s) ends → `presenting`; Stop → `stopped` |

- **Start and end.** The session starts in `stopped`. Stop Session ends the session from any phase. The TaskController starts the retract glide first, and the server's shutdown glide or heartbeat-loss glide completes it (see Server).
- **Arming.** Entering `active` requires a *fresh hold*. The input must read released at some point after `presenting` begins, then held (debounced) once the presentation glide has finished.
  - A hold carried over from before the presentation never arms. A stuck-LOW input therefore shows up as a session that never arms, not as a false hold.
  - With the experimenter-held switch, the experimenter presses again once the monkey grabs.
  - The TaskController checks the handle state in the same tick in which it arms.
  - Arming clears automatically on a release and is never restored while the task runs. The only way back to `active` is through `presenting`.
- **A release in `active` interrupts the trial.** The TaskController:
  1. cancels the task's timers with `TimerManager.cancel_all()`;
  2. logs the trial with outcome `abort`;
  3. calls `on_trial_end("abort")`;
  4. fires a wildcard `_force_abort` transition, with source `*` and destination the task's `INITIAL_STATE`, injected during `setup()`.

  The forced transition is logged like any other state change but doesn't advance the trial sequence.
- **A release after the trial has already logged its outcome.** If the release comes during a terminal state's wait, it only ends the wait, through `_force_abort`. It doesn't log a second outcome.
- **A release between trials.** If the task is already in `INITIAL_STATE`, there is no trial to abort. The phase goes to `abort_timeout` and `_force_abort` doesn't fire, so `_force_abort` never re-enters `INITIAL_STATE`.
- **A release is not a stop.** The Control Center's existing graceful stops take effect at their trial or block boundary, and the phase then goes to `stopped`. After a release, the controller keeps ticking through `abort_timeout` so that it can re-present the handle.
- **Presentation timeout.** The timeout counts from the end of the presentation glide. When it expires, the handle retracts and the phase goes to `abort_timeout`, without logging a trial. The cycle (present, time out, retract, wait, present) repeats until the monkey grabs or the experimenter stops.
- **Retry.** `TrialManager` gains `requeue_current()`, gated by two experiment-config flags that default to false:
  - `retry_on_abort`, for training a subject that keeps aborting specific conditions;
  - `retry_on_fail`, for failed trials.

  By default an aborted condition is consumed, so the subject can't learn what comes next.
- **No task changes.** `BaseTask` and the task subclasses don't change.

### Smooth handle moves

- **Every move is a minimum-jerk glide** on the server's `min_jerk_spring` field. That includes:
  - presentation;
  - the retract on Stop;
  - the retract after a release or a presentation timeout;
  - in the server, the retract at startup, on heartbeat loss, and at shutdown.

  A glide starts from wherever the handle is, so engaging it never produces a spring-force step. On the first tick the task forces vanish and the handle is held gently in place; then it glides.
- **Separate durations.** Retract and presentation have separate durations, so a faster retract is a config change.
- **Rig settings.** Poses, gains, and durations live in the DHD config, since they depend on the robot and chair geometry. They are fixed for the session, the same way ADR-021 fixes rendering parameters.
  - The server receives the retract parameters at startup, so it can pre-allocate its own glide.
  - The presentation pose lies on every task's constraint, so handing the handle to a task's channel produces no force step. Today y = 0 and z = 0 satisfy both center-out's plane and the cup task's line.
- **Session settings.** The abort timeout, the presentation timeout, `retry_on_abort`, and `retry_on_fail` live in the experiment config. Whether they can be edited mid-session is decided in the session-phase issue.
- **Completion is timed on the controller's clock.** The TaskController knows each glide's duration and times it itself.
  - The phases therefore behave the same on every backend. That includes the in-process mock, which doesn't simulate fields, and dev-mouse mode, where forces don't move the handle.
  - The field's `done` state is for tests, logs, and diagnostics.

### Field ownership

- **The TaskController owns the whole field outside `active`.** It sends the glides directly through the haptic interface, not through `BaseTask.set_field`, so they're never composited with a task's background fields. Otherwise center-out's z-channel would fight a retract toward −z.
- **Task field commands are dropped outside `active`.** Calls to `set_field` are ignored then, so a late task callback can't overwrite a retract. One example is an `on_enter_<INITIAL_STATE>` fired by `_force_abort`.
- **Handover on arming.** When it arms, the TaskController swaps the presentation glide for a null field before the first trial starts. From then until the next release or stop, the task owns the field.

### Server

- **Startup.** After calibration, the server engages its pre-allocated retract glide instead of `NullField`, and it treats "no heartbeat yet" the same as a heartbeat loss. The handle retracts as soon as the server comes up.
- **Heartbeat loss.** Heartbeat loss engages the same glide, restarted from the handle's current position with `reset()` and without allocating in the haptic loop. As today, the safety field stays active until the next command, and recovery doesn't restore the previous field.
- **Shutdown.** The server runs the retract glide to completion before disabling forces. That covers Stop Session, Ctrl-C, and a dead parent process: `--die-with-parent` delivers SIGTERM, so the handle retracts instead of going limp.

### Staged enforcement

- **Stage 1 (now, with the experimenter-held deadman).**
  - The TaskController decides trips from `SafetyState` and engages the retract glide with `set_force_field`, using the DHD-config parameters.
  - The control unit's front-panel force button remains the experimenter's manual backstop.
- **Stage 2 (before a monkey relies on a beam break).**
  - Enforcement moves into the haptic server and uses negative logic: the server renders task forces only while it is actively being told the handle is held. A wedged TaskController then engages safety instead of doing nothing.
  - Arming checks the handle state atomically in the server, and a trip disarms automatically.
  - Stage 2 needs a faster heartbeat and a configurable, much shorter heartbeat timeout. Take those numbers from heartbeat timing measured on the rig.

### Logging and event codes

- **Phase codes.** Each session phase gets a framework code from ADR-022's reserved block, 240–255.
  - The codes are declared in one constant in the controller module, and receipts list them as entries with `"kind": "framework"`.
  - The TaskController sends a phase's code on every entry to that phase, through `SyncInterface.send_event_code()`, the same path ADR-022 uses for state codes.
  - Specific values are assigned in the session-phase issue.
- **Phase records.** Each phase change is published as a new `SessionPhase` message carrying its code and logged to `events.tsv`. A framework code then has the same two host-side records as a state code: its `events.tsv` row and its line in `teensy_commands.tsv`.
- **Handle state is not an event code.** In a session only the controller sends codes (ADR-022), so the Teensy never strobes codes of its own.
  - The logger records every handle report in the Teensy report log, `{prefix}_teensy_reports.tsv`, which ADR-023 defines. That log holds every report the Teensy sends, each with the Teensy's timestamp and the host's receipt time. When `SyncProcess` turns silence into a release, it adds a row stamped with host time only.
  - Mapping Teensy time onto the neural clock is part of ADR-023, the Teensy uplink, which provides it through strobe and sync echoes stamped with the Teensy's clock.
  - On the neural clock, the session's response to a release is marked by the `abort_timeout` phase code.

## Rationale

- **The latency budget allows the Teensy path.** Hazard A's budget is hundreds of milliseconds. The Teensy → serial → Python path is expected to take roughly 15–30 ms. That figure is an estimate; see Consequences for how it gets measured. With smooth glides, that latency bounds how quickly task forces stop, and the glide bounds how quickly the handle leaves.
- **One chip, one harness, one protocol.** The Teensy already carries sync, event codes, reward, and the camera trigger over a tested serial link. Adding one input keeps all rig I/O in one place to debug, and the Teensy timestamps each edge with the same clock that times the sync pulses and event strobes.
- **Smooth everywhere, because a release is usually a break.**
  - A prompt retract on every release would startle a monkey that only wanted to rest.
  - A glide still removes the task forces at once, and it holds the handle in place before moving it, which also helps if a released handle is already moving.
  - If the glide's slow start ever becomes a safety problem, shortening the retract is a config change, and a prompt retract can be added as a separate field.
- **One retract behavior for every trigger.** Heartbeat loss, release, presentation timeout, Stop, startup, and shutdown all mean "get the handle away from the subject." One glide definition gives one behavior to test and reason about.
- **Phases in the TaskController, not `BaseTask`.**
  - The arm/disarm lifecycle spans many trials, so it belongs to the session rather than to any trial's state machine.
  - Injecting safety states into every task's machine would complicate the wiring and leave dormant states in every task.
  - The TaskController already handles SIGINT and heartbeat concerns outside task logic.
- **Fresh holds.** Requiring a release, then a hold, at every arming makes the single-channel input's stuck-LOW blind spot detectable, because trials never start. It also makes the experimenter-held switch behave like a grab.
- **Staging.** Stage 1 lets training start with the experimenter watching; it needs no new server command, only the new glide field. Stage 2 takes Python off the enforcement path before a monkey depends on a beam break.

### Alternatives considered

- **FT232H into the C++ server (ADR-013's plan).** Roughly 1–3 ms with bounded tails and no Python on the path. But it adds hardware, a polling thread in the server, and a second USB device, all for a latency advantage the hazard budget doesn't need.
- **Ripple or OneBox digital input, polled over the network.** Roughly 10–50 ms with worse tails. It also ties safety to the recording system being on, which breaks behavior-only training sessions. Rejected.
- **A prompt retract**, meaning an immediate spring-damper toward the retract pose. It clears the reach faster, but it startles a resting monkey and pulls a held handle with K·d at once. Deferred until the glide's slow start proves to be a safety problem.
- **The Teensy strobing its own handle-state codes.** Rejected: it breaks ADR-022's rule that only the controller sends codes in a session.
  - The NEV would hold codes with no host-side write record.
  - Firmware strobes would interleave with the controller's queued codes, which ADR-022's alignment models as a host-only queue.
  - The timestamps would be worse. The firmware can strobe only from `loop()`, after debouncing, so a code would land about 1–2 ms after a release and 20–50 ms after a hold, plus up to 2 ms more behind a strobe in progress. The Teensy's own timestamp marks the raw edge.
- **Restarting trials on a timer.** Rejected. An unheld handle's position would be read as the hand, so a handle parked in a task's start window would run trials by itself. Instead, the timer re-presents the handle and trials wait for a fresh hold.
- **A kinematic watchdog in the haptic loop.** This would engage safety on excess velocity or when the handle leaves a position envelope. It is the right tool for hazard B and cheap to add, but it is deferred until the first tasks show whether it's needed, provided the delta.3's velocity trip checks out on the rig (see Consequences). The planned tasks shouldn't be unstable, and that trip covers the worst case.

## Consequences

- **Superseded docs.**
  - ADR-013's FT232H paragraph and the FT232H section of `rig-setup.md` are superseded.
  - `architecture.md` and the protocol doc's invariants change as the implementation lands: invariant 2 (heartbeat → NullField + damping) and invariant 5 (beam break, spec pending).
  - ADR-013 otherwise stands: the Teensy remains the sync hub and now takes one input.
- **The Teensy's loop still blocks during code strobes.** Non-blocking reward (#180) removed the reward busy-wait, but each event code still blocks `loop()` for about 2 ms (500 µs settle, 1 ms strobe, 500 µs clear). ADR-022 makes bursts of two or three codes routine at trial boundaries and aborts.
  - The input captures edges in a pin-change interrupt, which timestamps them even while a strobe is in progress. `loop()` then debounces and reports them.
  - It can't use a new `IntervalTimer`: sync, camera, and reward use three of the four PIT channels, and `main.cpp` says to leave the fourth unused.
  - Reports can lag an edge by a few milliseconds, well inside hazard A's budget.
- **Event codes at trial boundaries (ADR-022).** `_force_abort` is a second path into `INITIAL_STATE`.
  - Its code still appears once per trial, because `_force_abort` never re-enters `INITIAL_STATE` (see "A release between trials").
  - After an abort or a stop, the task waits in `INITIAL_STATE` through `abort_timeout` and `presenting`, so that state no longer always lasts zero time.
  - An abort sends the `INITIAL_STATE` code and the `abort_timeout` phase code back to back, a burst like the trial-boundary bursts ADR-022 describes.
  - The first trial after each arming follows the `active` phase code, which gives it a boundary marker.
- **ADR-016's file note.** `events.tsv` gains `SessionPhase` rows, and the logger gains the Teensy report log. RC.1 rewrote ADR-016's "More files" bullet to say that `events.tsv` holds only state transitions and trial events. The phase and uplink issues update that bullet again when they land.
- **Implementation order:**
  1. The `min_jerk_spring` field.
  2. Session phases driven by Start/Stop and the mock handle state: phases, arming, field ownership, poses and glide settings in the DHD config, the cursor cue, and the framework codes with their `SessionPhase` records. It needs ADR-022's implementation first.
  3. The abort path against the mock: `_force_abort`, abort logging, `abort_timeout`, the presentation timeout, and `TrialManager` retry.
  4. Server: the startup and heartbeat-loss glides, the retract before shutdown, and passing the retract parameters at spawn.
  5. The Teensy deadman input and upstream reporting, under ADR-023: firmware, serial protocol, `SyncProcess`, `SafetyState` on RC.1's sync socket, the Teensy report log, and the mock.
  6. Stage 2.
- **Testable without hardware.** The mock handle state must produce fresh holds without hardware.
  - By default it grabs automatically each time the handle is presented: released when `presenting` begins, held once the glide finishes.
  - Tests can release it on demand, so CI and dev-mouse exercise both arming and the abort path.
- **Hazard A leans on the windshield.**
  - A glide starts slowly. A 10 cm retract over 1.5 s covers about 2 mm in its first 200 ms and about 12 mm by 400 ms.
  - Until a retract is well under way, only the windshield behind the handle keeps a monkey that lets go from reaching into the mechanism. The windshield must be in place before an animal works with the handle.
  - A gentle retract can also be resisted: a monkey that wants the handle can hold on. If it learns to, stiffen or shorten the retract.
- **Unheld stability.** The glides are the only fields that routinely run with no hand on the handle, which is the worst case for haptic stability.
  - Under the passivity condition b > KT/2 + |B|, extra virtual damping doesn't buy margin, and no hand adds damping.
  - Their gains are tuned on the rig with the handle unheld before anything relies on them.
- **Shutdown time.** `_terminate_server` sends SIGTERM and waits 5 s before SIGKILL, so the shutdown glide must finish well inside that window. Retract durations stay well under 5 s.
- **Verify the delta.3's velocity trip before an animal works with the handle.** Hazard B rests on it, and nothing in the server sets its limit, so the controller runs with its default.
  - On the rig, with the handle unheld, confirm that exceeding the limit cuts forces and that moving the handle then meets viscous resistance. Record the limit's value.
  - If the trip doesn't fire, or fires only at speeds hazard B can't tolerate, add the kinematic watchdog first.
- **Measure before relying on Stage 1 with an animal.** Log release-to-swap latency on the rig, from the Teensy's own timestamp to the server's field swap.
  - Stage 1 is acceptable if p99 stays well inside hazard A's budget; the target is under 30 ms.
  - The same measurement sets Stage 2's heartbeat numbers.
- **Calibration moves the arm.** The server's auto-calibration (`drdAutoInit()`) moves the device whenever the device is uncalibrated, which means the first server start after power-on. That start must happen with the monkey out of reach. The startup glide begins after calibration.
- **Residual risk: a stuck-LOW input.** The fresh-hold rule detects it at every arming. If the connector has a spare conductor, a second channel can be added later.
- **Residual risk: a killed or crashed server.** A server killed with SIGKILL, or one that crashes, can't run its shutdown glide; its forces stop with the process. Whether the delta.3's electromagnetic damping then resists motion hasn't been checked on the rig.
- **Possible future hardware layer.** A Teensy-driven relay on the control unit's force-enable line would survive a total software failure. It remains possible as a later, independent layer, but that is a separate rig-hardware decision.
