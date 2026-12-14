"""Tests for DisplayProcess import safety, subclass checks, and command handling."""

from __future__ import annotations

import ctypes
import ctypes.util
import math
import multiprocessing
import os
import time
import unittest.mock
from typing import Any
from unittest.mock import MagicMock, patch

import msgpack
import zmq

from hapticore.core.config import DisplayConfig, ZMQConfig
from hapticore.core.messages import TOPIC_DISPLAY
from hapticore.core.messaging import drain_sub_messages, make_ipc_address
from hapticore.display.process import DisplayProcess
from hapticore.display.scene_manager import SceneManager


class TestImportSafety:
    """Verify that importing the display package does not require PsychoPy."""

    def test_import_display_package(self) -> None:
        """import hapticore.display succeeds without PsychoPy installed."""
        import hapticore.display  # noqa: F401

    def test_import_display_client(self) -> None:
        import hapticore.display.client  # noqa: F401

    def test_import_display_process(self) -> None:
        import hapticore.display.process  # noqa: F401


class TestDisplayProcessSubclass:
    """Verify DisplayProcess is a multiprocessing.Process subclass."""

    def test_is_process_subclass(self) -> None:
        from hapticore.display.process import DisplayProcess

        assert issubclass(DisplayProcess, multiprocessing.Process)

    def test_instantiation(self) -> None:
        from hapticore.display.process import DisplayProcess

        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=ZMQConfig(),
            headless=True,
        )
        assert proc.name == "DisplayProcess"
        assert proc.daemon is True


class TestRequestShutdown:
    """Verify request_shutdown sets the internal event."""

    def test_sets_shutdown_event(self) -> None:
        from hapticore.display.process import DisplayProcess

        proc = DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=ZMQConfig(),
        )
        assert not proc._shutdown.is_set()
        proc.request_shutdown()
        assert proc._shutdown.is_set()


class TestDrainMessages:
    """Verify drain_sub_messages returns all pending messages without blocking."""

    def test_empty_socket_returns_empty_list(self) -> None:
        addr = make_ipc_address("drain")
        ctx = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.LINGER, 0)
        pub.bind(addr)

        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        sub.connect(addr)
        sub.subscribe(TOPIC_DISPLAY)
        time.sleep(0.1)

        result = drain_sub_messages(sub)
        assert result == []

        sub.close()
        pub.close()
        ctx.term()

    def test_drains_all_pending_messages(self) -> None:
        addr = make_ipc_address("drain")
        ctx = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.LINGER, 0)
        pub.bind(addr)

        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        sub.connect(addr)
        sub.subscribe(TOPIC_DISPLAY)
        time.sleep(0.1)

        # Publish 3 messages
        for i in range(3):
            payload = msgpack.packb({"action": "clear", "index": i}, use_bin_type=True)
            pub.send_multipart([TOPIC_DISPLAY, payload])

        time.sleep(0.05)

        result = drain_sub_messages(sub)
        assert len(result) == 3
        assert result[0]["index"] == 0
        assert result[1]["index"] == 1
        assert result[2]["index"] == 2

        # Socket should be empty now
        result2 = drain_sub_messages(sub)
        assert result2 == []

        sub.close()
        pub.close()
        ctx.term()

    def test_skips_malformed_messages(self) -> None:
        addr = make_ipc_address("drain")
        ctx = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.setsockopt(zmq.LINGER, 0)
        pub.bind(addr)

        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.LINGER, 0)
        sub.connect(addr)
        sub.subscribe(TOPIC_DISPLAY)
        time.sleep(0.1)

        # Send a valid message, then a malformed one, then another valid one
        pub.send_multipart([TOPIC_DISPLAY, msgpack.packb({"index": 0}, use_bin_type=True)])
        pub.send_multipart([TOPIC_DISPLAY, b"not valid msgpack \xff\xfe"])
        pub.send_multipart([TOPIC_DISPLAY, msgpack.packb({"index": 2}, use_bin_type=True)])
        time.sleep(0.05)

        result = drain_sub_messages(sub)
        assert len(result) == 2
        assert result[0]["index"] == 0
        assert result[1]["index"] == 2

        sub.close()
        pub.close()
        ctx.term()


class TestPhotodiodeInFrameLoop:
    """Verify _handle_display_command reports the changes each command applied.

    The frame loop toggles the photodiode and publishes a DisplayFlip for
    any frame where a command returned a (non-None) list of changes.
    """

    def _make_proc(self) -> DisplayProcess:
        return DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=ZMQConfig(),
            headless=True,
        )

    def test_show_reports_stim_id(self) -> None:
        proc = self._make_proc()
        cmd = {"action": "show", "stim_id": "target", "params": {"type": "circle"}}
        result = proc._handle_display_command(MagicMock(), cmd)
        assert result == [{"action": "show", "stim_id": "target"}]

    def test_hide_reports_stim_id(self) -> None:
        proc = self._make_proc()
        cmd = {"action": "hide", "stim_id": "target"}
        result = proc._handle_display_command(MagicMock(), cmd)
        assert result == [{"action": "hide", "stim_id": "target"}]

    def test_clear_reports_none_stim_id(self) -> None:
        proc = self._make_proc()
        result = proc._handle_display_command(MagicMock(), {"action": "clear"})
        assert result == [{"action": "clear", "stim_id": None}]

    def test_update_scene_reports_one_entry_per_key(self) -> None:
        proc = self._make_proc()
        cmd = {
            "action": "update_scene",
            "params": {"__cursor": {"visible": True}, "a": {}, "b": {}},
        }
        result = proc._handle_display_command(MagicMock(), cmd)
        assert result == [
            {"action": "update", "stim_id": "__cursor"},
            {"action": "update", "stim_id": "a"},
            {"action": "update", "stim_id": "b"},
        ]

    def test_raising_or_unknown_command_reports_none(self) -> None:
        proc = self._make_proc()
        scene = MagicMock()
        scene.hide.side_effect = RuntimeError("boom")
        assert proc._handle_display_command(
            scene, {"action": "hide", "stim_id": "x"},
        ) is None
        assert proc._handle_display_command(scene, {"action": "bogus"}) is None


class TestUpdateFromFieldState:
    """Verify update_from_field_state dispatches based on active_field."""

    def _make_scene(self) -> SceneManager:
        win = MagicMock()
        return SceneManager(win, DisplayConfig())

    def test_cart_pendulum_calls_update_cart_pendulum(self) -> None:
        scene = self._make_scene()
        state = {
            "active_field": "cart_pendulum",
            "field_state": {"cup_x": 0.0, "ball_x": 0.02, "ball_y": 0.1},
        }
        with unittest.mock.patch.object(scene, "_update_cart_pendulum") as mock_cp:
            scene.update_from_field_state(state)
            mock_cp.assert_called_once_with(state["field_state"])

    def test_physics_world_calls_update_physics_bodies(self) -> None:
        scene = self._make_scene()
        state = {
            "active_field": "physics_world",
            "field_state": {"bodies": {"puck": {"position": [0, 0], "angle": 0.0}}},
        }
        with unittest.mock.patch.object(scene, "_update_physics_bodies") as mock_pb:
            scene.update_from_field_state(state)
            mock_pb.assert_called_once_with(state["field_state"])

    def test_null_field_calls_neither(self) -> None:
        scene = self._make_scene()
        state = {"active_field": "null", "field_state": {}}
        with (
            unittest.mock.patch.object(scene, "_update_cart_pendulum") as mock_cp,
            unittest.mock.patch.object(scene, "_update_physics_bodies") as mock_pb,
        ):
            scene.update_from_field_state(state)
            mock_cp.assert_not_called()
            mock_pb.assert_not_called()

    def test_spring_damper_field_calls_neither(self) -> None:
        scene = self._make_scene()
        state = {"active_field": "spring_damper", "field_state": {}}
        with (
            unittest.mock.patch.object(scene, "_update_cart_pendulum") as mock_cp,
            unittest.mock.patch.object(scene, "_update_physics_bodies") as mock_pb,
        ):
            scene.update_from_field_state(state)
            mock_cp.assert_not_called()
            mock_pb.assert_not_called()

    def test_composite_with_cart_pendulum_child(self) -> None:
        """Composite field dispatches to _update_cart_pendulum for cup_x child."""
        scene = self._make_scene()
        cp_child = {"cup_x": 0.01, "ball_x": 0.02, "ball_y": 0.05, "spilled": False}
        state = {
            "active_field": "composite",
            "field_state": {
                "children": [
                    cp_child,
                    {"in_bounds": True},  # channel child
                ],
            },
        }
        with unittest.mock.patch.object(scene, "_update_cart_pendulum") as mock_cp:
            scene.update_from_field_state(state)
            mock_cp.assert_called_once_with(cp_child)

    def test_composite_with_physics_world_child(self) -> None:
        """Composite field dispatches to _update_physics_bodies for bodies child."""
        scene = self._make_scene()
        pw_child = {"bodies": {"puck": {"position": [0, 0], "angle": 0.0}}}
        state = {
            "active_field": "composite",
            "field_state": {
                "children": [
                    pw_child,
                    {"in_bounds": True},
                ],
            },
        }
        with unittest.mock.patch.object(scene, "_update_physics_bodies") as mock_pb:
            scene.update_from_field_state(state)
            mock_pb.assert_called_once_with(pw_child)

    def test_composite_with_no_visual_children(self) -> None:
        """Composite with only channel/spring_damper children calls neither renderer."""
        scene = self._make_scene()
        state = {
            "active_field": "composite",
            "field_state": {
                "children": [
                    {"in_bounds": True},  # channel
                    {},                    # spring_damper (empty pack_state)
                ],
            },
        }
        with (
            unittest.mock.patch.object(scene, "_update_cart_pendulum") as mock_cp,
            unittest.mock.patch.object(scene, "_update_physics_bodies") as mock_pb,
        ):
            scene.update_from_field_state(state)
            mock_cp.assert_not_called()
            mock_pb.assert_not_called()

    def test_composite_with_empty_children(self) -> None:
        """Composite with empty children list calls neither renderer."""
        scene = self._make_scene()
        state = {
            "active_field": "composite",
            "field_state": {"children": []},
        }
        with (
            unittest.mock.patch.object(scene, "_update_cart_pendulum") as mock_cp,
            unittest.mock.patch.object(scene, "_update_physics_bodies") as mock_pb,
        ):
            scene.update_from_field_state(state)
            mock_cp.assert_not_called()
            mock_pb.assert_not_called()


class TestUpdatePhysicsBodies:
    """Verify _update_physics_bodies passes meters to self.update() correctly."""

    def _make_scene(
        self, display_scale: float = 1.0, offset: list[float] | None = None,
    ) -> SceneManager:
        win = MagicMock()
        return SceneManager(
            win,
            DisplayConfig(
                display_scale=display_scale,
                display_offset=offset or [0.0, 0.0],
            ),
        )

    def test_updates_position_and_orientation(self) -> None:
        # _update_physics_bodies calls self.update() with meters-space values;
        # self.update() handles the conversion internally.
        scene = self._make_scene(display_scale=1.0, offset=[0.01, 0.02])

        field_state = {
            "bodies": {
                "puck": {"position": [0.05, 0.1], "angle": 1.5708},
            },
        }
        with (
            patch.object(scene, "has_stimulus", return_value=True),
            patch.object(scene, "update") as mock_update,
        ):
            scene._update_physics_bodies(field_state)

            mock_update.assert_called_once_with(
                "__body_puck",
                {
                    "position": [0.05, 0.1],
                    "orientation": 1.5708 * (180.0 / math.pi),
                },
            )

    def test_skips_bodies_not_in_scene(self) -> None:
        scene = self._make_scene()
        field_state = {
            "bodies": {
                "puck": {"position": [0.05, 0.1], "angle": 0.0},
            },
        }
        with patch.object(scene, "update") as mock_update:
            scene._update_physics_bodies(field_state)
            mock_update.assert_not_called()

    def test_handles_multiple_bodies(self) -> None:
        scene = self._make_scene(display_scale=1.0, offset=[0.0, 0.0])
        field_state = {
            "bodies": {
                "puck": {"position": [0.01, 0.02], "angle": 0.0},
                "striker": {"position": [0.03, 0.04], "angle": 0.5},
            },
        }
        with (
            patch.object(scene, "has_stimulus", return_value=True),
            patch.object(scene, "update") as mock_update,
        ):
            scene._update_physics_bodies(field_state)
            assert mock_update.call_count == 2


class TestUpdateCartPendulum:
    """Verify _update_cart_pendulum passes meters to self.update() correctly."""

    def _make_scene(
        self, display_scale: float = 1.0, offset: list[float] | None = None,
    ) -> SceneManager:
        win = MagicMock()
        return SceneManager(
            win,
            DisplayConfig(
                display_scale=display_scale,
                display_offset=offset or [0.0, 0.0],
            ),
        )

    def _make_field_state(
        self,
        *,
        cup_x: float = 0.0,
        ball_x: float = 0.02,
        ball_y: float = 0.1,
        spilled: bool = False,
    ) -> dict[str, Any]:
        return {
            "cup_x": cup_x,
            "ball_x": ball_x,
            "ball_y": ball_y,
            "phi": 0.2,
            "phi_dot": 0.0,
            "spilled": spilled,
        }

    def test_no_creation_when_stimuli_missing(self) -> None:
        """When stimuli don't exist, renderer does nothing (no creation)."""
        scene = self._make_scene()

        fs = self._make_field_state()
        with patch.object(scene, "update") as mock_update:
            scene._update_cart_pendulum(fs)
            # No stimuli should be updated via update() (has_stimulus returns False)
            mock_update.assert_not_called()

    def test_updates_existing_stimuli_on_subsequent_calls(self) -> None:
        """Subsequent calls should update __cup and __ball via self.update()."""
        scene = self._make_scene()

        fs = self._make_field_state(cup_x=0.03, ball_x=0.05, ball_y=0.08)
        with (
            patch.object(scene, "has_stimulus", return_value=True),
            patch.object(scene, "update") as mock_update,
        ):
            scene._update_cart_pendulum(fs)

            # Cup and ball should be updated (not created)
            update_calls = {call.args[0]: call.args[1] for call in mock_update.call_args_list}
            assert "__cup" in update_calls
            assert "__ball" in update_calls

    def test_positions_passed_as_meters(self) -> None:
        """Positions from field_state (meters) are passed unchanged to self.update().

        self.update() applies the scale + offset conversion internally.
        """
        scene = self._make_scene(display_scale=1.0, offset=[0.05, 0.1])

        # ball_y=0.08 m is non-negative (L*(1-cos(phi)) convention)
        fs = self._make_field_state(cup_x=0.03, ball_x=0.05, ball_y=0.08)
        with (
            patch.object(scene, "has_stimulus", return_value=True),
            patch.object(scene, "update") as mock_update,
        ):
            scene._update_cart_pendulum(fs)

        update_calls = {call.args[0]: call.args[1] for call in mock_update.call_args_list}
        # _update_cart_pendulum passes meters values; cup_y is 0.0 (on the x-axis)
        assert update_calls["__cup"]["position"] == [0.03, 0.0]
        assert update_calls["__ball"]["position"] == [0.05, 0.08]

    def test_renderer_does_not_change_ball_color(self) -> None:
        """Renderer only updates position — ball color is managed by task controller.

        CartPendulumVisuals.set_ball_color()/reset_ball_color() are the public
        helpers for changing ball color, avoiding a race with the continuous
        renderer.
        """
        scene = self._make_scene()

        # Even with spilled=True, the renderer must not set ball color
        fs = self._make_field_state(spilled=True)
        with (
            patch.object(scene, "has_stimulus", return_value=True),
            patch.object(scene, "update") as mock_update,
        ):
            scene._update_cart_pendulum(fs)

        update_calls = {call.args[0]: call.args[1] for call in mock_update.call_args_list}
        assert "color" not in update_calls.get("__ball", {})


class TestEffectiveScale:
    """Verify effective_scale property combines display_scale with _METERS_TO_CM."""

    def _make_scene(self, display_scale: float = 1.0) -> SceneManager:
        win = MagicMock()
        return SceneManager(win, DisplayConfig(display_scale=display_scale))

    def test_default_scale(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0)
        assert scene.effective_scale == 1.0 * _METERS_TO_CM

    def test_custom_scale(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=2.0)
        assert scene.effective_scale == 2.0 * _METERS_TO_CM


class TestEffectiveOffsetCm:
    """Verify effective_offset_cm property converts meters offset to cm."""

    def _make_scene(
        self, display_scale: float = 1.0, offset: list[float] | None = None,
    ) -> SceneManager:
        win = MagicMock()
        return SceneManager(
            win,
            DisplayConfig(
                display_scale=display_scale,
                display_offset=offset or [0.0, 0.0],
            ),
        )

    def test_zero_offset(self) -> None:
        scene = self._make_scene(offset=[0.0, 0.0])
        assert scene.effective_offset_cm == [0.0, 0.0]

    def test_nonzero_offset(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0, offset=[0.05, -0.03])
        eff = 1.0 * _METERS_TO_CM
        assert scene.effective_offset_cm == [0.05 * eff, -0.03 * eff]


class TestConvertSpatialParams:
    """Verify _convert_spatial_params converts meters → cm for spatial keys."""

    def _make_scene(
        self, display_scale: float = 1.0, offset: list[float] | None = None,
    ) -> SceneManager:
        win = MagicMock()
        return SceneManager(
            win,
            DisplayConfig(
                display_scale=display_scale,
                display_offset=offset or [0.0, 0.0],
            ),
        )

    def test_position_converted(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0, offset=[0.01, 0.02])
        eff = 1.0 * _METERS_TO_CM
        result = scene._convert_spatial_params({"position": [0.05, 0.1]})
        assert result["position"] == [0.05 * eff + 0.01 * eff, 0.1 * eff + 0.02 * eff]

    def test_radius_converted(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0)
        eff = 1.0 * _METERS_TO_CM
        result = scene._convert_spatial_params({"radius": 0.015})
        assert result["radius"] == 0.015 * eff

    def test_vertices_converted(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0, offset=[0.01, 0.0])
        eff = 1.0 * _METERS_TO_CM
        verts = [[-0.01, 0.0], [0.01, 0.0], [0.0, 0.02]]
        result = scene._convert_spatial_params({"vertices": verts})
        expected = [
            [-0.01 * eff, 0.0],
            [0.01 * eff, 0.0],
            [0.0 * eff, 0.02 * eff],
        ]
        assert result["vertices"] == expected

    def test_nonspatial_passes_through(self) -> None:
        scene = self._make_scene()
        result = scene._convert_spatial_params({
            "color": [1.0, 0.0, 0.0],
            "opacity": 0.5,
            "type": "circle",
        })
        assert result == {"color": [1.0, 0.0, 0.0], "opacity": 0.5, "type": "circle"}

    def test_mixed_params(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0)
        eff = 1.0 * _METERS_TO_CM
        result = scene._convert_spatial_params({
            "type": "circle",
            "position": [0.05, 0.0],
            "radius": 0.01,
            "color": [1.0, 1.0, 0.0],
        })
        assert result["type"] == "circle"
        assert result["position"] == [0.05 * eff, 0.0]
        assert result["radius"] == 0.01 * eff
        assert result["color"] == [1.0, 1.0, 0.0]

    def test_start_end_converted(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=1.0)
        eff = 1.0 * _METERS_TO_CM
        result = scene._convert_spatial_params({
            "start": [0.0, 0.0],
            "end": [0.1, 0.05],
        })
        assert result["start"] == [0.0, 0.0]
        assert result["end"] == [0.1 * eff, 0.05 * eff]

    def test_width_height_converted(self) -> None:
        from hapticore.display.scene_manager import _METERS_TO_CM

        scene = self._make_scene(display_scale=2.0)
        eff = 2.0 * _METERS_TO_CM
        result = scene._convert_spatial_params({"width": 0.02, "height": 0.01})
        assert result["width"] == 0.02 * eff
        assert result["height"] == 0.01 * eff


class TestHandleDisplayCommandConversion:
    """Verify _handle_display_command passes meters-space params to SceneManager."""

    def _make_proc(self) -> DisplayProcess:
        return DisplayProcess(
            display_config=DisplayConfig(),  # display_scale=1.0
            zmq_config=ZMQConfig(),
            headless=True,
        )

    def test_show_passes_meters_to_scene(self) -> None:
        """'show' passes meters-space params directly to scene.show() unchanged."""
        proc = self._make_proc()
        scene = MagicMock()
        cmd = {
            "action": "show",
            "stim_id": "target",
            "params": {"type": "circle", "radius": 0.015, "position": [0.08, 0.0]},
        }
        proc._handle_display_command(scene, cmd)

        args = scene.show.call_args
        # DisplayProcess passes meters directly; SceneManager converts internally
        assert args[0][1]["radius"] == 0.015
        assert args[0][1]["position"] == [0.08, 0.0]
        assert args[0][1]["type"] == "circle"

    def test_update_scene_passes_meters_to_scene(self) -> None:
        """'update_scene' passes meters-space params directly to scene.update()."""
        proc = self._make_proc()
        scene = MagicMock()
        cmd = {
            "action": "update_scene",
            "params": {
                "target": {"position": [0.05, 0.1]},
            },
        }
        proc._handle_display_command(scene, cmd)

        args = scene.update.call_args
        # Meters are passed through unchanged; conversion is inside SceneManager
        assert args[0][1]["position"] == [0.05, 0.1]

    def test_update_scene_cursor_visibility(self) -> None:
        """update_scene with __cursor key calls set_cursor_visible."""
        proc = self._make_proc()
        scene = MagicMock()
        cmd = {
            "action": "update_scene",
            "params": {"__cursor": {"visible": False}},
        }
        proc._handle_display_command(scene, cmd)
        scene.set_cursor_visible.assert_called_once_with(False)

    def test_update_scene_cursor_visibility_with_other_params(self) -> None:
        """__cursor is handled and other stimulus updates still process."""
        proc = self._make_proc()
        scene = MagicMock()
        cmd = {
            "action": "update_scene",
            "params": {
                "__cursor": {"visible": True},
                "target": {"position": [0.05, 0.0]},
            },
        }
        proc._handle_display_command(scene, cmd)
        scene.set_cursor_visible.assert_called_once_with(True)
        scene.update.assert_called_once()
        args = scene.update.call_args
        assert args[0][0] == "target"
        assert args[0][1]["position"] == [0.05, 0.0]  # meters, no conversion here


class TestCreateWindowKwargs:
    """Verify _create_window passes correct kwargs to visual.Window."""

    def _make_visual_mock(self) -> MagicMock:
        """Return a MagicMock that records Window constructor calls."""
        visual = MagicMock()
        visual.Window.return_value = MagicMock()
        return visual

    def _make_proc(self, **display_kwargs: Any) -> DisplayProcess:
        return DisplayProcess(
            display_config=DisplayConfig(**display_kwargs),
            zmq_config=ZMQConfig(),
            headless=True,
        )

    def _get_window_kwargs(self, visual: MagicMock) -> dict[str, Any]:
        _, kwargs = visual.Window.call_args
        return kwargs

    def _call_create_window(
        self, proc: DisplayProcess, visual: MagicMock,
    ) -> dict[str, Any]:
        """Call _create_window with mocked psychopy.monitors; return Window kwargs."""
        sys_modules_patch = {
            "psychopy": MagicMock(),
        }
        with unittest.mock.patch.dict("sys.modules", sys_modules_patch):
            proc._create_window(visual)
        return self._get_window_kwargs(visual)

    def test_default_config_screen_zero_viewscale_none(self) -> None:
        """Default config → screen=0, viewScale=None."""
        proc = self._make_proc()
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["screen"] == 0
        assert kwargs["viewScale"] is None

    def test_screen_1_passed_through(self) -> None:
        """screen=1 is passed verbatim to visual.Window."""
        proc = self._make_proc(screen=1)
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["screen"] == 1

    def test_always_fullscr_false(self) -> None:
        """fullscr=False is always passed to visual.Window."""
        proc = self._make_proc()
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["fullscr"] is False

    def test_always_allow_gui_false(self) -> None:
        """allowGUI=False is always passed to visual.Window."""
        proc = self._make_proc()
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["allowGUI"] is False

    def test_mirror_horizontal_only(self) -> None:
        """mirror_horizontal=True → viewScale=[-1.0, 1.0]."""
        proc = self._make_proc(mirror_horizontal=True)
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["viewScale"] == [-1.0, 1.0]

    def test_mirror_vertical_only(self) -> None:
        """mirror_vertical=True → viewScale=[1.0, -1.0]."""
        proc = self._make_proc(mirror_vertical=True)
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["viewScale"] == [1.0, -1.0]

    def test_both_mirrors(self) -> None:
        """Both mirror flags → viewScale=[-1.0, -1.0]."""
        proc = self._make_proc(mirror_horizontal=True, mirror_vertical=True)
        visual = self._make_visual_mock()
        kwargs = self._call_create_window(proc, visual)
        assert kwargs["viewScale"] == [-1.0, -1.0]


class TestShadowWindowEnv:
    """Verify DisplayProcess.run() manages PYGLET_SHADOW_WINDOW correctly."""

    def _make_proc(self) -> DisplayProcess:
        return DisplayProcess(
            display_config=DisplayConfig(),
            zmq_config=ZMQConfig(),
            headless=True,
        )

    def _run_proc(self, proc: DisplayProcess) -> None:
        with unittest.mock.patch.dict(
            "sys.modules",
            {
                "psychopy": MagicMock(),
                "psychopy.visual": MagicMock(),
                "psychopy.monitors": MagicMock(),
                "hapticore.display.photodiode": MagicMock(),
                "hapticore.display.scene_manager": MagicMock(),
            },
        ), unittest.mock.patch("hapticore.display.process.start_parent_watchdog"):
            with unittest.mock.patch.object(
                proc, "_frame_loop", side_effect=KeyboardInterrupt
            ):
                with unittest.mock.patch.object(
                    proc, "_create_window", return_value=MagicMock()
                ):
                    with unittest.mock.patch(
                        "hapticore.display.process.restore_pointer_focus"
                    ):
                        try:
                            proc.run()
                        except KeyboardInterrupt:
                            pass

    def test_shadow_window_disabled_on_linux(self) -> None:
        """run() sets PYGLET_SHADOW_WINDOW=0 on Linux."""
        proc = self._make_proc()
        original_shadow = os.environ.get("PYGLET_SHADOW_WINDOW")
        try:
            with unittest.mock.patch("sys.platform", "linux"):
                self._run_proc(proc)
            assert os.environ.get("PYGLET_SHADOW_WINDOW") == "0"
        finally:
            if original_shadow is None:
                os.environ.pop("PYGLET_SHADOW_WINDOW", None)
            else:
                os.environ["PYGLET_SHADOW_WINDOW"] = original_shadow

    def test_shadow_window_not_set_on_darwin(self) -> None:
        """run() does not modify PYGLET_SHADOW_WINDOW on non-Linux platforms."""
        proc = self._make_proc()
        original_shadow = os.environ.get("PYGLET_SHADOW_WINDOW")
        try:
            with unittest.mock.patch("sys.platform", "darwin"):
                self._run_proc(proc)
            assert os.environ.get("PYGLET_SHADOW_WINDOW") == original_shadow
        finally:
            if original_shadow is None:
                os.environ.pop("PYGLET_SHADOW_WINDOW", None)
            else:
                os.environ["PYGLET_SHADOW_WINDOW"] = original_shadow


class TestRestorePointerFocus:
    """Verify restore_pointer_focus() from display._x11 is safe in all environments."""

    def test_restore_pointer_focus_does_not_crash(self) -> None:
        """restore_pointer_focus() raises no exception on Linux without a display."""
        from hapticore.display._x11 import restore_pointer_focus
        with unittest.mock.patch("sys.platform", "linux"):
            restore_pointer_focus()  # must not raise

    def test_restore_pointer_focus_no_op_on_non_linux(self) -> None:
        """restore_pointer_focus() is a no-op on non-Linux platforms."""
        from hapticore.display._x11 import restore_pointer_focus
        with unittest.mock.patch("sys.platform", "darwin"):
            with unittest.mock.patch.object(
                ctypes.util, "find_library"
            ) as mock_find:
                restore_pointer_focus()
                mock_find.assert_not_called()

    def test_restore_pointer_focus_x11_sequence(self) -> None:
        """restore_pointer_focus() calls XOpenDisplay → XSetInputFocus → XFlush → XCloseDisplay."""
        from hapticore.display._x11 import restore_pointer_focus

        mock_x11 = MagicMock()
        mock_display = MagicMock()
        mock_x11.XOpenDisplay.return_value = mock_display

        with unittest.mock.patch("sys.platform", "linux"):
            with unittest.mock.patch.object(
                ctypes.util, "find_library", return_value="libX11.so.6"
            ):
                with unittest.mock.patch.object(
                    ctypes.cdll, "LoadLibrary", return_value=mock_x11
                ):
                    restore_pointer_focus()

        mock_x11.XOpenDisplay.assert_called_once_with(None)
        mock_x11.XSetInputFocus.assert_called_once()
        mock_x11.XFlush.assert_called_once_with(mock_display)
        mock_x11.XCloseDisplay.assert_called_once_with(mock_display)
