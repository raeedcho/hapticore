# ADR-022: Event codes declared per task state

**Status:** Accepted
**Date:** 2026-12-16
**Amends:** ADR-014, section "Consequences" (the code registry it left open)

## Context

ADR-014 fixed the event-code wire format: 8 data lines and a strobe, driven by the Teensy and recorded by every neural recording system. It left the registry open. It suggested a global range for framework codes plus per-task ranges, kept in the firmware or in `SyncConfig`, and declared the specification out of scope.

Offline alignment depends on that registry. It maps host time onto the neural clock by matching each code the host sent to the strobe a recording system captured. That needs two things: every code recorded on the host when it's sent, and a receipt that says what each code means.

Reading the code at `1d00d7d` found neither:

- **Two ways to send a code.** A task callback can call `sync.send_event_code()`, or `SyncProcess` can look up each `StateTransition`'s new state in `SyncConfig.code_map.state_codes`. Every shipped config sets `state_codes: {}`.
- **Coverage depends on the author.** `CenterOutTask` (#222) sends codes 10–62 from its callbacks. Its `iti` state has no code, and `move_to_center` sends 10 only on its first entry in a trial. `CupTask` sends none, so a cup session on rig 2 puts no codes in the NEV.
- **No code reaches the behavior log.** `TaskController._on_state_change()` publishes every `StateTransition` with `event_code=0`, so the `event_code` column of `events.tsv` is always 0. `send_event_code()` publishes on `TOPIC_SYNC`, which `DataLoggerProcess` doesn't subscribe to.
- **No receipt says what the codes mean.** Center-out's codes are module constants, so decoding a recording means reading the task's source at the version that recorded it.

RC.1 (#226) has since added the Teensy command log, `{prefix}_teensy_commands.tsv`, which records when every line went out to the Teensy, codes included. This ADR decides where codes come from and what they mean.

ADR-019, decided alongside this ADR, adds session phases that run around the task's state machine. They belong to no task, but the neural record needs to mark them too.

## Decision

### Task codes

1. Every task declares `STATE_CODES: dict[str, int]` on the class, next to `STATES`: one code for every state, `INITIAL_STATE` included.
2. `TaskController.setup()` rejects a task unless:
   - the keys of `STATE_CODES` are exactly the states in `STATES`;
   - every code is an `int` (not a `bool`) from 1 to 239;
   - no two states share a code.
3. The code space:
   - **0** is never sent in a session. The data lines rest at 0 between codes, so a decoded 0 always means a fault.
   - **1–239** belong to tasks. A code must be unique within its own task only, because every receipt carries its task's codes.
   - **240–255** are reserved for framework codes.
   - Outside sessions, bringup tools and the Teensy hardware suite may send any value, 0 and 255 included.

### Framework codes

4. Framework codes mark session-level events that belong to no task. The first are ADR-019's session phases, one code per phase.
5. They're declared in one constant in the controller module, with unique values from 240 to 255.
6. Each framework code is sent together with a record on the main bus that carries the code into `events.tsv`. For session phases, that record is ADR-019's `SessionPhase` message.

### Sending

7. The controller sends the destination state's code on every state entry, re-entries included. It sends the code from `_on_state_change()` through `SyncInterface.send_event_code()`, and puts the same code in that transition's `StateTransition.event_code`. Framework codes go out through the same `send_event_code()` path.
8. In a session, only the controller sends event codes. Tasks never call `send_event_code()`, and the Teensy never strobes a code of its own.
9. `SyncConfig.code_map`, `EventCodeMap`, and `SyncProcess`'s sending from `StateTransition` messages are removed.

### Records

10. `events.tsv` keeps its columns. `event_code` holds the code sent with each state transition or framework record, and `TrialEvent` rows keep 0.
11. Segment and session receipts list every code the session can send under `event_codes`, as entries such as `{"code": 10, "kind": "state", "name": "move_to_center"}`. Task codes have `"kind": "state"`, and framework codes have `"kind": "framework"`.

### Unchanged

12. ADR-014's wire format and `E<code>` command, ADR-020's decoding, the firmware, and the SpikeGLX path.
13. Trial structure. A task that re-enters a state within a trial, as center-out does after `left_center_early`, keeps the same trial and condition.

## Rationale

**Codes belong to tasks.** A code names a state of one task. Declared next to `STATES`, it's reviewed in the same diff and versioned with the task. In rig config, where `code_map` lived, a task's codes would depend on which rig ran it, and every rig file would repeat every task's map. In the firmware, adding a state would mean reflashing.

**Every state, every entry.** A code goes out exactly when its state is entered, with no exceptions.
- The NEV becomes a copy of the state sequence, so matching it against `events.tsv` is one to one.
- Coverage no longer depends on authors remembering. A task gets codes by having states.
- Re-entries are marked, so a broken center hold is timestamped on the neural clock.
- Trials stay easy to find. A task enters `INITIAL_STATE` once per trial, at the trial's end: on `trial_end`, or through ADR-019's `_force_abort` when a release ends the trial early. Its code therefore closes every trial. The machine starts in `INITIAL_STATE` without entering it, so no code is sent at setup; the first trial after each arming follows ADR-019's `active` phase code instead. The planned loader segments trials by `trial_number` in `events.tsv` either way.

**Codes mark transitions, not stimuli.** The machine runs `_on_state_change()` after the destination state's `on_enter` callbacks, so a code marks the transition on the host clock. Stimulus onsets come from `display.tsv` and the photodiode. Command times, rewards included, come from `teensy_commands.tsv`.

**A decoded 0 is always an error.** The firmware returns the data lines to 0 after every strobe. ADR-020 found that reading the wrong byte decodes every code as 0, a fault that went unnoticed because 0 was a valid code. Its strict decoder now catches that case. With 0 outside the code space, any other fault that zeroes the code byte is an error too.

**Numbering per task.** ADR-014 suggested per-task ranges, but globally unique codes would matter only if one recording mixed tasks or had to be decoded without its receipt. A segment runs one task, and ADR-020 already makes its receipt necessary for decoding, so tasks can reuse numbers. ADR-014's framework range survives as the reserved block.

**A reserved block for events outside any task.** Session phases span many trials and run around the task's machine, so no task's `STATE_CODES` can hold them. A reserved block keeps them distinct from every task's codes. Declaring them in the controller puts them in every receipt, and sending them through the same path gives them the same host-side records as state codes.

**Only the host sends codes.** Every code in the NEV then has a line in `teensy_commands.tsv`, and the strobe queue that the alignment step models is the host's alone. Events the Teensy timestamps itself, such as ADR-019's handle edges, reach the neural clock through the uplink's echoes instead (ADR-023).

### Alternatives considered and rejected

- **Explicit calls in task callbacks** (center-out at `1d00d7d`). The controller can't know which code a callback sent, so `events.tsv` can't record it. A forgotten call is silent, and receipts can't list the codes.
- **`SyncConfig.code_map`.** The codes would live in the rig layer, two sending paths could fire for the same transition, and nothing checks the map against the task's states.
- **Codes assigned from the order of `STATES`.** There would be nothing to declare, but inserting a state would renumber every later one. The same state would carry different codes across versions, and the numbers shown in Trellis would stop meaning anything stable.
- **Once-per-trial codes for chosen states** (center-out's 10). They need a per-state exception that authors must specify and the controller must honor, they leave re-entries unmarked, and the trial boundary they mark already comes from the `INITIAL_STATE` code.
- **A framework trial-start code.** Redundant with the `INITIAL_STATE` code, and it would add a code to every trial-boundary burst.
- **Codes sent by the Teensy itself**, such as a strobe on every handle edge. Such a code has no host-side write record, and it delays queued host codes where the host log can't see it. It also can go out only after the firmware has debounced the edge and finished any strobe in progress. ADR-019 records why the Teensy's own timestamps are the better record.

## Consequences

- **Tasks.**
  - `CenterOutTask`'s constants move into `STATE_CODES` with their values unchanged, and `iti` gets a code.
  - `move_to_center` sends 10 on every entry. A broken center hold reads 10, 11, 10, 11 in the NEV, where #222 gave 10, 11, 11.
  - `CupTask` sends codes for the first time.
  - The template task and `docs/task_authoring_guide.md` show `STATE_CODES`, and the shipped-task tests check it.
- **No task codes outside states yet.** A task that needs a code for something other than a state entry needs an amendment to this ADR: an `EVENT_CODES` map, `"kind": "event"` in receipts, and one `BaseTask` method that sends the code and publishes the matching `TrialEvent`, so `events.tsv` records it. Until then, tasks can't send one.
- **Configs.** The `code_map` blocks are removed from every shipped config.
- **Alignment (planned io package).**
  - Each code has two host-side records: its `events.tsv` row, from a `StateTransition` or a framework record, and its line in `teensy_commands.tsv` with the write time.
  - Codes arrive in bursts, and the firmware blocks for about 2 ms per code (500 µs settle, 1 ms strobe, 500 µs clear), so it strobes the codes in a burst about 2 ms apart. The alignment step has to model that queue rather than count the delay as error. Bursts come from three sources:
    - **A normal trial boundary.** `INITIAL_STATE` lasts no time there: the ITI is spent in the terminal state, and the next trial starts in the same controller tick. Its code and the next state's code are written within a millisecond of each other.
    - **An abort or a stop (ADR-019).** The `INITIAL_STATE` code is followed at once by a phase code.
    - **An arming.** The `active` phase code is followed at once by the first trial's first state code.
  - A segment that starts mid-trial has no boundary code before its first trial. The first trial after each arming follows ADR-019's `active` phase code.
- **Receipts.** The code list makes a segment decodable without the task's source. A reader treats a receipt that lacks it as an error, as ADR-020 does for `event_code_byte`.
- **Tests.** `MockSync` records the controller's codes, so task tests can assert one code per transition. Every test task declares `STATE_CODES`.
- **Docs.** When this ADR is implemented, the task-controller paragraph in `docs/architecture.md` changes to say that every state entry sends the state's declared code. Until then it correctly describes today's code. ADR-014's status line records the amendment.
- **SpikeGLX (planned).** The OneBox records the same strobes, so this ADR applies there unchanged.
