"""Unit tests for make_haptic_interface."""

from __future__ import annotations

import multiprocessing
import multiprocessing.queues
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import zmq

from hapticore.core.config import DhdConfig, HapticConfig, ZMQConfig
from hapticore.core.interfaces import HapticInterface
from hapticore.core.messages import TOPIC_STATE
from hapticore.core.messaging import make_ipc_address
from hapticore.haptic import HapticClient, make_haptic_interface
from hapticore.haptic import _haptic_server_alive  # noqa: PLC2701 — testing internal probe directly
from hapticore.haptic.mock import MockHapticInterface
from hapticore.haptic.mouse_bridge import MouseBridge


class TestMakeHapticInterface:
    def test_mock_backend_returns_mock_interface(self) -> None:
        cfg = HapticConfig(backend="mock")
        with make_haptic_interface(cfg, ZMQConfig()) as iface:
            assert isinstance(iface, MockHapticInterface)
            assert isinstance(iface, HapticInterface)

    def test_dhd_backend_returns_connected_haptic_client(self) -> None:
        cfg = HapticConfig(backend="dhd")
        zmq_cfg = ZMQConfig()
        with patch("hapticore.haptic._haptic_server_alive", return_value=True):
            with make_haptic_interface(cfg, zmq_cfg) as iface:
                assert isinstance(iface, HapticClient)
                assert isinstance(iface, HapticInterface)
                assert iface._connected  # noqa: SLF001

    def test_dhd_backend_passes_nested_params_through(self) -> None:
        cfg = HapticConfig(
            backend="dhd",
            dhd=DhdConfig(heartbeat_interval_s=0.1, command_timeout_ms=500),
        )
        with patch("hapticore.haptic._haptic_server_alive", return_value=True):
            with make_haptic_interface(cfg, ZMQConfig()) as iface:
                assert isinstance(iface, HapticClient)
                assert iface._heartbeat_interval_s == 0.1  # noqa: SLF001
                assert iface._command_timeout_ms == 500    # noqa: SLF001

    def test_dhd_backend_uses_zmq_addresses(self) -> None:
        cfg = HapticConfig(backend="dhd")
        zmq_cfg = ZMQConfig(
            haptic_state_address="ipc:///tmp/test_state",
            haptic_command_address="ipc:///tmp/test_cmd",
        )
        with patch("hapticore.haptic._haptic_server_alive", return_value=True):
            with make_haptic_interface(cfg, zmq_cfg) as iface:
                assert isinstance(iface, HapticClient)
                assert iface._state_address == "ipc:///tmp/test_state"       # noqa: SLF001
                assert iface._command_address == "ipc:///tmp/test_cmd"       # noqa: SLF001

    def test_dhd_backend_with_external_context_does_not_own_it(self) -> None:
        cfg = HapticConfig(backend="dhd")
        ctx: zmq.Context[Any] = zmq.Context()
        try:
            with patch("hapticore.haptic._haptic_server_alive", return_value=True):
                with make_haptic_interface(cfg, ZMQConfig(), context=ctx) as iface:
                    assert isinstance(iface, HapticClient)
                    assert not iface._own_context  # noqa: SLF001
                    assert iface._context is ctx   # noqa: SLF001
        finally:
            ctx.term()

    def test_dhd_backend_without_context_owns_its_own(self) -> None:
        cfg = HapticConfig(backend="dhd")
        with patch("hapticore.haptic._haptic_server_alive", return_value=True):
            with make_haptic_interface(cfg, ZMQConfig()) as iface:
                assert isinstance(iface, HapticClient)
                assert iface._own_context  # noqa: SLF001

    def test_dhd_backend_starts_mouse_bridge_when_queue_provided(self) -> None:
        """dhd backend with mouse_input=True and mouse_queue → MouseBridge instantiated and started."""
        cfg = HapticConfig(backend="dhd", dhd=DhdConfig(mouse_input=True))
        zmq_cfg = ZMQConfig()
        queue: multiprocessing.queues.Queue[tuple[float, float]] = (
            multiprocessing.Queue(maxsize=4)
        )
        mock_bridge = MagicMock(spec=MouseBridge)

        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=True),
            patch("hapticore.haptic.MouseBridge", return_value=mock_bridge) as mock_cls,
        ):
            with make_haptic_interface(cfg, zmq_cfg, mouse_queue=queue):
                pass

        mock_cls.assert_called_once()
        call_kwargs = mock_cls.call_args
        assert call_kwargs.kwargs["mouse_queue"] is queue
        mock_bridge.start.assert_called_once()
        mock_bridge.request_stop.assert_called_once()

    def test_dhd_backend_no_bridge_when_mouse_input_false(self) -> None:
        """dhd backend with mouse_queue but mouse_input=False → no MouseBridge."""
        cfg = HapticConfig(backend="dhd", dhd=DhdConfig(mouse_input=False))
        zmq_cfg = ZMQConfig()
        queue: multiprocessing.queues.Queue[tuple[float, float]] = (
            multiprocessing.Queue(maxsize=4)
        )
        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=True),
            patch("hapticore.haptic.MouseBridge") as mock_cls,
        ):
            with make_haptic_interface(cfg, zmq_cfg, mouse_queue=queue):
                pass
        mock_cls.assert_not_called()

    def test_dhd_backend_mouse_input_true_without_queue_raises(self) -> None:
        """dhd backend with mouse_input=True but no queue → ValueError."""
        cfg = HapticConfig(backend="dhd", dhd=DhdConfig(mouse_input=True))
        zmq_cfg = ZMQConfig()
        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=True),
            pytest.raises(ValueError, match="mouse_queue"),
        ):
            with make_haptic_interface(cfg, zmq_cfg, mouse_queue=None):
                pass

    def test_dhd_backend_no_bridge_when_mouse_input_false_and_no_queue(self) -> None:
        """dhd backend with mouse_input=False (default) and no queue → MouseBridge is NOT instantiated."""
        cfg = HapticConfig(backend="dhd", dhd=DhdConfig())
        zmq_cfg = ZMQConfig()

        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=True),
            patch("hapticore.haptic.MouseBridge") as mock_cls,
        ):
            with make_haptic_interface(cfg, zmq_cfg, mouse_queue=None):
                pass

        mock_cls.assert_not_called()


class TestHapticServerProbe:
    """Tests for the _haptic_server_alive probe."""

    def test_probe_returns_true_when_server_publishing(self) -> None:
        """Bind a real PUB socket and publish TOPIC_STATE; probe should return True."""
        address = make_ipc_address("probe_test_alive")
        ctx: zmq.Context[Any] = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.bind(address)

        stop_event = threading.Event()

        def _publish() -> None:
            while not stop_event.is_set():
                try:
                    pub.send_multipart([TOPIC_STATE, b"x"], zmq.NOBLOCK)
                except zmq.Again:
                    pass
                time.sleep(0.02)

        t = threading.Thread(target=_publish, daemon=True)
        t.start()
        try:
            # Give the publisher a moment to bind and start
            time.sleep(0.1)
            result = _haptic_server_alive(address, timeout_s=1.0)
            assert result is True
        finally:
            stop_event.set()
            t.join(timeout=2.0)
            pub.close(linger=0)
            ctx.term()

    def test_probe_returns_false_when_socket_bound_but_no_publish(self) -> None:
        """Bind a PUB socket but never publish; probe should return False."""
        address = make_ipc_address("probe_test_silent")
        ctx: zmq.Context[Any] = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.bind(address)
        try:
            result = _haptic_server_alive(address, timeout_s=0.2)
            assert result is False
        finally:
            pub.close(linger=0)
            ctx.term()

    def test_probe_returns_false_when_no_socket(self) -> None:
        """No socket at the address; probe should return False."""
        address = make_ipc_address("probe_test_nosocket")
        result = _haptic_server_alive(address, timeout_s=0.2)
        assert result is False


class TestMakeHapticInterfaceDhdLifecycle:
    """Tests for the auto-start branch of the dhd backend."""

    def _make_dhd_cfg(self, **kwargs: Any) -> HapticConfig:
        return HapticConfig(backend="dhd", dhd=DhdConfig(**kwargs))

    def test_auto_start_true_probe_passes_no_spawn(self) -> None:
        """auto_start=True, probe returns True → no spawn, client connected."""
        cfg = self._make_dhd_cfg()
        zmq_cfg = ZMQConfig()
        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=True) as mock_probe,
            patch("hapticore.haptic._spawn_haptic_server") as mock_spawn,
            patch("hapticore.haptic._terminate_server") as mock_terminate,
        ):
            with make_haptic_interface(cfg, zmq_cfg) as haptic:
                assert isinstance(haptic, HapticClient)
                assert haptic._connected  # noqa: SLF001
            mock_probe.assert_called_once()
            mock_spawn.assert_not_called()
            mock_terminate.assert_not_called()

    def test_auto_start_true_probe_fails_spawns_server(self) -> None:
        """auto_start=True, probe returns False → server spawned with correct args."""
        cfg = self._make_dhd_cfg(force_limit_n=15.0, publish_rate_hz=100.0)
        zmq_cfg = ZMQConfig(
            haptic_state_address="ipc:///tmp/test_spawn_state",
            haptic_command_address="ipc:///tmp/test_spawn_cmd",
        )
        fake_proc: MagicMock = MagicMock(spec=subprocess.Popen)
        fake_proc.poll.return_value = None

        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=False) as mock_probe,
            patch("hapticore.haptic._spawn_haptic_server", return_value=fake_proc) as mock_spawn,
            patch("hapticore.haptic._wait_for_server_ready") as mock_wait,
            patch("hapticore.haptic._terminate_server") as mock_terminate,
        ):
            with make_haptic_interface(cfg, zmq_cfg) as haptic:
                assert isinstance(haptic, HapticClient)
            mock_probe.assert_called_once()
            mock_spawn.assert_called_once()
            # Verify the spawn was called with the right config objects
            spawn_call_args = mock_spawn.call_args
            assert spawn_call_args[0][0] is cfg.dhd
            assert spawn_call_args[0][1] is zmq_cfg
            mock_wait.assert_called_once()
            mock_terminate.assert_called_once_with(fake_proc)

    def test_auto_start_true_spawn_then_probe_times_out(self) -> None:
        """auto_start=True, _wait_for_server_ready raises → terminate spawned proc, re-raise."""
        cfg = self._make_dhd_cfg()
        zmq_cfg = ZMQConfig()
        fake_proc: MagicMock = MagicMock(spec=subprocess.Popen)
        fake_proc.poll.return_value = None

        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=False),
            patch("hapticore.haptic._spawn_haptic_server", return_value=fake_proc),
            patch(
                "hapticore.haptic._wait_for_server_ready",
                side_effect=RuntimeError("timed out"),
            ),
            patch("hapticore.haptic._terminate_server") as mock_terminate,
        ):
            with pytest.raises(RuntimeError, match="timed out"):
                with make_haptic_interface(cfg, zmq_cfg):
                    pass
            mock_terminate.assert_called_once_with(fake_proc)

    def test_auto_start_false_probe_passes_no_spawn(self) -> None:
        """auto_start=False, probe returns True → attach, no spawn."""
        cfg = self._make_dhd_cfg(auto_start=False)
        zmq_cfg = ZMQConfig()
        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=True),
            patch("hapticore.haptic._spawn_haptic_server") as mock_spawn,
            patch("hapticore.haptic._terminate_server") as mock_terminate,
        ):
            with make_haptic_interface(cfg, zmq_cfg) as haptic:
                assert isinstance(haptic, HapticClient)
            mock_spawn.assert_not_called()
            mock_terminate.assert_not_called()

    def test_auto_start_false_probe_fails_raises_runtime_error(self) -> None:
        """auto_start=False, probe returns False → RuntimeError, no spawn."""
        cfg = self._make_dhd_cfg(auto_start=False)
        zmq_cfg = ZMQConfig()
        with (
            patch("hapticore.haptic._haptic_server_alive", return_value=False),
            patch("hapticore.haptic._spawn_haptic_server") as mock_spawn,
        ):
            with pytest.raises(RuntimeError, match="No haptic server detected"):
                with make_haptic_interface(cfg, zmq_cfg):
                    pass
            mock_spawn.assert_not_called()


class TestSpawnHapticServer:
    """Tests for _spawn_haptic_server helper."""

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_uses_new_session(self, mock_popen: MagicMock) -> None:
        """Spawned server must be in its own session so Ctrl+C doesn't reach it."""
        from hapticore.haptic import _spawn_haptic_server  # noqa: PLC2701
        cfg = DhdConfig(server_binary=Path("/some/existing/path"))
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        assert mock_popen.call_args.kwargs["start_new_session"] is True

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_passes_die_with_parent(self, mock_popen: MagicMock) -> None:
        """Factory spawns must pass --die-with-parent so the C++ server sets
        PR_SET_PDEATHSIG; this is the hard-crash safety net when Python can't
        run _terminate_server. Manual launches omit the flag intentionally."""
        from hapticore.haptic import _spawn_haptic_server  # noqa: PLC2701
        cfg = DhdConfig(server_binary=Path("/some/existing/path"))
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        spawned_args: list[str] = mock_popen.call_args.args[0]
        assert "--die-with-parent" in spawned_args

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_passes_effector_mass(self, mock_popen: MagicMock) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=Path("/some/existing/path"), effector_mass_kg=0.4)
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        args: list[str] = mock_popen.call_args.args[0]
        idx = args.index("--effector-mass")
        assert args[idx + 1] == "0.4"

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_omits_effector_mass_when_none(self, mock_popen: MagicMock) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=Path("/some/existing/path"), effector_mass_kg=None)
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        args: list[str] = mock_popen.call_args.args[0]
        assert "--effector-mass" not in args

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_passes_no_calibrate_when_disabled(self, mock_popen: MagicMock) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=Path("/some/existing/path"), auto_calibrate=False)
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        args: list[str] = mock_popen.call_args.args[0]
        assert "--no-calibrate" in args

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_omits_no_calibrate_by_default(self, mock_popen: MagicMock) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=Path("/some/existing/path"))
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        args: list[str] = mock_popen.call_args.args[0]
        assert "--no-calibrate" not in args

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_passes_no_gravity_comp_when_disabled(self, mock_popen: MagicMock) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=Path("/some/existing/path"), gravity_compensation=False)
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        args: list[str] = mock_popen.call_args.args[0]
        assert "--no-gravity-comp" in args

    @patch("hapticore.haptic.subprocess.Popen")
    def test_spawn_omits_no_gravity_comp_by_default(self, mock_popen: MagicMock) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=Path("/some/existing/path"))
        with patch.object(Path, "exists", return_value=True):
            _spawn_haptic_server(cfg, ZMQConfig())
        args: list[str] = mock_popen.call_args.args[0]
        assert "--no-gravity-comp" not in args


def _make_stand_in(tmp_path: Path, exit_code: int = 0) -> Path:
    """Executable stand-in server: one line on stdout, one on stderr."""
    script = tmp_path / "fake_server.sh"
    script.write_text(
        "#!/bin/sh\n"
        "echo STDOUT-LINE\n"
        "echo STDERR-LINE >&2\n"
        f"exit {exit_code}\n"
    )
    script.chmod(0o755)
    return script


class TestHapticServerLogCapture:
    """The factory captures the spawned server's output in haptic_server.log."""

    def test_log_dir_captures_stdout_and_stderr_after_header(self, tmp_path: Path) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=_make_stand_in(tmp_path), auto_calibrate=False)
        log_dir = tmp_path / "logs"
        proc = _spawn_haptic_server(cfg, ZMQConfig(), log_dir=log_dir)
        proc.wait(timeout=10)
        lines = (log_dir / "haptic_server.log").read_text().splitlines()
        assert "Spawning haptic_server:" in lines[0]
        assert "fake_server.sh" in lines[0]
        assert "STDOUT-LINE" in lines[1:]
        assert "STDERR-LINE" in lines[1:]

    def test_no_log_dir_creates_no_file(self, tmp_path: Path) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=_make_stand_in(tmp_path), auto_calibrate=False)
        proc = _spawn_haptic_server(cfg, ZMQConfig())
        proc.wait(timeout=10)
        assert not list(tmp_path.glob("**/haptic_server.log"))

    def test_unopenable_log_warns_and_still_spawns(
        self, tmp_path: Path, capfd: pytest.CaptureFixture[str],
    ) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=_make_stand_in(tmp_path), auto_calibrate=False)
        blocker = tmp_path / "not_a_dir"
        blocker.write_text("x")  # log_dir under a regular file can't be created
        proc = _spawn_haptic_server(cfg, ZMQConfig(), log_dir=blocker / "logs")
        assert proc.wait(timeout=10) == 0
        captured = capfd.readouterr()
        assert "could not open" in captured.err
        # Server inherited stdout/stderr.
        assert "STDOUT-LINE" in captured.out

    def test_early_exit_raises_promptly_with_code_and_log(self, tmp_path: Path) -> None:
        cfg = HapticConfig(
            backend="dhd",
            dhd=DhdConfig(
                server_binary=_make_stand_in(tmp_path, exit_code=3),
                startup_timeout_s=60.0,
                auto_calibrate=False,
            ),
        )
        log_dir = tmp_path / "logs"
        start = time.monotonic()
        with patch("hapticore.haptic._haptic_server_alive", return_value=False):
            with pytest.raises(RuntimeError) as excinfo:
                with make_haptic_interface(cfg, ZMQConfig(), log_dir=log_dir):
                    pass
        assert time.monotonic() - start < 20.0
        msg = str(excinfo.value)
        assert "code 3" in msg
        assert str(log_dir / "haptic_server.log") in msg
        assert "STDOUT-LINE" in msg
        assert "STDERR-LINE" in msg

    def test_auto_calibrate_warning_logged_before_spawn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        from hapticore.haptic import _spawn_haptic_server

        cfg = DhdConfig(server_binary=_make_stand_in(tmp_path), auto_calibrate=True)
        with caplog.at_level("WARNING", logger="hapticore.haptic"):
            with patch("hapticore.haptic.subprocess.Popen") as mock_popen:
                mock_popen.side_effect = lambda *a, **k: [
                    r.getMessage() for r in caplog.records
                ]
                seen = _spawn_haptic_server(cfg, ZMQConfig())
        assert any("keep hands clear" in m for m in seen)  # type: ignore[attr-defined]

    def test_attach_logs_that_output_is_not_captured(
        self, caplog: pytest.LogCaptureFixture,
    ) -> None:
        cfg = HapticConfig(backend="dhd", dhd=DhdConfig())
        with caplog.at_level("INFO", logger="hapticore.haptic"):
            with patch("hapticore.haptic._haptic_server_alive", return_value=True):
                with make_haptic_interface(cfg, ZMQConfig(), log_dir=Path("/unused")):
                    pass
        assert any("not captured" in r.getMessage() for r in caplog.records)


class TestHapticStartupProgress:
    """on_progress is called before the spawn and on every readiness pass."""

    def _run(
        self, tmp_path: Path, *, auto_calibrate: bool,
    ) -> tuple[list[str | None], list[str]]:
        cfg = HapticConfig(
            backend="dhd",
            dhd=DhdConfig(
                server_binary=_make_stand_in(tmp_path),
                auto_calibrate=auto_calibrate,
                startup_timeout_s=10.0,
            ),
        )
        order: list[str] = []
        notices: list[str | None] = []
        probes = {"n": 0}

        def alive(*args: Any, **kwargs: Any) -> bool:
            probes["n"] += 1
            # 1st call is the pre-spawn probe; then fail 3 times, then succeed.
            return probes["n"] >= 5

        fake_proc = MagicMock(spec=subprocess.Popen)
        fake_proc.poll.return_value = None

        def record(notice: str | None) -> None:
            notices.append(notice)
            order.append("progress")

        def popen(*a: Any, **k: Any) -> MagicMock:
            order.append("popen")
            return fake_proc

        with (
            patch("hapticore.haptic._haptic_server_alive", side_effect=alive),
            patch("hapticore.haptic.subprocess.Popen", side_effect=popen),
            patch("hapticore.haptic._terminate_server"),
            make_haptic_interface(cfg, ZMQConfig(), on_progress=record),
        ):
            pass
        return notices, order

    def test_calibrating_server_reports_notice_before_popen_and_each_pass(
        self, tmp_path: Path,
    ) -> None:
        notices, order = self._run(tmp_path, auto_calibrate=True)
        notice = "Starting haptic server: keep hands clear while it calibrates"
        assert order[0] == "progress"
        assert order.index("popen") == 1
        # one pre-spawn call + one per readiness pass (3 failed probes + 1 success)
        assert notices == [notice] * 5

    def test_non_calibrating_server_reports_none_each_pass(
        self, tmp_path: Path,
    ) -> None:
        notices, order = self._run(tmp_path, auto_calibrate=False)
        assert notices == [None] * 4
        assert order == ["popen", "progress", "progress", "progress", "progress"]
