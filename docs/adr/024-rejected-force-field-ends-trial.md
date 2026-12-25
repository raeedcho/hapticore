# ADR-024: A rejected force field ends the trial

**Status:** Accepted
**Date:** 2026-12-19
**Amends:** ADR-019, by building its trial-abort path ahead of the session phases and adding rejected force fields as a second trigger

## Context

When the haptic server rejects a `set_force_field` command, the task never finds out:
- **The server keeps the previous field.** It answers `success: false` with an error message.
- **The response is thrown away.** `HapticClient.send_command()` never raises. It returns `success: false` both for a rejection and for a command that got no valid reply (a timeout, a socket error, or a malformed reply), and `BaseTask.set_field()` discards the response.
- **The task carries on with the wrong forces.** Its model of the forces on the hand no longer matches the field the device renders. In `CupTask`, a rejected `cart_pendulum` leaves the preview spring holding the hand at the start target until the reach times out. Nothing in the logs, the GUI, or the behavior record says why, and ADR-021 noted that `trials.tsv` then records the rejected value as the one the trial used.

AGENTS.md requires ParamSpec bounds at least as strict as each field's checks, so random draws (ADR-018) and mid-session edits (ADR-021) shouldn't produce rejections. What remains:
- bugs;
- parameters computed from state, such as positions taken from conditions or from the hand;
- non-finite values, which the server rejects since #201.

Two facts constrain the design:
- **`set_field()` runs inside transition callbacks.** Raising there would stop a transition midway, so no `StateTransition` would be published and no event code sent (ADR-022).
- **ADR-019 already defines how the controller ends a trial early,** for handle releases. That path isn't built yet.

## Decision

### Detecting a failure

1. **`CommandResponse` gains `no_reply: bool = False`.** `HapticClient` sets it on every response it builds itself because no valid reply arrived. A response from the server never sets it.
2. **`set_field()` records failures for the controller.** On a failed response it logs an ERROR naming the field type and the error, and records the failure. It still returns nothing and never raises, and tasks don't check anything.

### How the controller responds

3. **Between transitions, never inside them.** The controller handles a recorded failure at the start of each `tick()` and after each tick step that runs task code. It never acts from inside a transition callback.
4. **A rejection during a trial ends the trial** through ADR-019's abort path, with outcome `field_error`:
   1. Cancel the task's timers.
   2. Log the trial with outcome `field_error`, with the field type and the server's message in its extra data. If the trial has already logged an outcome, log nothing more.
   3. Call `on_trial_end()` with the trial's logged outcome.
   4. Fire `_force_abort`, the wildcard transition into `INITIAL_STATE`, unless the task is already there.

   The next trial then starts unless trials are stopping. The aborted condition is consumed, as ADR-019's aborts consume theirs by default.
5. **Three in a row stop trials.**
   - The controller counts consecutive trials that had a rejection; a trial without one resets the count.
   - At three, it stops starting trials, the same way "stop after trial" does. It also records a stop reason and logs it at ERROR.
   - The session stays up, so the experimenter can fix the parameter in the editor and start trials again.
6. **No reply stops trials at once.** A failure with `no_reply` ends the trial the same way, then stops trials immediately, with a stop reason.
   - The controller sends no further command to fix the field. After no reply, nobody knows which field is active.
   - The server's heartbeat watchdog covers a server that has died.
7. **Failures outside a trial.**
   - **During setup:** a failure fails setup, with an error naming the field and the message, so a session never starts trials on a broken field.
   - **Between trials:** a failure while the task is in `INITIAL_STATE`, with the trial's outcome logged, is logged and counted, but nothing is aborted.

### Reporting

8. A failure appears in:
   - the session log, as the ERROR line from `set_field()` and, if trials stop, the controller's stop reason;
   - `trials.tsv`, as outcome `field_error` when the failure is detected before the trial outcome is logged; if the outcome was already logged, no second trial row is written.
   - `events.tsv`, as the `_force_abort` transition;
   - `fields.tsv`, once RC.4 adds it, as the command with its response;
   - the Control Center's status, as the stop reason, when the controller stops trials.

### Unchanged

9. The server stays the only authority on whether a field is valid. Python doesn't validate field parameters, and the AGENTS.md rule on ParamSpec bounds stays.
10. Tasks don't change. No task code checks the result of `set_field()`.

## Rationale

**End the trial.** A rejected field means the trial no longer runs as designed. Its forces aren't the ones the task assumes, so its data can't be analyzed as that condition, and the old field can hold the hand in place. Ending the trial marks it invalid, and the task returns to a state whose next trial sets its own fields.

**Continue, then stop after three.** A rejection of a parameter computed from state can be a one-off at the edge of the workspace, and ending one trial costs one condition. A rejection that repeats is a bug or a bad config. Stopping after three keeps the session from burning through its conditions, and the experimenter can fix the parameter without restarting it.

**No reply is worse than a rejection.** After a rejection, the server reports that the previous field is still active. After no reply, nobody knows which field is active, so continuing would have no basis.

**Act between transitions.** Deferring to the tick avoids stopping a transition midway, and it's the same pattern `_trial_ended` already uses to defer trial advancement.

**One abort path.** ADR-019 needs the same steps for releases. Building them now gives one tested path with two triggers. ADR-019's rules carry over unchanged: `_force_abort` never re-enters `INITIAL_STATE`, and it never logs a second outcome.

**No validation in Python.** Copying the server's limits into Python would create two sources of truth that drift apart. The bounds rule already keeps draws and edits valid, and this ADR catches what's left.

**A field, not error text.** Telling a timeout from a rejection by matching error strings would break whenever a message changes.

### Alternatives considered and rejected

- **Raise and end the session.** Raising inside a callback leaves the machine mid-transition, and ending a primate session over a one-off rejection wastes it.
- **Log and continue with the previous field.** That's today's behavior plus a log line. The trial still runs with forces the task didn't ask for.
- **Fall back to `null`.** The trial still runs with a field the task didn't ask for. `null` also drops background constraints mid-trial, such as center-out's z-channel.
- **Stop on the first rejection.** That loses the rest of the session to a one-off.
- **Validate field parameters in Python first.** That gives two sources of truth for the same limits.

## Consequences

- **`set_field()`'s contract.** It still returns nothing and never raises. A task can no longer assume its field applied, but it never has to check: the controller ends the trial.
- **A new outcome.** `field_error` joins the outcome vocabulary, and analyses exclude it like any other invalid trial.
- **ADR-019.** Part of its step 3 is built here: `_force_abort`, the abort bookkeeping, and its rules. ADR-019 adds the release trigger, `abort_timeout`, and retry. Its status line records the change.
- **The count is a constant.** Three is a constant in the controller, not a config field.
- **The Control Center** shows the stop reason as an error status when the controller stops trials.
- **AGENTS.md.** The ParamSpec bounds rule keeps its requirement, but its reason changes: a rejection now ends the trial instead of passing silently.
- **RC.4.** Its record of field commands still applies, but its note that tasks don't react to a rejection is out of date. It depends on this ADR's implementation, since both change `set_field()`.
