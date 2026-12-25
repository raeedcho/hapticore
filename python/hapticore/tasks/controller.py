"""Task controller: orchestrates task execution with state machine and main loop.

The TaskController wires together the task, transitions state machine, timer,
trial manager, haptic interface, and event bus. It runs the main loop that
polls haptic state, checks timers, and dispatches triggers.
"""

from __future__ import annotations

import logging
import math
import random
import signal
import threading
import time
from collections.abc import Mapping
from typing import Any

from pydantic import ValidationError
from transitions import Machine

from hapticore.core.distributions import (
    Choice,
    TruncatedExponential,
    TruncatedNormal,
    Uniform,
    format_distribution_error,
    parse_distribution,
)
from hapticore.core.interfaces import (
    AudioInterface,
    DisplayInterface,
    HapticInterface,
    SyncInterface,
)
from hapticore.core.messages import (
    TOPIC_EVENT,
    ParamUpdate,
    StateTransition,
    serialize,
)
from hapticore.core.messaging import EventPublisher
from hapticore.tasks.base import BaseTask
from hapticore.tasks.timer import TimerManager
from hapticore.tasks.trial_manager import TrialManager

logger = logging.getLogger(__name__)

# Consecutive trials with a rejected force field before trials stop (ADR-024).
_MAX_CONSECUTIVE_FIELD_ERRORS = 3

# isinstance() needs the concrete classes; ``Distribution`` is an Annotated union.
_DISTRIBUTION_TYPES = (Uniform, TruncatedNormal, TruncatedExponential, Choice)


class ParamUpdateError(ValueError):
    """A mid-session parameter request failed validation; nothing was queued.

    ``errors`` maps each failing parameter name to its message.
    """

    def __init__(self, errors: dict[str, str]) -> None:
        self.errors = errors
        super().__init__("; ".join(f"{k}: {v}" for k, v in errors.items()))


class TaskController:
    """Orchestrates task execution: state machine, trial management, and main loop.

    CLI lifecycle::

        controller = TaskController(config, hardware)
        controller.setup()
        controller.run()          # blocks until session complete or stopped
        controller.teardown()

    GUI lifecycle (QTimer-driven)::

        controller = TaskController(config, hardware)
        controller.setup()
        controller.start_first_trial()
        # call controller.tick() from a QTimer at poll_rate_hz
        controller.teardown()
    """

    def __init__(
        self,
        task: BaseTask,
        haptic: HapticInterface,
        display: DisplayInterface,
        sync: SyncInterface,
        audio: AudioInterface,
        event_publisher: EventPublisher,
        trial_manager: TrialManager,
        params: dict[str, Any] | None = None,
        poll_rate_hz: float = 100.0,
        *,
        param_rng: random.Random | None = None,
    ) -> None:
        if poll_rate_hz <= 0:
            raise ValueError(f"poll_rate_hz must be positive, got {poll_rate_hz}")
        self.task = task
        self.haptic = haptic
        self.display = display
        self.sync = sync
        self.audio = audio
        self.event_publisher = event_publisher
        self.trial_manager = trial_manager
        self._param_overrides = params or {}
        self._param_rng = param_rng if param_rng is not None else random.Random()
        # Configured value of every parameter: a validated scalar or a
        # validated distribution (ADR-018). Filled by setup().
        self._configured: dict[str, Any] = {}
        # Configured values as of setup(); the panel's restore target.
        self._setup_configured: dict[str, Any] = {}
        # Validated values requested mid-session, at most one per parameter.
        # Applied at the next trial start (ADR-021).
        self._pending: dict[str, Any] = {}
        self.timer = TimerManager()
        self.poll_rate_hz = poll_rate_hz
        self._running = False
        self._stop_requested = False
        self._trial_ended = False
        # Why the controller stopped trials itself (ADR-024); None otherwise.
        self.stop_reason: str | None = None
        self._field_error_streak = 0
        # True once the current trial has been counted as a field-error trial.
        self._trial_had_field_error = False
        self._machine: Machine | None = None
        # Test synchronization point: set after the SIGINT handler is
        # installed in run(), cleared when restored.  Allows tests to wait
        # until it's safe to send SIGINT without a race.
        self._sigint_handler_ready = threading.Event()

    def setup(self) -> None:
        """Wire the task into the runtime.

        1. Validate task params against ParamSpec definitions.
        2. Create a transitions.Machine with the task's STATES and TRANSITIONS.
        3. Call task.setup() with hardware references, timer, trial_manager.
        4. Generate the trial sequence (already done in TrialManager.__init__).
        """
        # Build validated params: merge defaults with any overrides
        validated_params = self._validate_params()
        self._validate_state_codes()

        # Create the transitions Machine on the task instance
        self._machine = Machine(
            model=self.task,
            states=self.task.STATES,
            transitions=self.task.TRANSITIONS,
            initial=self.task.INITIAL_STATE,
            after_state_change=self._on_state_change,
            send_event=True,
        )
        # Unconditional abort to the initial state, used by _abort_trial().
        self._machine.add_transition("_force_abort", "*", self.task.INITIAL_STATE)

        # Wire the task into the runtime
        hardware = {
            "haptic": self.haptic,
            "display": self.display,
            "sync": self.sync,
            "audio": self.audio,
        }
        self.task.setup(
            hardware=hardware,
            params=validated_params,
            event_bus=self.event_publisher,
            trial_manager=self.trial_manager,
            timer_manager=self.timer,
        )

        failure = self.task.pop_field_failure()
        if failure is not None:
            raise RuntimeError(
                f"Force field '{self.task.last_field_failure_type()}' was rejected "
                f"during task setup: {failure.error}"
            )

    def _validate_state_codes(self) -> None:
        """Check that ``STATE_CODES`` gives every state one unique code, 1 to 239."""
        codes = self.task.STATE_CODES
        states = set(self.task.STATES)
        missing = sorted(states - set(codes))
        if missing:
            raise ValueError(
                f"STATE_CODES is missing a code for state(s): {', '.join(missing)}"
            )
        unknown = sorted(set(codes) - states)
        if unknown:
            raise ValueError(
                f"STATE_CODES has a code for unknown state(s): {', '.join(unknown)}"
            )
        seen: dict[int, str] = {}
        for state in self.task.STATES:
            code = codes[state]
            if isinstance(code, bool) or not isinstance(code, int):
                raise ValueError(
                    f"STATE_CODES[{state!r}] must be an int, not "
                    f"{type(code).__name__}: {code!r}"
                )
            if not 1 <= code <= 239:
                raise ValueError(
                    f"STATE_CODES[{state!r}] = {code} is out of range; "
                    f"codes must be from 1 to 239"
                )
            if code in seen:
                raise ValueError(
                    f"STATE_CODES: states {seen[code]!r} and {state!r} "
                    f"share code {code}"
                )
            seen[code] = state

    def _validate_params(self) -> dict[str, Any]:
        """Validate and merge task parameters against ParamSpec definitions.

        Merges config overrides (from ``self._param_overrides``) with defaults
        from the task's ``PARAMS`` definitions. Config values take precedence
        over defaults.
        """
        # Check for unknown parameter names (catches config typos)
        unknown = set(self._param_overrides) - set(self.task.PARAMS)
        if unknown:
            raise ValueError(
                f"Unknown parameter(s): {', '.join(sorted(unknown))}. "
                f"Valid parameters: {', '.join(sorted(self.task.PARAMS))}"
            )
        result: dict[str, Any] = {}
        configured: dict[str, Any] = {}
        for name, spec in self.task.PARAMS.items():
            value = self._param_overrides.get(name, spec.default)
            try:
                configured[name] = self._validate_configured(name, value)
            except TypeError as exc:
                # _validate_single_param reports wrong types as TypeError; the
                # CLI only catches ValueError.
                raise ValueError(str(exc)) from exc
            # task.setup() sees scalars only: constants as configured,
            # distributional parameters at their validated default.
            if isinstance(configured[name], _DISTRIBUTION_TYPES):
                result[name] = self._validate_single_param(name, spec.default)
            else:
                result[name] = configured[name]
        self._configured = configured
        self._setup_configured = dict(configured)
        self._pending = {}
        return result

    def _validate_configured(self, name: str, value: Any) -> Any:
        """Validate a configured value: a scalar or a distribution mapping.

        Returns the validated scalar, or the validated distribution model
        (for ``choice``, with its values coerced to the parameter's type).
        Raises ``TypeError`` or ``ValueError`` if invalid.
        """
        if not isinstance(value, Mapping):
            return self._validate_single_param(name, value)
        spec = self.task.PARAMS[name]
        if not spec.randomizable:
            raise ValueError(
                f"Parameter '{name}' is not randomizable; "
                f"it cannot be set to a distribution"
            )
        try:
            dist = parse_distribution(value)
        except ValidationError as exc:
            raise ValueError(
                f"Parameter '{name}': invalid distribution: "
                f"{format_distribution_error(exc)}"
            ) from exc
        if isinstance(dist, Choice):
            values = [self._validate_single_param(name, v) for v in dist.values]
            dist = dist.model_copy(update={"values": values})
        elif spec.type is not float:
            raise ValueError(
                f"Parameter '{name}' is {spec.type.__name__}; "
                f"'{dist.type}' distributions need a float parameter "
                f"(use 'choice' for int parameters)"
            )
        low, high = dist.bounds()
        # randomizable guarantees min and max are set (ParamSpec.__post_init__)
        if spec.min is None or spec.max is None or low < spec.min or high > spec.max:
            raise ValueError(
                f"Parameter '{name}': distribution support [{low}, {high}] "
                f"is outside allowed range [{spec.min}, {spec.max}]"
            )
        return dist

    @staticmethod
    def _dump_configured(value: Any) -> Any:
        """JSON-native form of a configured value."""
        if isinstance(value, _DISTRIBUTION_TYPES):
            return value.model_dump(mode="json", exclude_none=True)
        return value

    @property
    def configured_params(self) -> dict[str, Any]:
        """Configured value of every parameter, as JSON-native data.

        Scalars for constants, spec dicts for distributions. Never a trial's
        draw; see ``task.params`` for those.
        """
        return {k: self._dump_configured(v) for k, v in self._configured.items()}

    @property
    def setup_params(self) -> dict[str, Any]:
        """Configured value of every parameter as of ``setup()``, JSON-native."""
        return {k: self._dump_configured(v) for k, v in self._setup_configured.items()}

    @property
    def pending_params(self) -> dict[str, Any]:
        """Requested values waiting for the next trial start, JSON-native."""
        return {k: self._dump_configured(v) for k, v in self._pending.items()}

    def request_param_updates(self, updates: Mapping[str, Any]) -> None:
        """Queue mid-session parameter changes for the next trial start (ADR-021).

        Every entry is validated first: the name is known, the parameter is
        editable, and the value passes the checks a configured value passes at
        setup. If any entry fails, raises ``ParamUpdateError`` and queues
        nothing. Otherwise a value replaces any pending value for its
        parameter, and a value equal to the current configured value withdraws
        the pending one.

        Call only from the thread that calls ``tick()``.
        """
        errors: dict[str, str] = {}
        validated: dict[str, Any] = {}
        for name, value in updates.items():
            if name not in self._configured:
                errors[name] = f"Unknown parameter '{name}'"
                continue
            if not self.task.PARAMS[name].editable:
                errors[name] = f"Parameter '{name}' is not editable"
                continue
            try:
                validated[name] = self._validate_configured(name, value)
            except (TypeError, ValueError) as exc:
                errors[name] = str(exc)
        if errors:
            raise ParamUpdateError(errors)
        for name, value in validated.items():
            if value == self._configured[name]:
                self._pending.pop(name, None)
            else:
                self._pending[name] = value

    def _draw_params(self) -> None:
        """Draw one value per distributional parameter into ``task.params``."""
        for name in self.task.PARAMS:
            configured = self._configured[name]
            if isinstance(configured, _DISTRIBUTION_TYPES):
                self.task.params[name] = configured.sample(self._param_rng)

    def _validate_single_param(self, name: str, value: Any) -> Any:
        """Validate a single parameter value against its ParamSpec.

        Returns the (possibly coerced) value, or raises ``TypeError`` /
        ``ValueError`` if the value is invalid.
        """
        spec = self.task.PARAMS[name]
        expected_type = spec.type
        if expected_type is float:
            # Accept ints and floats, but not bools (bool is a subclass of int)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(
                    f"Parameter '{name}' must be {expected_type.__name__}, "
                    f"got {type(value).__name__}"
                )
            value = float(value)
            # NaN fails every ``<``/``>`` bounds comparison below and would
            # pass them silently; infinity is never a valid parameter either.
            if not math.isfinite(value):
                raise ValueError(
                    f"Parameter '{name}' must be finite, got {value}"
                )
        elif expected_type is int:
            # Require real ints, excluding bool
            if not isinstance(value, int) or isinstance(value, bool):
                raise TypeError(
                    f"Parameter '{name}' must be {expected_type.__name__}, "
                    f"got {type(value).__name__}"
                )
        else:
            if not isinstance(value, expected_type):
                raise TypeError(
                    f"Parameter '{name}' must be {expected_type.__name__}, "
                    f"got {type(value).__name__}"
                )
        # Bounds check for numeric types (exclude bool, which is a subclass of int)
        is_numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        if spec.min is not None and is_numeric and value < spec.min:
            raise ValueError(
                f"Parameter '{name}' = {value} is below minimum {spec.min}"
            )
        if spec.max is not None and is_numeric and value > spec.max:
            raise ValueError(
                f"Parameter '{name}' = {value} is above maximum {spec.max}"
            )
        return value

    def run(self) -> None:
        """Main loop. Blocks until the session is complete or stop() is called.

        Each iteration:
        1. Handle any pending SIGINT escalation (Ctrl+C).
        2. Delegate to tick() for haptic polling, timers, and trial logic.
        3. Sleep to maintain poll_rate_hz.

        For GUI usage, call start_first_trial() then tick() from a QTimer
        instead of calling run().

        Ctrl+C escalation:

        * 1st Ctrl+C — finish current block (calls ``request_stop(after="block")``).
        * 2nd Ctrl+C — finish current trial (calls ``request_stop(after="trial")``).
        * 3rd Ctrl+C — hard kill (re-raises ``KeyboardInterrupt``).
        """
        if self._stop_requested:
            return
        tick_duration = 1.0 / self.poll_rate_hz

        # --- SIGINT handler --------------------------------------------------
        _sigint_count = 0
        _in_main_thread = threading.current_thread() is threading.main_thread()

        def _handle_sigint(signum: int, frame: Any) -> None:
            nonlocal _sigint_count
            _sigint_count += 1

        if _in_main_thread:
            _prev_sigint_handler = signal.signal(signal.SIGINT, _handle_sigint)
            self._sigint_handler_ready.set()
        else:
            _prev_sigint_handler = None
            logger.warning(
                "TaskController.run() called from a non-main thread; "
                "Ctrl+C handling is disabled (signal handlers can only "
                "be installed from the main thread)"
            )
        _last_handled_sigint = 0
        # ---------------------------------------------------------------------

        try:
            if not self.start_first_trial():
                return

            while self._running:
                next_tick = time.monotonic() + tick_duration

                # Handle pending Ctrl+C signals (escalating)
                if _sigint_count > _last_handled_sigint:
                    _last_handled_sigint = _sigint_count
                    if _sigint_count == 1:
                        logger.info(
                            "Ctrl+C received: finishing current block "
                            "(press again to finish trial, 3rd time to force quit)"
                        )
                        self.trial_manager.request_stop(after="block")
                    elif _sigint_count == 2:
                        logger.info(
                            "Ctrl+C received again: finishing current trial "
                            "(press again to force quit)"
                        )
                        self.trial_manager.request_stop(after="trial")
                    else:
                        raise KeyboardInterrupt

                # Delegate to tick()
                if not self.tick():
                    break

                # Sleep to maintain poll rate
                remaining = next_tick - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)

            if not self.trial_manager.is_complete:
                logger.warning(
                    "Session ended without completing — %d trial(s) logged",
                    len(self.trial_manager.get_trial_log()),
                )

        finally:
            if _in_main_thread:
                signal.signal(signal.SIGINT, _prev_sigint_handler)
                self._sigint_handler_ready.clear()

    def start_first_trial(self) -> bool:
        """Start the first trial of the session.

        Call once after ``setup()``, before the first ``tick()``.
        Returns True if a trial was started, False if there are no trials.

        For CLI usage, ``run()`` calls this internally. For GUI usage,
        call this explicitly before starting the QTimer that drives
        ``tick()``.
        """
        if self._running:
            raise RuntimeError(
                "start_first_trial() called while controller already running"
            )
        self.stop_reason = None
        self._field_error_streak = 0
        self._trial_had_field_error = False
        if not self._start_next_trial():
            logger.warning("No trials to run")
            return False
        self._running = True
        return True

    def tick(self) -> bool:
        """Execute one iteration of the main loop.

        Returns True if the session is still running, False if complete
        or stopped. Intended for GUI mode where a QTimer calls this at
        poll_rate_hz.

        Does not handle SIGINT (the caller handles stop requests via
        buttons or other UI). Does not sleep (the caller controls pacing).

        Call ``start_first_trial()`` once before the first ``tick()``.
        """
        if not self._running:
            return False

        # A failure from start_first_trial() (or a previous tick) surfaces here.
        self._handle_field_failure()

        # 1. Read haptic state
        haptic_state = self.haptic.get_latest_state()

        # 2. Check timers — fire expired triggers
        expired = self.timer.check()
        for trigger_name in expired:
            self.task.trigger(trigger_name)
        self._handle_field_failure()

        # 3. Let the task check triggers based on haptic state
        if haptic_state is not None:
            self.task.check_triggers(haptic_state)
        self._handle_field_failure()

        # 4. Handle deferred trial advancement
        if self._trial_ended:
            self._trial_ended = False
            trial_log = self.trial_manager.get_trial_log()
            outcome = trial_log[-1]["outcome"] if trial_log else ""
            self.task.on_trial_end(outcome)
            self._end_trial_bookkeeping()
            if not self.trial_manager.is_complete:
                self._start_next_trial()
        self._handle_field_failure()

        # 5. Check if session is complete
        if self.trial_manager.is_complete and self.task.state == self.task.INITIAL_STATE:
            self._running = False

        return self._running

    def _end_trial_bookkeeping(self) -> None:
        """Reset the consecutive-rejection count after a trial with no rejection."""
        if not self._trial_had_field_error:
            self._field_error_streak = 0

    def _abort_trial(self, outcome: str, **extra: Any) -> None:
        """End the current trial from outside a transition callback (ADR-019)."""
        self.timer.cancel_all()
        if not self.trial_manager.current_trial_logged:
            self.task.log_trial(outcome, **extra)
        trial_log = self.trial_manager.get_trial_log()
        logged_outcome = trial_log[-1]["outcome"] if trial_log else outcome
        self.task.on_trial_end(logged_outcome)
        if self.task.state != self.task.INITIAL_STATE:
            self.task.trigger("_force_abort")

    def _request_field_stop(self, reason: str) -> None:
        self.stop_reason = reason
        logger.error(reason)
        self.trial_manager.request_stop(after="trial")

    def _handle_field_failure(self) -> None:
        """Act on a pending ``set_field()`` failure (ADR-024).

        Runs between steps of ``tick()``, never inside a transition callback.
        """
        failure = self.task.pop_field_failure()
        if failure is None:
            return
        field_type = self.task.last_field_failure_type()
        error = failure.error or ""

        # Count once per trial, whatever the number of rejections in it.
        if not self._trial_had_field_error:
            self._trial_had_field_error = True
            self._field_error_streak += 1

        if self.task.state == self.task.INITIAL_STATE:
            # Between trials: nothing to abort, only count.
            self._check_field_escalation(failure.no_reply, field_type, error)
            return

        self._abort_trial("field_error", field=field_type, error=error)
        self._check_field_escalation(failure.no_reply, field_type, error)
        if not self.trial_manager.is_complete:
            self._start_next_trial()

    def _check_field_escalation(
        self, no_reply: bool, field_type: str, error: str
    ) -> None:
        if no_reply:
            self._request_field_stop(
                f"Stopped trials: the haptic server didn't reply to "
                f"set_force_field ({error})"
            )
        elif self._field_error_streak >= _MAX_CONSECUTIVE_FIELD_ERRORS:
            self._request_field_stop(
                f"Stopped trials: force fields were rejected in "
                f"{self._field_error_streak} trials in a row "
                f"(last: {field_type}: {error})"
            )

    def stop(self) -> None:
        """Signal the main loop to stop after the current iteration."""
        self._running = False
        self._stop_requested = True

    def teardown(self) -> None:
        """Clean up resources."""
        self.task.cleanup()
        self.timer.cancel_all()

    def _on_state_change(self, event: Any) -> None:
        """Callback invoked by the transitions library after every state change.

        Sends the destination state's code through ``sync`` on every entry
        (ADR-022), then publishes a StateTransition carrying the same code. Trial advancement is
        deferred to the main loop via the ``_trial_ended`` flag to avoid
        reentrant callbacks.
        """
        code = self.task.STATE_CODES[event.transition.dest]
        self.sync.send_event_code(code)
        transition = StateTransition(
            timestamp=time.monotonic(),
            previous_state=event.transition.source,
            new_state=event.transition.dest,
            trigger=event.event.name,
            trial_number=self.task.trial_number,
            event_code=code,
        )
        self.event_publisher.publish(TOPIC_EVENT, serialize(transition))
        logger.debug(
            "State: %s -> %s (trigger=%s, trial=%d)",
            transition.previous_state,
            transition.new_state,
            transition.trigger,
            transition.trial_number,
        )

        # Defer trial advancement to the main loop to avoid reentrant callbacks.
        if (
            event.transition.dest == self.task.INITIAL_STATE
            and event.event.name == "trial_end"
        ):
            self._trial_ended = True

    def _start_next_trial(self) -> bool:
        """Advance the trial manager and start the next trial.

        Returns True if a new trial was started, False if the session is complete.
        """
        condition = self.trial_manager.advance()
        if condition is None:
            return False
        self.task.trial_number = self.trial_manager.current_trial
        self._trial_had_field_error = False

        # Apply pending param updates before the trial begins
        self._apply_pending_params()
        self._draw_params()

        self.task.on_trial_start(condition)
        self.task.trigger("trial_begin")
        return True

    def _apply_pending_params(self) -> None:
        """Apply the pending values, validated when requested, at a trial start.

        Publishes one applied ParamUpdate per changed parameter on TOPIC_EVENT
        so the event stream records when the change actually took effect.
        """
        if not self._pending:
            return

        for name, validated in self._pending.items():
            actual_old = self._dump_configured(self._configured[name])
            actual_new = self._dump_configured(validated)
            self._configured[name] = validated
            if not isinstance(validated, _DISTRIBUTION_TYPES):
                # A constant takes effect now; distributions are drawn next.
                self.task.params[name] = validated
            logger.info(
                "Param '%s' changed: %s -> %s (applied at trial %d)",
                name,
                actual_old,
                actual_new,
                self.trial_manager.current_trial,
            )
            applied = ParamUpdate(
                timestamp=time.monotonic(),
                trial_number=self.trial_manager.current_trial,
                param=name,
                old_value=actual_old,
                new_value=actual_new,
            )
            self.event_publisher.publish(TOPIC_EVENT, serialize(applied))

        self._pending.clear()
