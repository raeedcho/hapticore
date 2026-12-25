# ADR-021: Mid-session parameter editing

**Status:** Accepted. ADR-024 resolves this ADR's `set_field()` failure consequence.
**Date:** 2026-12-10
**Amends:** ADR-018, section "Mid-session updates"

## Context

The Control Center's Parameters panel (#162) is the first producer of mid-session parameter changes. The receiving side has existed since CC-A.2 (#121): `TaskController` subscribes to `TOPIC_PARAM`, queues each `ParamUpdate` it receives, and applies the queue at the next trial boundary. It republishes each applied change on `TOPIC_EVENT`, and `DataLoggerProcess` writes it to `params.tsv` (ADR-018).

`TOPIC_PARAM` was chosen so that one message would reach two consumers. The controller would apply it and the logger would record it, so the GUI would neither change `task.params` itself nor write a log record. That premise ended almost at once:

- CC-A.2 had the controller republish the change it actually applied, with the real old value and the first trial to use it.
- CC-A.4 (#125) logged that record instead of subscribing the logger to `TOPIC_PARAM`.

From then on the request had a single consumer. ADR-018 later made applied-only logging explicit. With no publisher, nothing exercised the request path until the panel.

Reading the code at `6bb074e` for the panel found the following.

- **Only one process can reach the subscription.** The controller runs inside the Control Center, ticked by `SessionPanel`'s QTimer on the Qt main thread. Its SUB socket connects only to the session's own `EventPublisher`, so no other process can publish to it. The CLI does not create the subscription.
- **Requests get no reply.** An invalid update produces a log warning at the next trial boundary, and the GUI never learns of it. The CC-A plan had the GUI validate before publishing, which means a second copy of the checks. Since ADR-018 those checks include distribution parsing, type compatibility, and support containment.
- **Some updates apply a trial late.** `tick()` reads the socket only while trials run, but `start_first_trial()` applies pending updates before the first tick. An edit made before Start Trials, or while trials are stopped, takes effect one trial later than intended. The separate session and trial lifecycles arrived with CC-C.2 (#141), after CC-A.2.
- **Updates are not batched.** Updates are queued and applied one at a time, so nothing guarantees that changes sent together reach the same trial. Two changes to one parameter before a boundary are both applied and both logged.
- **Every parameter is updatable.** The controller accepts a change to anything in `PARAMS`. ADR-018 made `randomizable` opt-in because per-parameter bounds cannot express the coupled stability region of the haptic rendering parameters (ADR-010). Mid-session, the subject feels a change before anyone has tested it by hand.
- **Some changes have no effect.** `CenterOutTask.num_targets` is never read. `target_distance` is read only for conditions without a `target_position`, and every shipped condition has one. A change to either would be logged although behavior did not change.
- **Python bounds are looser than the server's.**
  - `CupTask.coupling_stiffness` allows 0.0, which `CartPendulumField` rejects.
  - `ball_mass`, `cup_mass`, `pendulum_length`, and `spill_threshold` declare no bounds, but the server requires them to be positive. `angular_damping` also has no bounds, and the server requires it to be non-negative.
  - When the server rejects a `set_force_field` command, it keeps the previous field, and `BaseTask.set_field()` discards the error. `trials.tsv` then records the rejected value as the one the trial used.

  Config files can trigger this today. Mid-session editing makes it easier to hit.

## Decision

### Editable parameters

- `ParamSpec` gains `editable: bool = False`. Only an editable parameter can change mid-session.
- The rule matches `randomizable`. Only `int` or `float` parameters that declare both `min` and `max` may be editable, and `ParamSpec` rejects any other combination at construction.
- A randomizable parameter is always editable, so code checks `editable` alone.
- The controller enforces editability. The Control Center shows every parameter but lets the experimenter change only editable ones.
- An editable parameter passed to a force field declares bounds at least as strict as that field's `update_params()` checks. `ParamSpec` bounds are inclusive, so a value the server requires to be positive needs a positive `min`.

### Requests

- `TaskController.request_param_updates()` takes a mapping from parameter names to new configured values. Each value is a scalar or, for a randomizable parameter, a distribution spec (ADR-018).
- It validates every entry: the name must be known, the parameter must be editable, and the value must pass the checks a config value passes at setup.
  - If any entry fails, it raises `ParamUpdateError`, a `ValueError` carrying one message per failing parameter, and queues nothing.
  - Otherwise it queues every entry.
- The queue holds at most one pending value per parameter. A new request replaces the pending value. Requesting the parameter's current configured value withdraws a pending change.
- The Control Center calls this method directly, on the thread that calls `tick()`.
- The `TOPIC_PARAM` subscription is removed, along with the `TaskController` arguments it needed and the `TOPIC_PARAM` constant.

### Application and records

- Pending changes are applied in `_start_next_trial()`, as before: after the trial manager advances and before parameters are drawn.
  - A change takes effect on the next trial started.
  - That includes the first trial after Start Trials, whether the session has just started or trials are resuming.
  - All changes pending at a boundary take effect on the same trial.
- Each parameter changed at a boundary produces one applied `ParamUpdate` on `TOPIC_EVENT`. Its `old_value` is the configured value before the boundary. The formats of `params.tsv` and `trials.tsv` are unchanged.
- Requests are never logged. A replaced or withdrawn request leaves no trace, since no trial used it.
- Applying a change emits no event code.

### Control Center

- Edits are staged and submitted together by Apply, as one `request_param_updates()` call. Revert discards staged edits.
- The restore value for a parameter is its configured value at session start, not `ParamSpec.default`. This replaces ADR-018's remark that a scalar default makes "reset to default" trivial.
- Validation messages come from the controller and are shown beside the parameters they name.

## Rationale

**A method call, not PUB/SUB.**
- The panel and the controller share a process and a thread. A method call is the in-process form of request and reply. The panel gets the controller's own verdict at once, from the same checks that validate config at setup, with no second copy in the GUI.
- The logging argument for `TOPIC_PARAM` no longer applies. What gets logged is the change the controller applied, and that still travels the event bus to `DataLoggerProcess` (ADR-016). The behavior log is still written only from the bus.
- The call also fixes late application: the queue fills when the experimenter clicks Apply, not when a later tick reads a socket.
- If the controller ever leaves the GUI process, requests will need replies, which in this codebase means DEALER/ROUTER. Its handler would call this same method. PUB/SUB was never able to carry replies.

**Opt-in editability.**
- The argument for opt-in randomization in ADR-018 applies unchanged. Whether a coupled rendering parameter may change during a session is a task-author decision, reviewed in code.
- Opt-in fails safe. A forgotten flag leaves a parameter read-only. A forgotten opt-out would leave a stiffness editable.
- Required bounds give the editor its range and make the bounds check meaningful mid-session, as they do for distributions.
- A randomizable parameter may take any value in `[min, max]` on any trial with no one choosing, so a person may set it between trials. A second flag would only add a contradictory combination to reject.

**Bounds at least as strict as the server's.** A rejected field leaves the previous one active, and the task never learns of it. A value that passes Python validation but fails in C++ therefore produces a trial nobody intended, logged as though it ran as configured. Until `set_field()` reports server errors, Python validation is the only check whose failure the experimenter sees.

**All-or-nothing batches.** Changes made together are meant to start together. A partly applied batch is a parameter set nobody chose.

**One pending value per parameter.** A value no trial used is not data. `params.tsv` stays a record of what changed between trials, and withdrawing a mistaken change needs no separate mechanism.

**Restore to the session-start value.** Mid-session, the reference point is the experiment's recipe. `ParamSpec.default` can be a value the experiment never used, and it cannot be a distribution spec.

**No event code.** `params.tsv` ties every change to the first trial that used it, and the existing trial events already align trials with neural data. A dedicated code would add no information and would use up a code value.

## Consequences

- **Parameters are fixed unless opted in.** A parameter cannot change mid-session until its `ParamSpec` sets `editable=True` (or `randomizable=True`) with bounds.
  - The shipped tasks opt in their timing parameters, `reward_ms`, their target sizes, and `CupTask.spill_threshold`.
  - These stay fixed for the session: rendering stiffness and damping, masses and pendulum length, geometry and display parameters, and `CenterOutTask.num_targets` and `target_distance`.
- **`CupTask`'s bounds tighten.** Its cart-pendulum parameters gain bounds matching the server's checks, whether or not they are editable, because the failure mode is the same from a config file. A config that sets `coupling_stiffness: 0` now fails at task setup, instead of leaving the preview spring holding the hand through the reach.
- **One `params.tsv` row per parameter per boundary.** The file formats are unchanged, but superseded and withdrawn requests no longer produce rows.
- **`ParamUpdate` is only a record.** The controller publishes one when a change takes effect. It is no longer a request format.
- **No path outside the Control Center.** The CLI never had a way to change parameters mid-session, and now no message does either. A scripted or remote path would need the DEALER/ROUTER handler described above.
- **`BaseTask.set_field()` still discards server errors.** Matching bounds cover the per-parameter checks the server makes today. A future server check that per-parameter bounds cannot express, such as a joint limit on stiffness and damping, would need `set_field()` to report failures first.
