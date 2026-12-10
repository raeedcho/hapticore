# ADR-018: Per-trial parameter distributions

**Status:** Accepted. The "Mid-session updates" section is amended by ADR-021.
**Date:** 2026-11-24

## Context

Primate tasks routinely vary timing parameters from trial to trial so the animal cannot anticipate events. Typical examples are hold durations, inter-trial intervals, and delay or preview periods. Before this decision, a task author had two options:

- **Sample inside an `on_enter_*` callback.** The value is invisible to `PARAMS` and unvalidated. It is unlogged unless the author remembers to pass it to `log_trial()`.
- **Pre-generate values into `task.conditions`.** This works and is logged. But it mixes random nuisance values into the block-balanced condition design and still bypasses `ParamSpec` validation.

A placeholder design proposed two things: a `distribution` field on `ParamSpec`, and pre-sampling every trial's values into the condition list at session start. By the time the feature came up, the codebase had moved in ways that rule that design out.

- **`self.params` is already per-trial state.** Since CC-A.2 (#121), `TaskController` queues `ParamUpdate` messages and applies them in `_apply_pending_params()` at every trial boundary. Values pre-baked at session start would silently ignore a mid-session change.
- **Open-ended sessions have no up-front sequence.** With `num_blocks: null`, `TrialManager` generates blocks lazily in `advance()`.
- **Values must be fixed before any callback runs.** The shipped tasks call `log_trial()` before arming the ITI timer, so an ITI sampled when first read would never be logged. `CupTask` reads `pendulum_length` twice: for its visuals in `on_trial_start()` and for the force field in `on_enter_reach()`. The two reads must agree.
- **There was no session seed.** `SessionManager` constructed `TrialManager` without one. Trial order came from OS entropy and was never recorded.
- **Per-trial parameter values were not on disk.** `trials.tsv` recorded `condition` and `extra_data`. Reconstructing the parameters in effect on a given trial meant replaying `param` rows from `events.tsv` on top of a segment's `active_params`.
- **Bounds are per-parameter, but stability is not.** ADR-010 notes that the virtual coupler's stability margin is empirical. It comes from the operator's hand impedance and the device's own mass, not from a formal bound on any single parameter. Independent per-trial draws of `coupling_stiffness` and `coupling_damping` would sweep the whole K×B box, including combinations nobody has feel-tested.

## Decision

### Declaration

A parameter becomes distributional only in the experiment config. A mapping value under `task.params`, discriminated by its `type` key, specifies a distribution. A scalar value is a constant, as before. `ParamSpec.default` stays a scalar.

Task parameters are scalars (`int`, `float`, `str`, `bool`), so a mapping value always denotes a distribution:

```yaml
task:
  params:
    hold_time: {type: uniform, low: 0.3, high: 0.7}
    preview_duration: {type: truncated_exponential, scale: 0.4, low: 0.5, high: 2.0}
    iti_duration: {type: truncated_normal, mean: 1.0, std: 0.2, low: 0.6, high: 1.4}
```

### Opt-in

`ParamSpec` gains `randomizable: bool = False`.

- Only numeric (`int` or `float`) parameters that declare both `min` and `max` may set it. `ParamSpec` rejects any other combination at construction.
- A distribution configured for a parameter that is not randomizable is rejected.

### Distribution types

All distribution parameters use the task parameter's own unit: SI, with meters for spatial values per ADR-011.

| `type` | Keys | Meaning |
|---|---|---|
| `uniform` | `low`, `high` | Uniform on [low, high]. |
| `truncated_normal` | `mean`, `std`, `low`, `high` | A normal with the given mean and standard deviation, restricted to [low, high]. `mean` and `std` describe the parent normal, not the truncated result. [low, high] must hold at least 0.1% of the parent's probability mass. |
| `truncated_exponential` | `scale`, `low`, `high` | Density proportional to exp(−x/scale) on [low, high]. By memorylessness, this equals `low` plus an exponential with mean `scale`, cut off at `high − low`. The realized mean is below `low + scale`. |
| `choice` | `values`, optional `weights` | One element of `values`, drawn independently each trial with probability proportional to `weights` (equal if omitted). Draws are not block-balanced. |

Validation rules for the specs themselves:

- Numbers: `low < high`, `std > 0`, `scale > 0`. Every number's magnitude is at most 1e300, and `std`, `scale`, and `weights` are at least 1e-300 (numerical limits that keep the samplers' arithmetic finite).
- `choice`: at least two values, no booleans, and one positive weight per value if weights are given.
- Unknown keys are rejected.

Type compatibility:

- Continuous types apply only to `float` parameters.
- `int` parameters accept only `choice`, and its values must themselves be valid for the parameter.

### Semantics

- **When draws happen.** Once per trial, in `TaskController._start_next_trial()`, the controller draws one value for each distributional parameter, in `PARAMS` order. This happens after pending `ParamUpdate`s are applied and before `on_trial_start()`. The trial's values, constants and draws, are then written into `task.params` in place.
- **Draws are frozen for the trial.** Re-entering a state, for example after a broken hold, reuses the trial's value. A parameter read in two places in one trial has the same value in both. Tasks that want independent draws declare two parameters.
- **`task.params` only ever holds scalars.** Before the first trial, a distributional parameter holds its validated `ParamSpec.default`.
- **Task code is unchanged.** Callbacks read `self.params[name]` whether the parameter is constant or distributional. `self.current_condition` is not touched.
- **`TaskController` owns sampling.** `TrialManager`'s role is unchanged: it handles condition order and block structure.

### Validation

- **At config load,** `TaskConfig` validates the schema of every mapping-valued parameter. Values remain plain dicts in the loaded config, so `config_snapshot`, `initial_params`, and `ParamUpdate` payloads stay JSON-native.
- **At `TaskController.setup()` and for each `ParamUpdate`,** the controller checks the spec against the `ParamSpec`:
  - the parameter is randomizable;
  - the type is compatible;
  - the distribution's support lies within `[min, max]`.
- **No runtime bounds check is needed.** Every distribution's support is a closed, finite interval or a finite set, so the containment check guarantees every draw is in bounds. Samplers clamp to [low, high] to absorb floating-point rounding.
- **Sampling** uses the inverse CDF from the standard library, with one uniform draw per sample and no rejection loops.

### Mid-session updates

`ParamUpdate.new_value` may be a scalar or a distribution spec for a randomizable parameter. Either is validated as above and applied at the next trial boundary, so a parameter can switch between constant and distributional mid-session. The republished `ParamUpdate` carries the previous and new *configured* values.

### Seeds and streams

- **The session seed.** `TaskConfig.seed` is `int | None`, with 0 ≤ seed < 2³². When it is `None`, `SessionManager` draws a seed at construction. It stores a copy of the config holding the effective seed, so every `config_snapshot` records it and a receipt's config reproduces the trial order.
- **Independent streams.** All session randomness derives from that seed. Stream *k* is `numpy.random.SeedSequence(seed, spawn_key=(k,))`, and each stream seeds its own `random.Random`.
  - Stream 0 orders trials (`TrialManager`).
  - Stream 1 draws parameters (`TaskController`).
  - New consumers of randomness take the next unused *k*. Existing assignments never change.
- **Outside a session.** A `TaskController` built outside a `SessionManager`, such as in tests or scripts, uses an unseeded stream.

### Records

- **`trials.tsv`.** `TrialResult` gains `params`: the trial's full resolved parameter values, constants and draws. `trials.tsv` gains a matching `params` JSON column between `condition` and `extra_data`.
- **Configured values elsewhere.** Segment `active_params` and the `old_value`/`new_value` of a republished `ParamUpdate` hold *configured* values (a scalar or a spec dict), never a single trial's draw.
- **Configured-value history.** `config_snapshot` holds only the configuration at session start; a mid-session `ParamUpdate` never changes it. A segment's configured values are its `active_params` at segment start, updated in order by the rows of that segment's `params.tsv`. Those rows are written only while recording, so a change applied between segments first appears in the next segment's `active_params`.
- **`params.tsv`.** Applied `ParamUpdate`s go to their own per-segment `params.tsv`, not `events.tsv`.
  - Columns are `timestamp_s`, `trial_number`, `param`, `old_value`, and `new_value`.
  - `trial_number` is the first trial that uses the new value.
  - Both values are JSON-encoded, so each column parses with `json.loads` whether it holds a scalar or a spec.
  - A segment with no changes has a header-only file. Rejected requests never reach the log.
  - `events.tsv` keeps only state transitions and trial events, as ADR-016 describes.
- **The logged values are authoritative.** They record what each trial used. The seed is for regenerating sequences and for debugging. Trials run before recording starts, such as GUI test trials, consume draws, so a recording's *k*-th draw can't be predicted from the seed alone.

## Rationale

**Distributions live in config, not `ParamSpec`.**
- Experiment design belongs in the recipes under `configs/experiments/`, and task code holds mechanics. Changing a hold range should not require a Python change.
- A `default`-plus-`distribution` pair on `ParamSpec` would give two answers to what a parameter's value is.
- A scalar default keeps "reset to default" trivial for the control center.
- No distribution ever lives only in task code, so every spec a session uses is in its data record. The specs in effect at session start are in `config_snapshot`. Later changes are in each segment's `active_params` and `params.tsv` (see Records).

**Opt-in, with mandatory bounds.**
- Per-parameter bounds cannot express the joint stability region of coupled physics parameters (ADR-010). Making a parameter randomizable is therefore a task-author decision, reviewed in code, rather than something any config file can do to any parameter.
- None of the shipped tasks' timing parameters declared bounds, and `TimerManager.set()` accepts a negative delay without complaint. Requiring bounds at opt-in makes the containment check meaningful and gives the control center ranges for its editors.

**`self.params` is the read site.**
- It already changes at trial boundaries, so this extends existing semantics rather than adding a second place to look.
- The placeholder's alternative put distributional values in `current_condition` and constants in `params`. That would make task code depend on how a config file declares each parameter.

**One draw per trial, at trial start.**
- Freezing values before any callback is what makes them loggable (the ITI case) and consistent within a trial (the `pendulum_length` case).
- It also means breaking and re-entering a state cannot re-roll a duration.
- Drawing after pending updates means a changed spec takes effect on the very next trial.

**The controller samples, not `TrialManager`.**
- `TrialManager` never sees `ParamSpec`s or `ParamUpdate`s.
- `advance()` runs before pending updates are applied, so sampling there would apply changes a trial late.
- Pre-sampling at block generation fails for open-ended sessions and for mid-session updates.

**Full parameter values per trial, not draws in `condition`.**
- Conditions are the block-balanced design. Continuous draws in `condition` would make every trial's condition unique and break grouping by condition downstream.
- Logging every parameter, not only the draws, makes each `trials.tsv` row self-describing, including the effect of mid-session changes. The cost is about 0.5 KB per trial for `CupTask`.
- A JSON column matches `condition` and `extra_data`. BIDS or NWB conversion can expand it into per-parameter columns.

**Parameter changes get their own file.**
- Before this decision, `param` rows packed `old->new` into `events.tsv`'s `event_code` column, which otherwise holds integer codes. Every loader had to special-case those rows, and splitting on `->` is ambiguous when a value contains it.
- Typed columns make the configured-value history loadable as-is for the trialframe loader and NWB conversion.
- Notes and trial results already get their own files for the same reason.

**`scale`, not `mean`, for the exponential.** A truncated exponential's realized mean is not its parameter, and the name `mean` invites exactly that mistake.

**`choice` draws independently.** Balanced discrete levels already have a mechanism with block balancing: the conditions list. `choice` is for i.i.d. variation.

**Standard-library inverse-CDF sampling.** It is exact, takes bounded time on the trial path, and adds no dependency. scipy is present in the pixi environment only for PsychoPy and is not a hapticore dependency.

**Separate seeded streams.** With separate streams, enabling a distribution never reorders trials for a given seed. `SeedSequence` is NumPy's mechanism for deriving independent streams from one seed, and NumPy is already a dependency.

## Consequences

- **Existing tasks gain variation through config alone.** Once their timing parameters opt in, `CenterOutTask` and `CupTask` vary trial to trial with no changes to task callbacks.
- **Shared parameters get one draw.** `CenterOutTask` uses one `hold_time` for both of its holds, so both holds receive the same draw. Independent center and target holds require splitting the parameter.
- **On-disk formats change.**
  - `trials.tsv` gains a `params` column.
  - Parameter changes move from `events.tsv` `param` rows to a new `params.tsv`. Its values are JSON, so a string value now appears quoted.
  - `events.tsv` holds only state transitions and trial events, so its `event_code` column is always an integer.
- **Mapping values are reserved.** Mapping-valued task parameters always denote distributions, so a dict-typed task parameter cannot be added.
- **Specs merge across config layers key by key.** This is the same as any other mapping. Only the merged result is validated, against its final `type`.
  - Changing one key, such as only `high`, keeps the rest of the lower layer's spec.
  - Changing `type` works when every inherited key is valid for the new type, and the inherited values then apply silently. For example, `{type: truncated_normal, mean: 0.5, std: 0.1}` over a `uniform` spec keeps the uniform's `low` and `high`.
  - Changing `type` fails at load when an inherited key isn't valid for the new type. For example, `mean` and `std` are left behind when a `truncated_normal` becomes `uniform`.
  - A merged spec can also fail for other reasons: a lower layer's `weights` may no longer match an overridden `values`, or an overridden `high` may fall below an inherited `low`.
  - A scalar and a spec replace each other outright; only spec over spec merges. An override that changes `type` should restate every key the new type uses. When a lower layer's keys are invalid for the new type, keep that layer's value scalar or set the spec in only one layer.
- **`--fast` overrides distributions.** It replaces every `float` parameter with unit `s` by 0.001, distributions included. The `--fast` smoke run therefore does not exercise distributions, and their coverage comes from controller and integration tests.
- **Draws are independent per trial.** The following are not supported:
  - stratified sampling within blocks;
  - joint or correlated distributions;
  - adaptive (staircase) procedures.

  The per-trial resolution step in `TaskController` is the natural place to add any of them later.
- **The control center must handle specs.** Its parameter panel (CC-C.4) must display configured specs, not just scalars. `ParamSpec.randomizable` and the bounds tell it which editor to show.
- **Analysis reads `trials.tsv`.** Analysis code reads per-trial parameter values from the `trials.tsv` `params` column. It uses `params.tsv` only for when and how configured values changed, never to reconstruct what a trial used.
