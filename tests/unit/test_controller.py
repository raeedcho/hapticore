"""Tests for TaskController."""

from __future__ import annotations

import random
import time
from typing import Any

import msgpack
import pytest
import zmq

from hapticore.core.messages import (
    TOPIC_EVENT,
    Command,
    CommandResponse,
    ParamUpdate,
    StateTransition,
    serialize,
)
from hapticore.core.messaging import EventPublisher, EventSubscriber, make_ipc_address
from hapticore.display.mock import MockDisplay
from hapticore.audio.mock import MockAudio
from hapticore.haptic.mock import MockHapticInterface
from hapticore.sync.mock import MockSync
from hapticore.tasks.base import BaseTask, ParamSpec
from hapticore.tasks.controller import ParamUpdateError, TaskController
from hapticore.tasks.trial_manager import TrialManager
from tests.typed_messages import deserialize


class SimpleTestTask(BaseTask):
    """Three-state task for testing: iti → active → done."""

    PARAMS = {
        "hold_time": ParamSpec(type=float, default=0.5, unit="s"),
        "timeout": ParamSpec(type=float, default=2.0, unit="s"),
    }
    STATES = ["iti", "active", "success", "timeout"]
    STATE_CODES = {"iti": 1, "active": 2, "success": 3, "timeout": 4}
    TRANSITIONS = [
        {"trigger": "trial_begin", "source": "iti", "dest": "active"},
        {"trigger": "completed", "source": "active", "dest": "success"},
        {"trigger": "time_expired", "source": "active", "dest": "timeout"},
        {"trigger": "trial_end", "source": ["success", "timeout"], "dest": "iti"},
    ]
    INITIAL_STATE = "iti"


class TimerTestTask(SimpleTestTask):
    """Task that auto-completes via a short timer."""

    def on_enter_active(self, event: Any = None) -> None:
        self.timer.set("completed", 0.001)

    def on_enter_success(self, event: Any = None) -> None:
        self.log_trial(outcome="success")
        self.timer.set("trial_end", 0.001)

    def on_enter_timeout(self, event: Any = None) -> None:
        self.log_trial(outcome="timeout")
        self.timer.set("trial_end", 0.001)


class PositionTestTask(SimpleTestTask):
    """Task that completes when position is at origin."""

    def check_triggers(self, haptic_state: Any) -> None:
        if (
            self.state == "active"
            and self.distance(haptic_state.position, [0.0, 0.0, 0.0]) < 0.01
        ):
            self.trigger("completed")

    def on_enter_success(self, event: Any = None) -> None:
        self.log_trial(outcome="success")
        self.timer.set("trial_end", 0.001)

    def on_enter_timeout(self, event: Any = None) -> None:
        self.log_trial(outcome="timeout")
        self.timer.set("trial_end", 0.001)


def _make_controller(
    task: BaseTask,
    num_trials: int = 3,
    poll_rate_hz: float = 1000.0,
    params: dict[str, Any] | None = None,
) -> tuple[
    TaskController, MockHapticInterface, MockSync,
    EventPublisher, TrialManager, zmq.Context[Any],
]:
    """Helper to create a TaskController with mock hardware."""
    haptic = MockHapticInterface()
    display = MockDisplay()
    sync = MockSync()
    audio = MockAudio()

    ctx = zmq.Context()
    address = make_ipc_address("test")
    publisher = EventPublisher(ctx, address)

    conditions = [{"target_id": i} for i in range(num_trials)]
    trial_manager = TrialManager(
        conditions=conditions,
        block_size=num_trials,
        num_blocks=1,
        randomization="sequential",
    )

    controller = TaskController(
        task=task,
        haptic=haptic,
        display=display,
        sync=sync,
        audio=audio,
        event_publisher=publisher,
        trial_manager=trial_manager,
        params=params,
        poll_rate_hz=poll_rate_hz,
    )
    return controller, haptic, sync, publisher, trial_manager, ctx


class TestControllerSetup:
    def test_setup_creates_machine(self) -> None:
        task = SimpleTestTask()
        controller, _, _, pub, _, ctx = _make_controller(task)
        try:
            controller.setup()
            assert task.state == "iti"
            assert controller._machine is not None
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_state_transition_event(self) -> None:
        task = SimpleTestTask()
        controller, _, _, pub, _, ctx = _make_controller(task)
        address = make_ipc_address("sub")
        # Re-create publisher on known address for subscriber
        pub.close()
        pub2 = EventPublisher(ctx, address)
        controller.event_publisher = pub2
        sub = EventSubscriber(ctx, address, topics=[TOPIC_EVENT])

        try:
            controller.setup()
            time.sleep(0.05)  # slow-joiner

            # Manually trigger a transition
            task.trigger("trial_begin")
            time.sleep(0.05)

            msg = sub.recv(timeout_ms=200)
            assert msg is not None
            topic, payload = msg
            assert topic == TOPIC_EVENT
            st = deserialize(payload, StateTransition)
            assert isinstance(st, StateTransition)
            assert st.previous_state == "iti"
            assert st.new_state == "active"
            assert st.trigger == "trial_begin"
        finally:
            controller.teardown()
            sub.close()
            pub2.close()
            ctx.term()


class _ReenteringTask(SimpleTestTask):
    """Adds a transition that re-enters ``active`` from itself."""

    TRANSITIONS = [
        *SimpleTestTask.TRANSITIONS,
        {"trigger": "retry", "source": "active", "dest": "active"},
    ]


class TestControllerStateCodes:
    @pytest.mark.parametrize(
        ("codes", "message"),
        [
            ({"iti": 1, "active": 2, "success": 3}, "missing a code.*timeout"),
            (
                {"iti": 1, "active": 2, "success": 3, "timeout": 4, "ghost": 5},
                "unknown state.*ghost",
            ),
            ({"iti": 1, "active": True, "success": 3, "timeout": 4}, "must be an int"),
            ({"iti": 0, "active": 2, "success": 3, "timeout": 4}, "out of range"),
            ({"iti": 1, "active": 2, "success": 240, "timeout": 4}, "out of range"),
            (
                {"iti": 1, "active": 2, "success": 2, "timeout": 4},
                "share code 2",
            ),
        ],
    )
    def test_setup_rejects_invalid_codes(
        self, codes: dict[str, int], message: str,
    ) -> None:
        class BadTask(SimpleTestTask):
            STATE_CODES = codes

        controller, _, _, pub, _, ctx = _make_controller(BadTask())
        try:
            with pytest.raises(ValueError, match=message):
                controller.setup()
            assert controller._machine is None
        finally:
            pub.close()
            ctx.term()

    def test_task_without_codes_fails_setup(self) -> None:
        class NoCodes(SimpleTestTask):
            STATE_CODES = BaseTask.STATE_CODES

        controller, _, _, pub, _, ctx = _make_controller(NoCodes())
        try:
            with pytest.raises(ValueError, match="missing a code"):
                controller.setup()
        finally:
            pub.close()
            ctx.term()

    def test_every_entry_sends_one_code_and_publishes_it(self) -> None:
        class _CapturePublisher:
            def __init__(self) -> None:
                self.transitions: list[StateTransition] = []

            def publish(self, topic: bytes, payload: bytes) -> None:
                if topic == TOPIC_EVENT:
                    self.transitions.append(deserialize(payload, StateTransition))

        task = _ReenteringTask()
        controller, _, sync, pub, _, ctx = _make_controller(task)
        capture = _CapturePublisher()
        controller.event_publisher = capture  # type: ignore[assignment]
        try:
            controller.setup()
            assert sync._event_codes == []  # nothing is sent at setup
            assert capture.transitions == []

            for trig in ("trial_begin", "retry", "completed", "trial_end"):
                task.trigger(trig)

            codes = SimpleTestTask.STATE_CODES
            expected = [codes["active"], codes["active"], codes["success"], codes["iti"]]
            assert sync._event_codes == expected
            assert [t.event_code for t in capture.transitions] == expected
            assert [t.new_state for t in capture.transitions] == [
                "active", "active", "success", "iti",
            ]
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerTimer:
    def test_timer_fires_transition(self) -> None:
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=1)
        try:
            controller.setup()
            controller.run()
            assert tm.is_complete
            log = tm.get_trial_log()
            assert len(log) == 1
            assert log[0]["outcome"] == "success"
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerTrials:
    def test_trial_advancement(self) -> None:
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=3)
        try:
            controller.setup()
            controller.run()
            assert tm.is_complete
            log = tm.get_trial_log()
            assert len(log) == 3
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerStop:
    def test_stop_exits_loop(self) -> None:
        task = SimpleTestTask()
        controller, _, _, pub, _, ctx = _make_controller(task, num_trials=100)
        try:
            controller.setup()
            # Stop immediately
            controller.stop()
            controller.run()
            # Should exit without completing all trials
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerHaptic:
    def test_haptic_position_trigger(self) -> None:
        task = PositionTestTask()
        controller, haptic, _, pub, tm, ctx = _make_controller(task, num_trials=1)
        try:
            controller.setup()
            # Set position to origin — should trigger "completed"
            haptic.set_position([0.0, 0.0, 0.0])
            controller.run()
            assert tm.is_complete
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerFullSession:
    def test_full_session_5_trials(self) -> None:
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=5)
        try:
            controller.setup()
            controller.run()
            assert tm.is_complete
            log = tm.get_trial_log()
            assert len(log) == 5
            for entry in log:
                assert entry["outcome"] == "success"
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerParamOverrides:
    def test_config_params_override_defaults(self) -> None:
        """Verify config param overrides take effect instead of ParamSpec defaults."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(
            task, num_trials=1, params={"hold_time": 0.1, "timeout": 3.0},
        )
        try:
            controller.setup()
            # Verify the overridden values are used, not the defaults
            assert task.params["hold_time"] == 0.1
            assert task.params["timeout"] == 3.0
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_defaults_used_when_no_overrides(self) -> None:
        """Verify ParamSpec defaults are used when no overrides are provided."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=1)
        try:
            controller.setup()
            assert task.params["hold_time"] == 0.5  # ParamSpec default
            assert task.params["timeout"] == 2.0    # ParamSpec default
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_partial_overrides(self) -> None:
        """Verify partial overrides merge with remaining defaults."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(
            task, num_trials=1, params={"hold_time": 0.2},
        )
        try:
            controller.setup()
            assert task.params["hold_time"] == 0.2  # overridden
            assert task.params["timeout"] == 2.0    # default
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_unknown_param_raises(self) -> None:
        """Verify unknown parameter names in overrides raise ValueError."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(
            task, num_trials=1, params={"holdtime": 0.2},  # typo
        )
        try:
            with pytest.raises(ValueError, match="Unknown parameter"):
                controller.setup()
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerValidation:
    def test_zero_poll_rate_raises(self) -> None:
        """Verify poll_rate_hz=0 raises ValueError."""
        task = SimpleTestTask()
        with pytest.raises(ValueError, match="poll_rate_hz must be positive"):
            _make_controller(task, poll_rate_hz=0.0)

    def test_negative_poll_rate_raises(self) -> None:
        """Verify negative poll_rate_hz raises ValueError."""
        task = SimpleTestTask()
        with pytest.raises(ValueError, match="poll_rate_hz must be positive"):
            _make_controller(task, poll_rate_hz=-10.0)


# ---------------------------------------------------------------------------
# Helper: controller with an infinite TrialManager
# ---------------------------------------------------------------------------

def _make_infinite_controller(
    task: BaseTask,
    poll_rate_hz: float = 1000.0,
) -> tuple[TaskController, MockHapticInterface, EventPublisher, TrialManager, zmq.Context[Any]]:
    """Helper to create a TaskController backed by an open-ended TrialManager."""
    haptic = MockHapticInterface()
    display = MockDisplay()
    sync = MockSync()
    audio = MockAudio()

    ctx = zmq.Context()
    address = make_ipc_address("test-inf")
    publisher = EventPublisher(ctx, address)

    conditions = [{"target_id": i} for i in range(4)]
    trial_manager = TrialManager(
        conditions=conditions,
        block_size=4,
        num_blocks=None,          # open-ended
        randomization="sequential",
    )

    controller = TaskController(
        task=task,
        haptic=haptic,
        display=display,
        sync=sync,
        audio=audio,
        event_publisher=publisher,
        trial_manager=trial_manager,
        poll_rate_hz=poll_rate_hz,
    )
    return controller, haptic, publisher, trial_manager, ctx


class TestControllerInfiniteSession:
    """Tests for open-ended sessions (num_blocks=None)."""

    def test_infinite_session_stops_via_request_stop_block(self) -> None:
        """After request_stop(after='block') the controller exits at block boundary."""
        task = TimerTestTask()
        controller, _, pub, tm, ctx = _make_infinite_controller(task)
        try:
            controller.setup()

            # Schedule stop after a brief delay (one block worth of time)
            import threading

            def _stop_after_delay() -> None:
                time.sleep(0.05)
                tm.request_stop(after="block")

            t = threading.Thread(target=_stop_after_delay, daemon=True)
            t.start()
            controller.run()
            t.join(timeout=2.0)

            # Session should have stopped at a block boundary
            log = tm.get_trial_log()
            assert len(log) > 0
            assert len(log) % tm.block_size == 0, (
                f"Expected whole blocks logged, got {len(log)}"
            )
            summary = tm.get_summary()
            assert summary["stop_type"] == "stopped_at_block"
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_infinite_session_stops_via_request_stop_trial(self) -> None:
        """After request_stop(after='trial') the controller exits after current trial."""
        task = TimerTestTask()
        controller, _, pub, tm, ctx = _make_infinite_controller(task)
        try:
            controller.setup()

            import threading

            def _stop_after_delay() -> None:
                time.sleep(0.02)
                tm.request_stop(after="trial")

            t = threading.Thread(target=_stop_after_delay, daemon=True)
            t.start()
            controller.run()
            t.join(timeout=2.0)

            log = tm.get_trial_log()
            assert len(log) > 0
            summary = tm.get_summary()
            # stop_type depends on whether the stop happened to land on a
            # block boundary; either is valid for after="trial"
            assert summary["stop_type"] in ("stopped_mid_block", "stopped_at_block")
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerSigint:
    """Tests for escalating Ctrl+C (SIGINT) handling in run().

    .. note:: Inter-signal sleeps (``time.sleep(0.005)``) are vulnerable to
       macOS CI timer coalescing — if two signals arrive in the same poll tick,
       ``_sigint_count`` jumps by 2 and the "block stop" escalation level is
       skipped. This doesn't affect correctness (the result is a more urgent
       stop), but could cause ``test_first_sigint_requests_block_stop`` to
       fail in a future variant with tighter timing.  See also the macOS CI
       timing notes in ``docs/adr/001-zeromq-over-rpclib.md``.
    """

    def _make_sigint_controller(
        self,
        block_size: int = 20,
        timer_delay: float = 0.001,
    ) -> tuple[TaskController, EventPublisher, TrialManager, zmq.Context[Any]]:
        """Infinite controller with configurable block size and trial timer."""

        class ConfigurableTimerTask(SimpleTestTask):
            _delay = timer_delay

            def on_enter_active(self, event: Any = None) -> None:
                self.timer.set("completed", self._delay)

            def on_enter_success(self, event: Any = None) -> None:
                self.log_trial(outcome="success")
                self.timer.set("trial_end", self._delay)

            def on_enter_timeout(self, event: Any = None) -> None:
                self.log_trial(outcome="timeout")
                self.timer.set("trial_end", self._delay)

        task = ConfigurableTimerTask()
        haptic = MockHapticInterface()
        display = MockDisplay()
        sync = MockSync()
        audio = MockAudio()

        ctx = zmq.Context()
        address = make_ipc_address("test-sigint")
        publisher = EventPublisher(ctx, address)

        conditions = [{"target_id": i} for i in range(block_size)]
        trial_manager = TrialManager(
            conditions=conditions,
            block_size=block_size,
            num_blocks=None,
            randomization="sequential",
        )
        controller = TaskController(
            task=task,
            haptic=haptic,
            display=display,
            sync=sync,
            audio=audio,
            event_publisher=publisher,
            trial_manager=trial_manager,
            poll_rate_hz=1000.0,
        )
        return controller, publisher, trial_manager, ctx

    def test_first_sigint_requests_block_stop(self) -> None:
        """First SIGINT triggers request_stop(after='block')."""
        import os
        import signal
        import threading

        # Large block (50 trials × 2ms ≈ 100 ms) so signal arrives mid-block
        controller, pub, tm, ctx = self._make_sigint_controller(block_size=50)
        try:
            controller.setup()

            def _send_sigint() -> None:
                controller._sigint_handler_ready.wait(timeout=2.0)
                time.sleep(0.01)  # let a few trials run
                os.kill(os.getpid(), signal.SIGINT)

            t = threading.Thread(target=_send_sigint, daemon=True)
            t.start()
            controller.run()
            t.join(timeout=2.0)

            summary = tm.get_summary()
            assert summary["stop_type"] == "stopped_at_block"
            log = tm.get_trial_log()
            assert len(log) % tm.block_size == 0
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_second_sigint_requests_trial_stop(self) -> None:
        """Two SIGINTs (5 ms apart) escalate to request_stop(after='trial')."""
        import os
        import signal
        import threading

        # Large block (50 trials × 2ms ≈ 100 ms) so both signals arrive mid-block
        controller, pub, tm, ctx = self._make_sigint_controller(block_size=50)
        try:
            controller.setup()

            def _send_two_sigints() -> None:
                controller._sigint_handler_ready.wait(timeout=2.0)
                time.sleep(0.01)   # let a few trials run
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.005)  # pause so the first is processed (> 1 loop tick)
                os.kill(os.getpid(), signal.SIGINT)

            t = threading.Thread(target=_send_two_sigints, daemon=True)
            t.start()
            controller.run()
            t.join(timeout=2.0)

            summary = tm.get_summary()
            assert summary["stop_type"] in ("stopped_mid_block", "stopped_at_block")
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_third_sigint_raises_keyboard_interrupt(self) -> None:
        """Third SIGINT causes run() to raise KeyboardInterrupt.

        Uses a slow trial (2 s timer) so the session is still running when the
        3rd SIGINT arrives, regardless of the stop flags set by SIGINT 1 & 2.
        """
        import os
        import signal
        import threading

        # Slow trials: 2 s per phase — far longer than the test duration.
        # This guarantees the session is still inside the active state when
        # the 3rd SIGINT is processed, so is_complete is False and the loop
        # doesn't exit normally before the KeyboardInterrupt is raised.
        controller, pub, tm, ctx = self._make_sigint_controller(
            block_size=2, timer_delay=2.0
        )
        try:
            controller.setup()

            def _send_three_sigints() -> None:
                controller._sigint_handler_ready.wait(timeout=2.0)
                time.sleep(0.01)   # let trial start
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.005)
                os.kill(os.getpid(), signal.SIGINT)
                time.sleep(0.005)
                os.kill(os.getpid(), signal.SIGINT)

            t = threading.Thread(target=_send_three_sigints, daemon=True)
            t.start()
            with pytest.raises(KeyboardInterrupt):
                controller.run()
            t.join(timeout=2.0)
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_sigint_handler_restored_after_run(self) -> None:
        """Original SIGINT handler is restored after run() exits."""
        import signal

        original = signal.getsignal(signal.SIGINT)
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=1)
        try:
            controller.setup()
            controller.run()
            assert signal.getsignal(signal.SIGINT) is original
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class TestControllerTick:
    def test_tick_returns_true_while_running(self) -> None:
        """tick() returns True when the session is still active."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=3)
        try:
            controller.setup()
            assert controller.start_first_trial()
            # First tick — trial 0 just started, session not complete
            assert controller.tick() is True
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_tick_returns_false_when_complete(self) -> None:
        """tick() returns False after all trials complete."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=1)
        try:
            controller.setup()
            assert controller.start_first_trial()
            # Tick until the session finishes (TimerTestTask uses 1ms timers)
            for _ in range(500):
                if not controller.tick():
                    break
                time.sleep(0.001)
            assert tm.is_complete
            assert controller.tick() is False
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_start_first_trial_returns_false_for_empty_session(self) -> None:
        """start_first_trial() returns False when TrialManager has no more trials."""
        task = SimpleTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=1)
        try:
            controller.setup()
            # Exhaust the trial manager by requesting an immediate stop.
            # After request_stop(after="trial"), advance() returns None.
            tm.request_stop(after="trial")
            assert controller.start_first_trial() is False
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_tick_driven_full_session(self) -> None:
        """A full session can be driven entirely by tick() calls."""
        task = TimerTestTask()
        controller, _, _, pub, tm, ctx = _make_controller(task, num_trials=3)
        try:
            controller.setup()
            assert controller.start_first_trial()
            for _ in range(2000):
                if not controller.tick():
                    break
                time.sleep(0.001)
            assert tm.is_complete
            log = tm.get_trial_log()
            assert len(log) == 3
            for entry in log:
                assert entry["outcome"] == "success"
        finally:
            controller.teardown()
            pub.close()
            ctx.term()


class _NonFiniteTask(TimerTestTask):
    PARAMS = {
        "bounded": ParamSpec(
            type=float, default=0.5, unit="s", min=0.0, max=1.0, editable=True,
        ),
        "free": ParamSpec(type=float, default=2.0, unit="s"),
    }


class TestControllerNonFiniteParams:
    """NaN/inf fail every < / > comparison, so they must be rejected explicitly."""

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    @pytest.mark.parametrize("name", ["bounded", "free"])
    def test_setup_rejects_non_finite_config_value(self, name: str, bad: float) -> None:
        controller, _, _, pub, _, ctx = _make_controller(
            _NonFiniteTask(), num_trials=1, params={name: bad},
        )
        try:
            with pytest.raises(ValueError, match=name):
                controller.setup()
        finally:
            pub.close()
            ctx.term()

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
    def test_request_rejects_non_finite(self, bad: float) -> None:
        task = _NonFiniteTask()
        controller, _ = _make_dist_controller(task, num_trials=2)
        controller.setup()
        try:
            with pytest.raises(ParamUpdateError) as exc_info:
                controller.request_param_updates({"bounded": bad})
            assert set(exc_info.value.errors) == {"bounded"}
            assert controller.pending_params == {}
        finally:
            controller.teardown()


# ---------------------------------------------------------------------------
# Per-trial parameter distributions (ADR-018)
# ---------------------------------------------------------------------------


class DistTestTask(TimerTestTask):
    """Task with randomizable float/int parameters; records every read."""

    PARAMS = {
        "hold_time": ParamSpec(
            type=float, default=0.5, unit="s", min=0.0, max=10.0, randomizable=True,
        ),
        "count": ParamSpec(
            type=int, default=2, min=1, max=10, randomizable=True,
        ),
        "timeout": ParamSpec(type=float, default=2.0, unit="s", min=0.0, max=5.0),
    }
    TRANSITIONS = [
        *SimpleTestTask.TRANSITIONS,
        {"trigger": "retry", "source": "active", "dest": "active"},
    ]

    def __init__(self) -> None:
        super().__init__()
        self.trial_start_reads: list[dict[str, Any]] = []
        self.active_reads: list[float] = []

    def on_trial_start(self, condition: dict[str, Any]) -> None:
        super().on_trial_start(condition)
        self.trial_start_reads.append(dict(self.params))

    def on_enter_active(self, event: Any = None) -> None:
        self.active_reads.append(self.params["hold_time"])
        super().on_enter_active(event)


class _StubPublisher:
    """Captures published messages without any sockets."""

    def __init__(self) -> None:
        self.messages: list[tuple[bytes, Any]] = []

    def publish(self, topic: bytes, payload: bytes) -> None:
        self.messages.append((topic, msgpack.unpackb(payload, raw=False)))

    def param_updates(self) -> list[Any]:
        return [
            m for t, m in self.messages
            if t == TOPIC_EVENT and m.get("__msg_type__") == "ParamUpdate"
        ]


def _make_dist_controller(
    task: BaseTask,
    params: dict[str, Any] | None = None,
    seed: int | None = None,
    num_trials: int = 8,
) -> tuple[TaskController, _StubPublisher]:
    publisher = _StubPublisher()
    controller = TaskController(
        task=task,
        haptic=MockHapticInterface(),
        display=MockDisplay(),
        sync=MockSync(),
        audio=MockAudio(),
        event_publisher=publisher,  # type: ignore[arg-type]
        trial_manager=TrialManager(
            conditions=[{"target_id": i} for i in range(num_trials)],
            block_size=num_trials,
            num_blocks=1,
            randomization="sequential",
        ),
        params=params,
        poll_rate_hz=1000.0,
        param_rng=random.Random(seed) if seed is not None else None,
    )
    return controller, publisher


def _run_to_end(controller: TaskController) -> None:
    assert controller.start_first_trial()
    deadline = time.monotonic() + 30.0
    while controller.tick():
        assert time.monotonic() < deadline, "session did not finish"
        time.sleep(0.0005)


_UNIFORM = {"type": "uniform", "low": 0.2, "high": 0.8}


class TestControllerDistributions:
    def test_per_trial_draws_within_bounds_and_vary(self) -> None:
        task = DistTestTask()
        controller, _ = _make_dist_controller(task, {"hold_time": _UNIFORM}, seed=1)
        controller.setup()
        try:
            _run_to_end(controller)
        finally:
            controller.teardown()
        values = [r["hold_time"] for r in task.trial_start_reads]
        assert len(values) == 8
        assert all(0.2 <= v <= 0.8 for v in values)
        assert len(set(values)) > 1

    def test_value_frozen_within_trial_and_across_state_reentry(self) -> None:
        task = DistTestTask()
        controller, _ = _make_dist_controller(task, {"hold_time": _UNIFORM}, seed=2)
        controller.setup()
        try:
            assert controller.start_first_trial()
            first = task.params["hold_time"]
            assert task.active_reads == [first]
            task.trigger("retry")  # re-enter 'active'
            assert task.active_reads == [first, first]
            assert task.params["hold_time"] == first
        finally:
            controller.teardown()

    def test_same_seed_same_draws(self) -> None:
        runs = []
        for _ in range(2):
            task = DistTestTask()
            controller, _ = _make_dist_controller(
                task, {"hold_time": _UNIFORM}, seed=99, num_trials=4,
            )
            controller.setup()
            try:
                _run_to_end(controller)
            finally:
                controller.teardown()
            runs.append([r["hold_time"] for r in task.trial_start_reads])
        assert runs[0] == runs[1]

    def test_default_before_first_trial(self) -> None:
        task = DistTestTask()
        controller, _ = _make_dist_controller(task, {"hold_time": _UNIFORM}, seed=3)
        controller.setup()
        try:
            assert task.params["hold_time"] == 0.5
        finally:
            controller.teardown()

    def test_constants_not_redrawn(self) -> None:
        task = DistTestTask()
        controller, _ = _make_dist_controller(
            task, {"hold_time": _UNIFORM, "timeout": 1.5}, seed=4,
        )
        controller.setup()
        try:
            _run_to_end(controller)
        finally:
            controller.teardown()
        assert {r["timeout"] for r in task.trial_start_reads} == {1.5}

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("timeout", {"type": "uniform", "low": 0.0, "high": 1.0}),  # not randomizable
            ("count", {"type": "uniform", "low": 1.0, "high": 3.0}),  # continuous on int
            ("hold_time", {"type": "uniform", "low": -1.0, "high": 1.0}),  # below min
            ("hold_time", {"type": "uniform", "low": 1.0, "high": 11.0}),  # above max
            ("hold_time", {"type": "choice", "values": [0.5, "a"]}),  # wrong type
            ("hold_time", {"type": "uniform", "low": 1.0}),  # malformed
            ("count", {"type": "choice", "values": [1.5, 2.5]}),  # floats on int
        ],
    )
    def test_setup_rejects_invalid(self, name: str, value: dict[str, Any]) -> None:
        controller, _ = _make_dist_controller(DistTestTask(), {name: value})
        with pytest.raises(ValueError, match=name):
            controller.setup()

    def test_choice_on_int_param_yields_ints(self) -> None:
        task = DistTestTask()
        spec = {"type": "choice", "values": [2, 4, 6]}
        controller, _ = _make_dist_controller(task, {"count": spec}, seed=5)
        controller.setup()
        try:
            _run_to_end(controller)
        finally:
            controller.teardown()
        counts = [r["count"] for r in task.trial_start_reads]
        assert all(type(c) is int and c in (2, 4, 6) for c in counts)
        assert len(set(counts)) > 1

    def test_choice_on_float_param_yields_floats(self) -> None:
        task = DistTestTask()
        spec = {"type": "choice", "values": [1, 2]}
        controller, _ = _make_dist_controller(task, {"hold_time": spec}, seed=5)
        controller.setup()
        try:
            _run_to_end(controller)
        finally:
            controller.teardown()
        assert all(type(r["hold_time"]) is float for r in task.trial_start_reads)

    def test_configured_params_returns_spec_not_draw(self) -> None:
        task = DistTestTask()
        spec = {"type": "choice", "values": [2, 4]}
        controller, _ = _make_dist_controller(
            task, {"hold_time": _UNIFORM, "count": spec}, seed=6,
        )
        controller.setup()
        try:
            assert controller.start_first_trial()
            configured = controller.configured_params
            assert configured["hold_time"] == _UNIFORM
            assert configured["count"] == spec  # no 'weights': None
            assert configured["timeout"] == 2.0
            configured["timeout"] = 99.0  # a fresh dict each time
            assert controller.configured_params["timeout"] == 2.0
        finally:
            controller.teardown()

    def test_valid_update_switches_scalar_to_distribution(self) -> None:
        task = DistTestTask()
        controller, pub = _make_dist_controller(task, {"hold_time": 0.4}, seed=7)
        controller.setup()
        try:
            assert controller.start_first_trial()
            assert task.params["hold_time"] == 0.4
            controller.request_param_updates({"hold_time": _UNIFORM})
            # Not applied mid-trial.
            assert task.params["hold_time"] == 0.4
            while controller.tick() and controller.trial_manager.current_trial < 2:
                time.sleep(0.0005)
        finally:
            controller.teardown()
        (applied,) = pub.param_updates()
        assert applied["old_value"] == 0.4
        assert applied["new_value"] == _UNIFORM
        assert controller.configured_params["hold_time"] == _UNIFORM
        later = [r["hold_time"] for r in task.trial_start_reads[1:]]
        assert later and all(0.2 <= v <= 0.8 for v in later)

    def test_update_from_distribution_to_scalar_takes_effect(self) -> None:
        task = DistTestTask()
        controller, pub = _make_dist_controller(task, {"hold_time": _UNIFORM}, seed=8)
        controller.setup()
        try:
            assert controller.start_first_trial()
            controller.request_param_updates({"hold_time": 0.25})
            while controller.tick() and controller.trial_manager.current_trial < 1:
                time.sleep(0.0005)
        finally:
            controller.teardown()
        assert task.trial_start_reads[1]["hold_time"] == 0.25
        (applied,) = pub.param_updates()
        assert applied["old_value"] == _UNIFORM
        assert applied["new_value"] == 0.25

    @pytest.mark.parametrize(
        ("param", "bad"),
        [
            ("hold_time", {"type": "uniform", "low": 0.0, "high": 99.0}),
            ("hold_time", {"type": "nope"}),
            ("timeout", {"type": "uniform", "low": 0.0, "high": 1.0}),
            ("count", {"type": "uniform", "low": 1.0, "high": 2.0}),
            ("count", {"type": "choice", "values": [1.5, 2.5]}),  # floats on int
        ],
    )
    def test_invalid_update_rejected(self, param: str, bad: dict[str, Any]) -> None:
        task = DistTestTask()
        controller, pub = _make_dist_controller(task, seed=9)
        controller.setup()
        try:
            assert controller.start_first_trial()
            before = controller.configured_params
            with pytest.raises(ParamUpdateError) as exc_info:
                controller.request_param_updates({param: bad})
            assert set(exc_info.value.errors) == {param}
            assert controller.pending_params == {}
            while controller.tick() and controller.trial_manager.current_trial < 1:
                time.sleep(0.0005)
        finally:
            controller.teardown()
        assert controller.configured_params == before
        assert pub.param_updates() == []


# ---------------------------------------------------------------------------
# Mid-session parameter requests (ADR-021)
# ---------------------------------------------------------------------------


class EditTestTask(DistTestTask):
    """Adds an editable constant, a fixed bounded one, and a string."""

    PARAMS = {
        **DistTestTask.PARAMS,
        "radius": ParamSpec(
            type=float, default=0.5, unit="m", min=0.0, max=1.0, editable=True,
        ),
        "label": ParamSpec(type=str, default="a"),
    }


def _edit_controller(
    num_trials: int = 8, params: dict[str, Any] | None = None,
) -> tuple[TaskController, EditTestTask, _StubPublisher]:
    task = EditTestTask()
    controller, pub = _make_dist_controller(
        task, params, seed=1, num_trials=num_trials,
    )
    controller.setup()
    return controller, task, pub


def _tick_to_trial(controller: TaskController, trial: int) -> None:
    while controller.trial_manager.current_trial < trial:
        assert controller.tick()
        time.sleep(0.0005)


class TestParamSpecEditable:
    def test_randomizable_implies_editable(self) -> None:
        spec = ParamSpec(type=float, default=0.5, min=0.0, max=1.0, randomizable=True)
        assert spec.editable

    def test_editable_not_implied_by_default(self) -> None:
        assert not ParamSpec(type=float, default=0.5, min=0.0, max=1.0).editable

    @pytest.mark.parametrize("type_", [str, bool])
    def test_rejects_non_numeric_types(self, type_: type) -> None:
        with pytest.raises(ValueError, match="int or float"):
            ParamSpec(type=type_, default=type_(), editable=True)

    @pytest.mark.parametrize("bounds", [{}, {"min": 0.0}, {"max": 1.0}])
    def test_requires_both_bounds(self, bounds: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="both min and max"):
            ParamSpec(type=float, default=0.5, editable=True, **bounds)


class TestRequestParamUpdates:
    def test_invalid_entry_rejects_batch_and_queues_nothing(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            with pytest.raises(ParamUpdateError) as exc_info:
                # The valid entry comes first so a partial queue would show.
                controller.request_param_updates({"radius": 0.25, "hold_time": 99.0})
            assert set(exc_info.value.errors) == {"hold_time"}
            assert controller.pending_params == {}
        finally:
            controller.teardown()

    def test_collects_one_error_per_failing_parameter(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            with pytest.raises(ParamUpdateError) as exc_info:
                controller.request_param_updates(
                    {"radius": 5.0, "hold_time": -1.0, "nope": 1, "timeout": 1.0},
                )
            assert set(exc_info.value.errors) == {"radius", "hold_time", "nope", "timeout"}
            assert isinstance(exc_info.value, ValueError)
        finally:
            controller.teardown()

    def test_unknown_parameter_rejected(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            with pytest.raises(ParamUpdateError, match="nope"):
                controller.request_param_updates({"nope": 1.0})
        finally:
            controller.teardown()

    @pytest.mark.parametrize("name", ["timeout", "label"])
    def test_non_editable_parameter_rejected(self, name: str) -> None:
        controller, _, _ = _edit_controller()
        try:
            with pytest.raises(ParamUpdateError, match="not editable"):
                controller.request_param_updates({name: 1.0 if name == "timeout" else "b"})
            assert controller.pending_params == {}
        finally:
            controller.teardown()

    def test_wrong_type_reported_as_param_error(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            with pytest.raises(ParamUpdateError) as exc_info:
                controller.request_param_updates({"radius": "big"})
            assert "radius" in exc_info.value.errors
        finally:
            controller.teardown()

    def test_distribution_on_non_randomizable_editable_rejected(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            with pytest.raises(ParamUpdateError, match="not randomizable"):
                controller.request_param_updates({"radius": _UNIFORM})
        finally:
            controller.teardown()

    def test_change_before_first_trial_is_in_effect_on_it(self) -> None:
        controller, task, pub = _edit_controller()
        try:
            controller.request_param_updates({"radius": 0.25, "hold_time": _UNIFORM})
            assert controller.pending_params == {"radius": 0.25, "hold_time": _UNIFORM}
            assert controller.start_first_trial()
            assert task.trial_start_reads[0]["radius"] == 0.25
            assert 0.2 <= task.trial_start_reads[0]["hold_time"] <= 0.8
            assert controller.pending_params == {}
            assert {u["param"] for u in pub.param_updates()} == {"radius", "hold_time"}
        finally:
            controller.teardown()

    def test_change_while_trials_stopped_is_in_effect_on_restart(self) -> None:
        controller, task, _ = _edit_controller()
        try:
            assert controller.start_first_trial()
            controller.trial_manager.request_stop(after="trial")
            while controller.tick():
                time.sleep(0.0005)
            controller.request_param_updates({"radius": 0.25})
            assert task.params["radius"] == 0.5  # not yet
            controller.trial_manager.clear_stop_request()
            assert controller.start_first_trial()
            assert task.trial_start_reads[-1]["radius"] == 0.25
        finally:
            controller.teardown()

    def test_applies_at_next_trial_not_mid_trial(self) -> None:
        controller, task, pub = _edit_controller()
        try:
            assert controller.start_first_trial()
            controller.request_param_updates({"radius": 0.25})
            assert task.params["radius"] == 0.5
            assert pub.param_updates() == []
            _tick_to_trial(controller, 1)
            assert task.trial_start_reads[1]["radius"] == 0.25
            (applied,) = pub.param_updates()
            assert applied["param"] == "radius"
            assert applied["old_value"] == 0.5
            assert applied["new_value"] == 0.25
            assert applied["trial_number"] == 1
        finally:
            controller.teardown()

    def test_two_requests_for_one_parameter_apply_once_with_original_old_value(
        self,
    ) -> None:
        controller, _, pub = _edit_controller()
        try:
            assert controller.start_first_trial()
            controller.request_param_updates({"radius": 0.25})
            controller.request_param_updates({"radius": 0.75})
            assert controller.pending_params == {"radius": 0.75}
            _tick_to_trial(controller, 1)
            (applied,) = pub.param_updates()
            assert applied["old_value"] == 0.5
            assert applied["new_value"] == 0.75
        finally:
            controller.teardown()

    def test_requesting_current_value_withdraws_pending_change(self) -> None:
        controller, task, pub = _edit_controller()
        try:
            assert controller.start_first_trial()
            controller.request_param_updates({"radius": 0.25})
            controller.request_param_updates({"radius": 0.5})
            assert controller.pending_params == {}
            _tick_to_trial(controller, 1)
            assert pub.param_updates() == []
            assert task.trial_start_reads[1]["radius"] == 0.5
        finally:
            controller.teardown()

    def test_requesting_current_value_with_nothing_pending_is_noop(self) -> None:
        controller, _, pub = _edit_controller()
        try:
            controller.request_param_updates({"radius": 0.5})
            assert controller.pending_params == {}
            assert controller.start_first_trial()
            assert pub.param_updates() == []
        finally:
            controller.teardown()

    def test_setup_params_stay_fixed_after_apply(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            before = controller.setup_params
            controller.request_param_updates({"radius": 0.25})
            assert controller.start_first_trial()
            assert controller.configured_params["radius"] == 0.25
            assert controller.setup_params == before
            assert before["radius"] == 0.5
        finally:
            controller.teardown()

    def test_pending_params_is_json_native_and_a_copy(self) -> None:
        controller, _, _ = _edit_controller()
        try:
            controller.request_param_updates({"hold_time": _UNIFORM})
            pending = controller.pending_params
            assert pending == {"hold_time": _UNIFORM}
            pending["hold_time"] = 1.0
            assert controller.pending_params == {"hold_time": _UNIFORM}
        finally:
            controller.teardown()

    def test_accepted_batch_applies_together_on_one_trial(self) -> None:
        controller, task, pub = _edit_controller()
        try:
            assert controller.start_first_trial()
            controller.request_param_updates({"radius": 0.25, "hold_time": 0.3})
            _tick_to_trial(controller, 1)
            assert task.trial_start_reads[1]["radius"] == 0.25
            assert task.trial_start_reads[1]["hold_time"] == 0.3
            assert {u["trial_number"] for u in pub.param_updates()} == {1}
        finally:
            controller.teardown()


class TestDistributionErrorMessage:
    def test_low_not_below_high_is_one_line_without_url(self) -> None:
        from hapticore.tasks.center_out import CenterOutTask

        controller, _ = _make_dist_controller(CenterOutTask(), num_trials=2)
        controller.setup()
        try:
            with pytest.raises(ParamUpdateError) as exc_info:
                controller.request_param_updates(
                    {"center_hold_duration": {"type": "uniform", "low": 0.7, "high": 0.3}},
                )
        finally:
            controller.teardown()
        message = exc_info.value.errors["center_hold_duration"]
        assert "\n" not in message
        assert "errors.pydantic.dev" not in message
        assert message == (
            "Parameter 'center_hold_duration': invalid distribution: uniform: Value error, "
            "low must be less than high (got low=0.7, high=0.3)"
        )


# ---------------------------------------------------------------------------
# Rejected force fields (ADR-024)
# ---------------------------------------------------------------------------


class RejectingHaptic(MockHapticInterface):
    """Rejects set_force_field for chosen field types."""

    def __init__(self, reject: set[str] | None = None, no_reply: bool = False) -> None:
        super().__init__()
        self.reject = reject if reject is not None else set()
        self.no_reply = no_reply

    def send_command(self, cmd: Command) -> CommandResponse:
        super().send_command(cmd)
        field_type = cmd.params.get("type")
        if cmd.method == "set_force_field" and field_type in self.reject:
            return CommandResponse(
                command_id=cmd.command_id, success=False, result={},
                error=f"bad {field_type}", no_reply=self.no_reply,
            )
        return CommandResponse(command_id=cmd.command_id, success=True, result={})


class FieldTask(SimpleTestTask):
    """Sets a field when a trial becomes active; records on_trial_end outcomes."""

    FIELD = "cart_pendulum"
    ends: list[str]

    def on_trial_start(self, condition: dict[str, Any]) -> None:
        super().on_trial_start(condition)
        if not hasattr(self, "ends"):
            self.ends = []

    def on_trial_end(self, outcome: str) -> None:
        self.ends.append(outcome)

    def set_active_field(self) -> None:
        self.set_field(self.FIELD, {})


def _field_controller(
    task: FieldTask, haptic: RejectingHaptic, num_trials: int = 10
) -> tuple[TaskController, EventPublisher, zmq.Context[Any]]:
    controller, _, _, pub, _, ctx = _make_controller(task, num_trials=num_trials)
    controller.haptic = haptic
    return controller, pub, ctx


class TestRejectedField:
    def test_rejection_mid_trial_aborts_and_starts_next(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        try:
            controller.setup()
            task.haptic = haptic
            assert controller.start_first_trial()
            assert task.state == "active"
            task.timer.set("time_expired", 100.0)
            # Capture event transitions
            sent: list[int] = []
            controller.sync.send_event_code = sent.append  # type: ignore[method-assign,assignment]
            task.set_active_field()
            controller.tick()
            log = controller.trial_manager.get_trial_log()
            assert log[0]["outcome"] == "field_error"
            assert log[0]["field"] == "cart_pendulum"
            assert "bad cart_pendulum" in log[0]["error"]
            assert task.ends == ["field_error"]
            # _force_abort sent iti's code, then the next trial began (active).
            assert sent[0] == SimpleTestTask.STATE_CODES["iti"]
            assert task.state == "active"
            assert task.trial_number == 1
            assert not task.timer.is_active("time_expired")  # old timers were cancelled
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_force_abort_transition_carries_initial_state_code(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        published: list[StateTransition] = []

        def capture(topic: bytes, payload: bytes) -> None:
            if msgpack.unpackb(payload, raw=False).get("__msg_type__") == "StateTransition":
                published.append(deserialize(payload, StateTransition))

        pub.publish = capture  # type: ignore[method-assign,assignment]
        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            task.set_active_field()
            controller.tick()
            aborts = [t for t in published if t.trigger == "_force_abort"]
            assert len(aborts) == 1
            assert aborts[0].new_state == "iti"
            assert aborts[0].event_code == SimpleTestTask.STATE_CODES["iti"]
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_three_consecutive_rejected_trials_stop_trials(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            running = True
            for _ in range(3):
                assert running
                task.set_active_field()
                running = controller.tick()
            assert not running
            assert controller.stop_reason is not None
            assert "3 trials in a row" in controller.stop_reason
            assert "cart_pendulum" in controller.stop_reason
            assert len(controller.trial_manager.get_trial_log()) == 3
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_clean_trial_resets_count(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)

        def reject_trial() -> bool:
            task.set_active_field()
            return controller.tick()

        def clean_trial() -> bool:
            task.log_trial("success")
            task.trigger("completed")
            task.trigger("trial_end")
            return controller.tick()

        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            results = [
                reject_trial(), reject_trial(),
                clean_trial(),
                reject_trial(), reject_trial(),
            ]
            assert all(results)
            assert controller.stop_reason is None
            assert not controller.trial_manager.is_complete
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_no_reply_stops_trials_at_once(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"}, no_reply=True)
        controller, pub, ctx = _field_controller(task, haptic)
        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            task.set_active_field()
            assert controller.tick() is False
            assert controller.trial_manager.get_trial_log()[0]["outcome"] == "field_error"
            assert controller.stop_reason is not None
            assert "didn't reply" in controller.stop_reason
            assert task.state == "iti"
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_outcome_already_logged_is_not_overwritten(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            task.log_trial("success")
            task.set_active_field()
            controller.tick()
            log = controller.trial_manager.get_trial_log()
            assert log[0]["outcome"] == "success"
            assert sum(1 for e in log if e["trial_number"] == 0) == 1
            assert task.ends == ["success"]
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_rejection_between_trials_fires_no_abort(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        triggers: list[str] = []
        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            # Back to the initial state without a trial_end transition.
            task.log_trial("success")
            task.trigger("completed")
            task.trigger("trial_end")
            controller._trial_ended = False
            assert task.state == "iti"
            orig = task.trigger
            def traced_trigger(name: str, *a: Any, **k: Any) -> Any:
                triggers.append(name)
                return orig(name, *a, **k)

            task.trigger = traced_trigger
            task.set_active_field()
            controller.tick()
            assert "_force_abort" not in triggers
            assert task.ends == []
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_rejection_during_setup_raises(self) -> None:
        class SetupFieldTask(FieldTask):
            def setup(self, *args: Any, **kwargs: Any) -> None:
                super().setup(*args, **kwargs)
                self.set_field("cart_pendulum", {})

        task = SetupFieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        try:
            with pytest.raises(RuntimeError, match="cart_pendulum.*bad cart_pendulum"):
                controller.setup()
        finally:
            controller.teardown()
            pub.close()
            ctx.term()

    def test_resume_after_escalation_stop(self) -> None:
        task = FieldTask()
        haptic = RejectingHaptic({"cart_pendulum"})
        controller, pub, ctx = _field_controller(task, haptic)
        try:
            controller.setup()
            task.haptic = haptic
            controller.start_first_trial()
            for _ in range(3):
                task.set_active_field()
                controller.tick()
            assert controller.stop_reason is not None
            controller.trial_manager.clear_stop_request()
            controller._running = False
            assert controller.start_first_trial()
            assert controller.stop_reason is None
            assert controller._field_error_streak == 0
            assert controller.tick() is True
        finally:
            controller.teardown()
            pub.close()
            ctx.term()
