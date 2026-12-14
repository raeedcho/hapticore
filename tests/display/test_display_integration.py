"""Integration tests for DisplayProcess with PsychoPy.

Guarded by ``pytest.importorskip("psychopy")`` and ``@pytest.mark.display``.
Tests the full frame loop including command dispatch and timing events.
"""

from __future__ import annotations

import time

import pytest

pytest.importorskip("psychopy")

import msgpack  # noqa: E402
import zmq  # noqa: E402

from hapticore.core.config import DisplayConfig, ZMQConfig  # noqa: E402
from hapticore.core.messages import TOPIC_DISPLAY, TOPIC_EVENT, TOPIC_STATE  # noqa: E402
from hapticore.core.messaging import make_ipc_address  # noqa: E402


def _make_zmq_config() -> ZMQConfig:
    """Generate a ZMQConfig with unique addresses for test isolation."""
    return ZMQConfig(
        event_pub_address=make_ipc_address("dp_evt"),
        haptic_state_address=make_ipc_address("dp_state"),
        display_event_address=make_ipc_address("dp_tevt"),
    )


class _DisplayHarness:
    """Run a headless DisplayProcess and collect its timing messages."""

    def __init__(self, config: DisplayConfig | None = None, *, settle: bool = True) -> None:
        from hapticore.display.process import DisplayProcess

        self._zmq_config = _make_zmq_config()
        self._settle = settle
        self.proc = DisplayProcess(
            display_config=config or DisplayConfig(),
            zmq_config=self._zmq_config,
            headless=True,
        )
        self.flips: list[dict[str, object]] = []
        self.heartbeats: list[dict[str, object]] = []

    def __enter__(self) -> _DisplayHarness:
        self.ctx = zmq.Context()
        self.pub = self.ctx.socket(zmq.PUB)
        self.pub.setsockopt(zmq.LINGER, 0)
        self.pub.bind(self._zmq_config.event_pub_address)
        self.sub = self.ctx.socket(zmq.SUB)
        self.sub.setsockopt(zmq.LINGER, 0)
        self.sub.connect(self._zmq_config.display_event_address)
        self.sub.subscribe(TOPIC_EVENT)
        self.proc.start()
        if self._settle:
            # Heartbeats prove the timing stream is up; the display's own
            # command SUB connects at about the same time.
            self.wait_for_heartbeats(1, timeout=15.0)
            time.sleep(0.5)
        return self

    def __exit__(self, *exc: object) -> None:
        self.proc.request_shutdown()
        self.proc.join(timeout=3.0)
        alive = self.proc.is_alive()
        self.pub.close()
        self.sub.close()
        self.ctx.term()
        assert not alive

    def send(self, cmd: dict[str, object]) -> None:
        cmd = {**cmd, "timestamp": time.monotonic()}
        self.pub.send_multipart(
            [TOPIC_DISPLAY, msgpack.packb(cmd, use_bin_type=True)],
        )

    def pump(self, timeout_ms: int = 0) -> None:
        while self.sub.poll(timeout_ms):
            _topic, data = self.sub.recv_multipart()
            msg = msgpack.unpackb(data, raw=False)
            if msg["__msg_type__"] == "DisplayFlip":
                self.flips.append(msg)
            else:
                self.heartbeats.append(msg)
            timeout_ms = 0

    def _wait(self, cond: object, what: str, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while not cond():  # type: ignore[operator]
            assert time.monotonic() < deadline, f"timed out waiting for {what}"
            self.pump(50)

    def wait_for_flips(self, n: int, timeout: float = 5.0) -> list[dict[str, object]]:
        self._wait(lambda: len(self.flips) >= n, f"{n} DisplayFlip(s)", timeout)
        return self.flips

    def wait_for_heartbeats(self, n: int, timeout: float = 5.0) -> None:
        self._wait(lambda: len(self.heartbeats) >= n, f"{n} heartbeat(s)", timeout)


@pytest.mark.display
class TestDisplayIntegration:
    """Full integration tests for DisplayProcess frame loop."""

    def test_show_command_no_crash(self) -> None:
        """Start DisplayProcess, send a show command, run for 10 frames, no crash."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        ctx = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.LINGER, 0)
        pub.bind(zmq_config.event_pub_address)

        try:
            time.sleep(2.5)

            payload = msgpack.packb(
                {
                    "action": "show",
                    "stim_id": "target",
                    "params": {"type": "circle", "radius": 0.01},
                    "timestamp": time.monotonic(),
                },
                use_bin_type=True,
            )
            pub.send_multipart([TOPIC_DISPLAY, payload])

            # Let it run for a few frames
            time.sleep(0.5)
            assert proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()
            pub.close()
            ctx.term()

    def test_show_publishes_display_flip(self) -> None:
        """A 'show' command yields a DisplayFlip with the stim and flip time."""
        with _DisplayHarness() as h:
            h.send({"action": "show", "stim_id": "target",
                    "params": {"type": "circle", "radius": 0.01}})
            flips = h.wait_for_flips(1)
            flip = flips[0]
            assert flip["__msg_type__"] == "DisplayFlip"
            assert flip["changes"] == [{"action": "show", "stim_id": "target"}]
            assert flip["sequence"] == 0
            assert flip["photodiode"] == 1
            assert flip["timestamp"] >= flip["command_timestamp"] > 0

    def test_hide_only_frame_publishes_flip_and_toggles_patch(self) -> None:
        with _DisplayHarness() as h:
            h.send({"action": "show", "stim_id": "target",
                    "params": {"type": "circle", "radius": 0.01}})
            h.wait_for_flips(1)
            h.send({"action": "hide", "stim_id": "target"})
            flips = h.wait_for_flips(2)
            assert flips[1]["changes"] == [{"action": "hide", "stim_id": "target"}]
            assert flips[1]["photodiode"] == 0

    def test_clear_only_frame_publishes_flip_and_toggles_patch(self) -> None:
        with _DisplayHarness() as h:
            h.send({"action": "clear"})
            flips = h.wait_for_flips(1)
            assert flips[0]["changes"] == [{"action": "clear", "stim_id": None}]
            assert flips[0]["photodiode"] == 1

    def test_update_scene_frame_lists_updates_including_cursor(self) -> None:
        with _DisplayHarness() as h:
            h.send({"action": "show", "stim_id": "target",
                    "params": {"type": "circle", "radius": 0.01}})
            h.wait_for_flips(1)
            h.send({"action": "update_scene", "params": {
                "__cursor": {"visible": False},
                "target": {"position": [0.01, 0.0]},
            }})
            flips = h.wait_for_flips(2)
            assert flips[1]["changes"] == [
                {"action": "update", "stim_id": "__cursor"},
                {"action": "update", "stim_id": "target"},
            ]
            assert flips[1]["photodiode"] == 0

    def test_cursor_only_update_toggles_patch(self) -> None:
        with _DisplayHarness() as h:
            h.send({"action": "update_scene",
                    "params": {"__cursor": {"visible": False}}})
            flips = h.wait_for_flips(1)
            assert flips[0]["changes"] == [{"action": "update", "stim_id": "__cursor"}]
            assert flips[0]["photodiode"] == 1

    def test_consecutive_changed_frames_alternate_and_count(self) -> None:
        with _DisplayHarness() as h:
            for i in range(3):
                h.send({"action": "clear"})
                h.wait_for_flips(i + 1)
            flips = h.flips
            assert [f["sequence"] for f in flips[:3]] == [0, 1, 2]
            assert [f["photodiode"] for f in flips[:3]] == [1, 0, 1]

    def test_disabled_photodiode_reports_none(self) -> None:
        with _DisplayHarness(DisplayConfig(photodiode_enabled=False)) as h:
            h.send({"action": "clear"})
            assert h.wait_for_flips(1)[0]["photodiode"] is None

    def test_failed_command_publishes_no_flip(self) -> None:
        with _DisplayHarness() as h:
            # Missing stim_id raises inside the handler: not applied.
            h.send({"action": "show", "params": {"type": "circle", "radius": 0.01}})
            h.send({"action": "bogus"})
            # Commands are handled in order, so the first flip is the clear's
            # only if neither failure counted as applied.
            h.send({"action": "clear"})
            flip = h.wait_for_flips(1)[0]
            assert flip["sequence"] == 0
            assert flip["changes"] == [{"action": "clear", "stim_id": None}]

    def test_idle_frames_publish_no_flip_but_heartbeats(self) -> None:
        with _DisplayHarness() as h:
            h.wait_for_heartbeats(2)
            assert h.flips == []

    def test_heartbeat_cadence(self) -> None:
        """After startup, heartbeats keep a cadence the logger handshake can rely on."""
        with _DisplayHarness() as h:
            # The harness has settled on the first heartbeat, so startup
            # (PsychoPy import, window creation) is excluded from the timing.
            assert h.heartbeats[0]["__msg_type__"] == "DisplayHeartbeat"
            # Check cadence from the messages' own timestamps: the first
            # heartbeat plus 5 more, spanning under 1 s, each gap under 0.25 s.
            h.wait_for_heartbeats(6, timeout=5.0)
            stamps = [float(m["timestamp"]) for m in h.heartbeats[:6]]
            assert stamps[-1] - stamps[0] < 1.0, stamps
            gaps = [b - a for a, b in zip(stamps, stamps[1:], strict=False)]
            assert all(0 < g < 0.25 for g in gaps), gaps

    def test_show_hide_show_no_crash(self) -> None:
        """Send show, hide, then show again for same stim_id — no crash."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        ctx = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.LINGER, 0)
        pub.bind(zmq_config.event_pub_address)

        try:
            time.sleep(2.5)

            for action in ["show", "hide", "show"]:
                msg: dict = {
                    "action": action,
                    "stim_id": "target",
                    "timestamp": time.monotonic(),
                }
                if action == "show":
                    msg["params"] = {"type": "circle", "radius": 0.01}
                payload = msgpack.packb(msg, use_bin_type=True)
                pub.send_multipart([TOPIC_DISPLAY, payload])
                time.sleep(0.1)

            time.sleep(0.3)
            assert proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()
            pub.close()
            ctx.term()

    def test_headless_empty_loop_no_crash(self) -> None:
        """Run for 100+ frames headless with no stimuli — verify no crash."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        try:
            # headless flip is very fast, 100 frames should complete quickly
            time.sleep(2.0)
            assert proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()


@pytest.mark.display
class TestCartPendulumRendering:
    """Integration tests for cup-and-ball rendering from field_state."""

    def test_cart_pendulum_state_no_crash(self) -> None:
        """Publish cart_pendulum haptic state — process stays alive."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        ctx = zmq.Context()
        state_pub = ctx.socket(zmq.PUB)
        state_pub.setsockopt(zmq.LINGER, 0)
        state_pub.bind(zmq_config.haptic_state_address)

        try:
            time.sleep(2.5)

            # Publish haptic state with cart_pendulum field_state
            state = {
                "position": [0.0, 0.0, 0.0],
                "velocity": [0.0, 0.0, 0.0],
                "active_field": "cart_pendulum",
                "field_state": {
                    "cup_x": 0.0,
                    "ball_x": 0.02,
                    "ball_y": -0.1,
                    "phi": 0.2,
                    "phi_dot": 0.0,
                    "spilled": False,
                },
            }
            for _ in range(5):
                payload = msgpack.packb(state, use_bin_type=True)
                state_pub.send_multipart([TOPIC_STATE, payload])
                time.sleep(0.05)

            time.sleep(0.5)
            assert proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()
            state_pub.close()
            ctx.term()

    def test_spill_state_no_crash(self) -> None:
        """Publish spilled=False then spilled=True — process stays alive."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        ctx = zmq.Context()
        state_pub = ctx.socket(zmq.PUB)
        state_pub.setsockopt(zmq.LINGER, 0)
        state_pub.bind(zmq_config.haptic_state_address)

        try:
            time.sleep(2.5)

            for spilled in [False, True, False]:
                state = {
                    "position": [0.0, 0.0, 0.0],
                    "velocity": [0.0, 0.0, 0.0],
                    "active_field": "cart_pendulum",
                    "field_state": {
                        "cup_x": 0.0,
                        "ball_x": 0.0,
                        "ball_y": -0.1,
                        "phi": 0.0,
                        "phi_dot": 0.0,
                        "spilled": spilled,
                    },
                }
                payload = msgpack.packb(state, use_bin_type=True)
                state_pub.send_multipart([TOPIC_STATE, payload])
                time.sleep(0.1)

            time.sleep(0.3)
            assert proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()
            state_pub.close()
            ctx.term()

    def test_field_type_switch_no_crash(self) -> None:
        """Switch from cart_pendulum to null — process stays alive."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        ctx = zmq.Context()
        state_pub = ctx.socket(zmq.PUB)
        state_pub.setsockopt(zmq.LINGER, 0)
        state_pub.bind(zmq_config.haptic_state_address)

        try:
            time.sleep(2.5)

            # Start with cart_pendulum
            cp_state = {
                "position": [0.0, 0.0, 0.0],
                "velocity": [0.0, 0.0, 0.0],
                "active_field": "cart_pendulum",
                "field_state": {
                    "cup_x": 0.0,
                    "ball_x": 0.0,
                    "ball_y": -0.1,
                    "phi": 0.0,
                    "phi_dot": 0.0,
                    "spilled": False,
                },
            }
            for _ in range(3):
                payload = msgpack.packb(cp_state, use_bin_type=True)
                state_pub.send_multipart([TOPIC_STATE, payload])
                time.sleep(0.05)

            # Switch to null field
            null_state = {
                "position": [0.0, 0.0, 0.0],
                "velocity": [0.0, 0.0, 0.0],
                "active_field": "null",
                "field_state": {},
            }
            for _ in range(3):
                payload = msgpack.packb(null_state, use_bin_type=True)
                state_pub.send_multipart([TOPIC_STATE, payload])
                time.sleep(0.05)

            time.sleep(0.3)
            assert proc.is_alive()
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()
            state_pub.close()
            ctx.term()

    def test_end_to_end_with_display_commands(self) -> None:
        """Full sequence: show target, cart_pendulum state, clear — no crash."""
        from hapticore.display.process import DisplayProcess

        zmq_config = _make_zmq_config()
        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=zmq_config,
            headless=True,
        )
        proc.start()

        ctx = zmq.Context()
        cmd_pub = ctx.socket(zmq.PUB)
        cmd_pub.setsockopt(zmq.LINGER, 0)
        cmd_pub.bind(zmq_config.event_pub_address)

        state_pub = ctx.socket(zmq.PUB)
        state_pub.setsockopt(zmq.LINGER, 0)
        state_pub.bind(zmq_config.haptic_state_address)

        event_sub = ctx.socket(zmq.SUB)
        event_sub.setsockopt(zmq.LINGER, 0)
        event_sub.connect(zmq_config.display_event_address)
        event_sub.subscribe(TOPIC_EVENT)

        try:
            time.sleep(2.5)

            # Show a target circle
            show_cmd = msgpack.packb(
                {
                    "action": "show",
                    "stim_id": "target",
                    "params": {"type": "circle", "radius": 1.0},
                    "timestamp": time.monotonic(),
                },
                use_bin_type=True,
            )
            # Send repeatedly to cover ZMQ slow-joiner window
            for _ in range(3):
                cmd_pub.send_multipart([TOPIC_DISPLAY, show_cmd])
                time.sleep(0.05)

            # Publish 50 cart_pendulum states
            for i in range(50):
                state = {
                    "position": [0.0, 0.0, 0.0],
                    "velocity": [0.0, 0.0, 0.0],
                    "active_field": "cart_pendulum",
                    "field_state": {
                        "cup_x": 0.001 * i,
                        "ball_x": 0.001 * i + 0.02,
                        "ball_y": -0.1,
                        "phi": 0.1,
                        "phi_dot": 0.0,
                        "spilled": False,
                    },
                }
                payload = msgpack.packb(state, use_bin_type=True)
                state_pub.send_multipart([TOPIC_STATE, payload])
                time.sleep(0.02)

            # Clear
            clear_cmd = msgpack.packb(
                {"action": "clear", "timestamp": time.monotonic()},
                use_bin_type=True,
            )
            cmd_pub.send_multipart([TOPIC_DISPLAY, clear_cmd])
            time.sleep(0.3)

            assert proc.is_alive()

            # Check for at least one DisplayFlip
            poller = zmq.Poller()
            poller.register(event_sub, zmq.POLLIN)
            received = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                socks = dict(poller.poll(100))
                if event_sub in socks:
                    _topic, data = event_sub.recv_multipart()
                    event = msgpack.unpackb(data, raw=False)
                    if event.get("__msg_type__") == "DisplayFlip":
                        received = True
                        break

            assert received, "Expected at least one DisplayFlip"
        finally:
            proc.request_shutdown()
            proc.join(timeout=3.0)
            assert not proc.is_alive()
            cmd_pub.close()
            state_pub.close()
            event_sub.close()
            ctx.term()


@pytest.mark.display
def test_factory_ready_means_first_command_is_not_dropped() -> None:
    """A show sent right after the factory returns produces a DisplayFlip."""
    from unittest.mock import patch

    from hapticore.core.messages import DisplayFlip, deserialize
    from hapticore.core.messaging import EventPublisher
    from hapticore.display import factory
    from hapticore.display.process import DisplayProcess

    zmq_cfg = _make_zmq_config()
    ctx = zmq.Context()
    pub = EventPublisher(ctx, zmq_cfg.event_pub_address)

    def headless_process(*args: object, **kwargs: object) -> DisplayProcess:
        kwargs["headless"] = True
        return DisplayProcess(*args, **kwargs)  # type: ignore[arg-type]

    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.LINGER, 0)
    try:
        with patch("hapticore.display.process.DisplayProcess", headless_process):
            with factory.make_display_interface(
                DisplayConfig(backend="psychopy"), zmq_cfg, publisher=pub,
            ) as display:
                # The observer SUB is only for watching; it joins after the
                # factory returns, so wait for a heartbeat (not a sleep)
                # before judging the flips.
                sub.connect(zmq_cfg.display_event_address)
                sub.subscribe(TOPIC_EVENT)
                deadline = time.monotonic() + 5.0
                heard = False
                while not heard:
                    assert time.monotonic() < deadline, "observer never joined"
                    if sub.poll(50):
                        _t, data = sub.recv_multipart()
                        heard = msgpack.unpackb(data, raw=False)["__msg_type__"] == (
                            "DisplayHeartbeat"
                        )
                display.show_stimulus("target", {"type": "circle", "radius": 0.01})
                seen: list[object] = []
                shown = False
                while not shown:
                    assert time.monotonic() < deadline, f"no show flip; saw {seen}"
                    if not sub.poll(50):
                        continue
                    _t, data = sub.recv_multipart()
                    try:
                        flip = deserialize(data, DisplayFlip)
                    except TypeError:
                        continue  # heartbeat
                    seen.append(flip.changes)  # type: ignore[attr-defined]
                    shown = any(
                        c["action"] == "show" and c["stim_id"] == "target"
                        for c in flip.changes  # type: ignore[attr-defined]
                    )
    finally:
        sub.close()
        pub.close()
        ctx.term()
