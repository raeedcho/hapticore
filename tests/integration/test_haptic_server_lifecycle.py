"""Integration tests for the haptic server probe-then-attach lifecycle.

These tests actually spawn the dev-mock haptic_server binary (if built),
exercise the factory, and verify clean lifecycle management.

Skipped automatically if the dev-mock binary is not built. Build with::

    pixi run mock-cpp          # builds dev-mock preset
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from hapticore.core.config import DhdConfig, HapticConfig, ZMQConfig
from hapticore.core.messages import Command
from hapticore.core.messaging import make_ipc_address
from hapticore.haptic import (
    HapticClient,
    _spawn_haptic_server,
    _wait_for_server_ready,
    make_haptic_interface,
)

# Locate the haptic_server binary: prefer dev-mock (local dev), fall back to
# ci preset (used in the test-cross-language CI job).
_REPO_ROOT = Path(__file__).parent.parent.parent
_DEV_MOCK_BINARY = _REPO_ROOT / "cpp" / "haptic_server" / "build" / "dev-mock" / "haptic_server"
_CI_BINARY = _REPO_ROOT / "cpp" / "haptic_server" / "build" / "ci" / "haptic_server"
_SERVER_BINARY: Path | None = next(
    (p for p in (_DEV_MOCK_BINARY, _CI_BINARY) if p.exists()),
    None,
)

pytestmark = pytest.mark.skipif(
    _SERVER_BINARY is None,
    reason=f"haptic_server binary not found at {_DEV_MOCK_BINARY} or {_CI_BINARY}. "
           "Build with `pixi run mock-cpp` (dev-mock) or `cmake --preset ci` (ci).",
)


def _make_cfg(binary: Path, timeout_s: float = 5.0) -> HapticConfig:
    return HapticConfig(
        backend="dhd",
        dhd=DhdConfig(
            server_binary=binary,
            startup_timeout_s=timeout_s,
        ),
    )


def _make_zmq_cfg() -> ZMQConfig:
    return ZMQConfig(
        haptic_state_address=make_ipc_address("intg_haptic_state"),
        haptic_command_address=make_ipc_address("intg_haptic_cmd"),
    )


class TestHapticServerLifecycle:
    """Factory spawns the server, exercises it, cleans up."""

    def test_factory_spawns_server_and_terminates_on_exit(self) -> None:
        """auto_start=True: factory spawns server, connects, then kills it on exit."""
        assert _SERVER_BINARY is not None  # guaranteed by pytestmark
        cfg = _make_cfg(_SERVER_BINARY)
        zmq_cfg = _make_zmq_cfg()

        # Capture the spawned Popen object so we can verify it's dead after exit.
        spawned_procs: list[subprocess.Popen[bytes]] = []
        real_spawn = _spawn_haptic_server

        def _recording_spawn(
            dhd_cfg: DhdConfig, z_cfg: ZMQConfig, *, log_dir: Path | None = None,
        ) -> subprocess.Popen[bytes]:
            proc = real_spawn(dhd_cfg, z_cfg, log_dir=log_dir)
            spawned_procs.append(proc)
            return proc

        with patch("hapticore.haptic._spawn_haptic_server", side_effect=_recording_spawn):
            with make_haptic_interface(cfg, zmq_cfg) as haptic:
                assert isinstance(haptic, HapticClient)
                assert haptic._connected

                # Wait for the slow-joiner window to pass.
                deadline = time.monotonic() + 3.0
                state = None
                while time.monotonic() < deadline:
                    state = haptic.get_latest_state()
                    if state is not None:
                        break
                    time.sleep(0.05)
                assert state is not None, "Did not receive a state from the mock server"

        # After the `with` block the spawned process must be dead.
        assert len(spawned_procs) == 1
        proc = spawned_procs[0]
        # Give the OS a moment to reap (use deadline-based loop for consistency).
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            time.sleep(0.1)
        assert proc.poll() is not None, "Spawned server process is still alive after factory exit"

    def test_factory_captures_server_output_in_log(self, tmp_path: Path) -> None:
        """With log_dir, the real mock server's stdout lands in haptic_server.log."""
        assert _SERVER_BINARY is not None  # guaranteed by pytestmark
        cfg = _make_cfg(_SERVER_BINARY)
        zmq_cfg = _make_zmq_cfg()
        log_dir = tmp_path / "logs"
        with make_haptic_interface(cfg, zmq_cfg, log_dir=log_dir) as haptic:
            assert isinstance(haptic, HapticClient)
            # Must appear while the server is still running: proves the
            # server line-buffers stdout rather than flushing only on exit.
            log_path = log_dir / "haptic_server.log"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if log_path.exists() and "Haptic server running." in log_path.read_text():
                    break
                time.sleep(0.05)
            assert "Haptic server running." in log_path.read_text()
        text = (log_dir / "haptic_server.log").read_text()
        assert "Haptic server stopped." in text

    def test_factory_attaches_and_leaves_manual_server_running(self) -> None:
        """If a server is already running, factory attaches and leaves it alive on exit."""
        assert _SERVER_BINARY is not None  # guaranteed by pytestmark
        cfg = _make_cfg(_SERVER_BINARY)
        zmq_cfg = _make_zmq_cfg()

        # Launch the server manually (outside the factory).
        manual_proc = subprocess.Popen(
            [
                str(_SERVER_BINARY),
                "--pub-address", zmq_cfg.haptic_state_address,
                "--cmd-address", zmq_cfg.haptic_command_address,
            ]
        )
        try:
            # Wait for it to come up.
            _wait_for_server_ready(zmq_cfg.haptic_state_address, timeout_s=5.0)

            # Factory must attach (not spawn) and leave the server running.
            with make_haptic_interface(cfg, zmq_cfg) as haptic:
                assert isinstance(haptic, HapticClient)
                assert haptic._connected

            # The manually-launched server must still be alive.
            assert manual_proc.poll() is None, (
                "Factory killed the manually-launched server — it should only "
                "kill what it spawned."
            )
        finally:
            if manual_proc.poll() is None:
                manual_proc.terminate()
                manual_proc.wait(timeout=5.0)


class TestNonFiniteFieldParams:
    """The server must reject NaN field params and stay usable afterwards."""

    def test_nan_stiffness_rejected_then_valid_field_accepted(self) -> None:
        assert _SERVER_BINARY is not None  # guaranteed by pytestmark
        cfg = _make_cfg(_SERVER_BINARY)
        zmq_cfg = _make_zmq_cfg()

        with make_haptic_interface(cfg, zmq_cfg) as haptic:
            assert isinstance(haptic, HapticClient)

            bad = haptic.send_command(Command(
                command_id="nan-1",
                method="set_force_field",
                params={
                    "type": "spring_damper",
                    "params": {"stiffness": float("nan"), "damping": 1.0},
                },
            ))
            assert not bad.success

            good = haptic.send_command(Command(
                command_id="valid-1",
                method="set_force_field",
                params={
                    "type": "spring_damper",
                    "params": {"stiffness": 100.0, "damping": 1.0},
                },
            ))
            assert good.success, good.error


class TestNonFiniteCliArgs:
    """Numeric CLI flags must reject NaN and infinity at startup."""

    @pytest.mark.parametrize("value", ["nan", "inf"])
    @pytest.mark.parametrize("flag", ["--force-limit", "--pub-rate", "--effector-mass"])
    def test_non_finite_flag_exits_nonzero(self, flag: str, value: str) -> None:
        assert _SERVER_BINARY is not None  # guaranteed by pytestmark
        result = subprocess.run(
            [str(_SERVER_BINARY), flag, value],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        assert result.returncode != 0
        assert flag in result.stderr


class TestHapticStreamRoundTrip:
    """The real server's stream, logged by a real DataLoggerProcess, reads back."""

    def test_composite_stream_reads_into_a_frame(self, tmp_path: Path) -> None:
        import multiprocessing

        import numpy as np
        import zmq

        from hapticore.core.config import ZMQConfig
        from hapticore.core.messages import (
            TOPIC_EVENT,
            TOPIC_SESSION,
            SessionControl,
            TrialEvent,
            serialize,
        )
        from hapticore.core.messaging import EventPublisher
        from hapticore.datalog import DataLoggerProcess
        from hapticore.io import read_haptic

        assert _SERVER_BINARY is not None  # guaranteed by pytestmark
        cfg = _make_cfg(_SERVER_BINARY)
        base = _make_zmq_cfg()
        zmq_cfg = ZMQConfig(
            haptic_state_address=base.haptic_state_address,
            haptic_command_address=base.haptic_command_address,
            event_pub_address=make_ipc_address("intg_haptic_events"),
        )
        (tmp_path / "behavior").mkdir()
        ready = multiprocessing.Event()
        ctx = zmq.Context()
        control = EventPublisher(ctx, zmq_cfg.event_pub_address)
        logger = DataLoggerProcess(tmp_path, "s", zmq_cfg, ready_event=ready)
        try:
            with make_haptic_interface(cfg, zmq_cfg) as haptic:
                assert isinstance(haptic, HapticClient)
                logger.start()
                assert ready.wait(10.0), "logger did not become ready"
                # ``ready`` only means the SUB sockets connected. Republish a probe
                # until it is logged, so the subscription is known to have reached
                # the publisher before stop_recording is sent.
                probe = serialize(TrialEvent(
                    timestamp=0.5, event_name="probe", event_code=0,
                    trial_number=0, data={},
                ))
                events_tsv = tmp_path / "behavior" / "s_events.tsv"
                deadline = time.monotonic() + 15.0
                while not (events_tsv.exists() and "probe" in events_tsv.read_text()):
                    assert time.monotonic() < deadline, "logger never received the probe"
                    control.publish(TOPIC_EVENT, probe)
                    time.sleep(0.02)
                # The cup task's shape: a channel background plus a cart-pendulum.
                response = haptic.send_command(Command(
                    command_id="cup-1",
                    method="set_force_field",
                    params={
                        "type": "composite",
                        "params": {"fields": [
                            {"type": "channel", "params": {
                                "axes": [1, 2], "center": [0.0, 0.0, 0.0],
                                "stiffness": 500.0, "damping": 5.0,
                            }},
                            {"type": "cart_pendulum", "params": {
                                "pendulum_length": 0.3, "ball_mass": 0.1, "cup_mass": 0.5,
                                "coupling_stiffness": 500.0, "coupling_damping": 5.0,
                                "angular_damping": 0.01, "spill_threshold": 0.8,
                                "initial_phi": 0.0,
                            }},
                        ]},
                    },
                ))
                assert response.success, response.error
                time.sleep(0.5)
            control.publish(TOPIC_SESSION, serialize(
                SessionControl(timestamp=0.0, action="stop_recording", params={}),
            ))
            logger.join(15.0)
            assert not logger.is_alive()
        finally:
            logger.request_shutdown()
            logger.join(5.0)
            if logger.is_alive():
                logger.terminate()
            control.close()
            ctx.term()

        df = read_haptic(tmp_path / "behavior" / "s_haptic.msgpack")
        assert list(df.columns[:12]) == [
            "timestamp", "sequence", "position_x", "position_y", "position_z",
            "velocity_x", "velocity_y", "velocity_z", "force_x", "force_y", "force_z",
            "active_field",
        ]
        assert len(df) > 10
        assert df["sequence"].dtype == "int64"
        assert (np.diff(df["sequence"].to_numpy()) > 0).all()
        composite = df[df["active_field"] == "composite"]
        assert len(composite) > 0, "no composite samples were logged"
        phi = df["field_state.children.1.phi"]
        assert phi.dtype == "float64"
        assert phi.notna().sum() == len(composite)
        for name in ("phi_dot", "cup_x", "ball_x", "ball_y", "coupling_stretch"):
            assert df[f"field_state.children.1.{name}"].dtype == "float64", name
        assert df["field_state.children.1.spilled"].dtype == "boolean"
        # The stateless channel child adds no column.
        assert not any(c.startswith("field_state.children.0") for c in df.columns)

        self._check_nwb_export(tmp_path)

    @staticmethod
    def _check_nwb_export(tmp_path: Path) -> None:
        """The same stream, wrapped in a minimal session, exports with named field state."""
        import json
        import warnings

        import msgpack
        from nwbinspector import Importance, inspect_nwbfile
        from pynwb import NWBHDF5IO

        from hapticore.io import export_nwb
        from hapticore.io.nwb import descriptions
        from tests.unit.test_nwb_haptic_export import CART, CHANNEL, command, make_session

        raw = (tmp_path / "behavior" / "s_haptic.msgpack").read_bytes()
        unpacker = msgpack.Unpacker(raw=False)
        unpacker.feed(raw)
        samples = list(unpacker)
        first = samples[0]["timestamp"]
        last = samples[-1]["timestamp"]
        # The server swapped the field before it replied, so the command is logged a little
        # after the first composite sample.
        swapped = next(s["timestamp"] for s in samples if s["active_field"] == "composite")
        spec = {"type": "composite", "params": {"fields": [CHANNEL, CART]}}
        (tmp_path / "export").mkdir()
        session = make_session(
            tmp_path / "export",
            [("seg-001", first - 0.5, last + 0.5, raw, [command(swapped + 0.002, spec)])],
            t0=first - 1.0,
        )
        out = tmp_path / "out.nwb"
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            export_nwb(session, out)
        with NWBHDF5IO(str(out), "r") as io:
            nwb = io.read()
            cart = nwb.processing["haptic_fields"]["cart_pendulum"]
            for variable, (unit, text) in descriptions.FIELD_VARIABLES["cart_pendulum"].items():
                assert cart[variable].unit == unit, variable
                assert cart[variable].description == text, variable
            assert cart["spilled"].data.dtype == "uint8"
            composite = [s for s in samples if s["active_field"] == "composite"]
            assert len(cart["phi"].data) == len(composite)
            # Samples before the swap belong to no command: one row, with an empty spec.
            before = [s["active_field"] for s in samples if s["timestamp"] < swapped]
            assert before == [] or set(before) == {"null"}
            periods = nwb.intervals["active_fields"].to_dataframe()
            assert periods["field_type"].tolist() == (["null"] if before else []) + ["composite"]
            assert periods["spec"].tolist()[-1] == json.dumps(spec, separators=(",", ":"))
            assert all(text == "" for text in periods["spec"].tolist()[:-1])
        serious = [
            m for m in inspect_nwbfile(nwbfile_path=str(out))
            if m.importance.value >= Importance.BEST_PRACTICE_VIOLATION.value
            and m.check_function_name != "check_table_values_for_dict"
        ]
        assert serious == []
