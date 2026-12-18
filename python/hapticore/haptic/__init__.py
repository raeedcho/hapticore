"""Haptic interface implementations and factory."""

from __future__ import annotations

import datetime
import logging
import multiprocessing.queues
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

import zmq

from hapticore.core.config import DhdConfig, HapticConfig, ZMQConfig
from hapticore.core.interfaces import HapticInterface
from hapticore.core.messages import TOPIC_STATE
from hapticore.haptic.client import HapticClient
from hapticore.haptic.mock import MockHapticInterface
from hapticore.haptic.mouse_bridge import MouseBridge

__all__ = ["HapticClient", "MockHapticInterface", "MouseBridge", "make_haptic_interface"]

logger = logging.getLogger(__name__)

# Startup notice passed to ``on_progress`` while a freshly spawned server
# auto-calibrates (the delta.3 moves during calibration).
HAPTIC_CALIBRATION_NOTICE = (
    "Starting haptic server: keep hands clear while it calibrates"
)


def _haptic_server_alive(
    state_address: str,
    *,
    context: zmq.Context[Any] | None = None,
    timeout_s: float = 0.5,
) -> bool:
    """Return True iff a haptic server is publishing state on ``state_address``.

    Opens a SUB socket, subscribes to ``TOPIC_STATE``, and waits up to
    ``timeout_s`` for a single state message. The publisher runs at
    200 Hz, so a 500 ms window has ~100 messages of headroom — comfortably
    detects a healthy server. Returns False on RCVTIMEO; this is the
    "no server" signal, not an error.

    A separate ZMQ context is used by default so this probe is safe to
    call before the long-lived session context is created and so a probe
    timeout never leaves a half-bound socket in the session context.
    """
    own_ctx = context is None
    ctx: zmq.Context[Any] = context if context is not None else zmq.Context()
    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.LINGER, 0)
    sub.setsockopt(zmq.RCVTIMEO, int(timeout_s * 1000))
    sub.setsockopt(zmq.SUBSCRIBE, TOPIC_STATE)
    try:
        sub.connect(state_address)
        sub.recv_multipart()
        return True
    except zmq.Again:
        return False
    finally:
        sub.close(linger=0)
        if own_ctx:
            ctx.term()


def _resolve_server_binary(cfg: DhdConfig) -> Path:
    """Resolve the server binary path; env var wins, then config field."""
    env = os.environ.get("HAPTICORE_HAPTIC_SERVER_BIN")
    if env:
        return Path(env)
    if cfg.server_binary is not None:
        return cfg.server_binary
    raise RuntimeError(
        "auto_start=True but no haptic_server binary path was provided. "
        "Set the HAPTICORE_HAPTIC_SERVER_BIN environment variable or "
        "haptic.dhd.server_binary in your rig config."
    )


_LOG_TAIL_LINES = 20


def _log_tail(log_path: Path | None) -> str:
    """Return a message fragment with the log path and its last lines."""
    if log_path is None:
        return "The server's output was not captured (it went to the terminal)."
    try:
        lines = log_path.read_text(errors="replace").splitlines()[-_LOG_TAIL_LINES:]
    except OSError as exc:
        return f"Server log: {log_path} (unreadable: {exc})."
    tail = "\n".join(lines) if lines else "(empty)"
    return f"Server log: {log_path}\nLast {_LOG_TAIL_LINES} lines:\n{tail}"


def _open_server_log(log_dir: Path | None, args: list[str]) -> IO[bytes] | None:
    """Open ``haptic_server.log`` (append) and write the header line.

    Returns None when there is no log directory or the file can't be opened;
    in that case the server inherits stdout/stderr. Logging never stops a
    session.
    """
    if log_dir is None:
        return None
    path = log_dir / "haptic_server.log"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        f = open(path, "ab")  # noqa: SIM115 - closed by the caller after Popen
    except OSError as exc:
        print(
            f"WARNING: could not open {path} ({exc}); haptic_server output "
            "will go to the terminal.",
            file=sys.stderr,
        )
        return None
    try:
        utc = datetime.datetime.now(datetime.UTC)
        stamp = utc.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc.microsecond // 1000:03d}Z"
        header = f"{stamp} {time.monotonic():.6f} Spawning haptic_server: {' '.join(args)}\n"
        f.write(header.encode())
        f.flush()
    except OSError as exc:
        f.close()
        print(
            f"WARNING: could not write to {path} ({exc}); haptic_server output "
            "will go to the terminal.",
            file=sys.stderr,
        )
        return None
    return f


def _spawn_haptic_server(
    cfg: DhdConfig, zmq_cfg: ZMQConfig, *, log_dir: Path | None = None,
) -> subprocess.Popen[bytes]:
    """Spawn the haptic_server binary with addresses and rig parameters
    matching the resolved config.

    With ``log_dir``, the server's stdout and stderr are appended to
    ``{log_dir}/haptic_server.log`` (the server writes straight to the file;
    no pipe or reader thread). Without it, or if the file can't be opened,
    the server inherits stdout/stderr.

    Uses start_new_session=True so Ctrl+C in the parent's terminal doesn't
    reach the spawned server. Passes --die-with-parent so the C++ server
    sets PR_SET_PDEATHSIG on Linux (handles the case where Python crashes
    hard without unwinding through the factory's finally block). The
    prctl call happens in the C++ binary after exec(), avoiding the
    multi-thread fork hazard documented at
    https://docs.python.org/3/library/subprocess.html#subprocess.Popen.preexec_fn
    """
    binary = _resolve_server_binary(cfg)
    if not binary.exists():
        raise RuntimeError(
            f"Configured haptic_server binary does not exist: {binary}. "
            "Build with `pixi run mock-cpp` (mock) or "
            "`pixi run dhd-cpp-build` (real hardware)."
        )

    args: list[str] = [
        str(binary),
        "--pub-address", zmq_cfg.haptic_state_address,
        "--cmd-address", zmq_cfg.haptic_command_address,
        "--force-limit", str(cfg.force_limit_n),
        "--pub-rate", str(cfg.publish_rate_hz),
        "--die-with-parent",
    ]
    if cfg.effector_mass_kg is not None:
        args.extend(["--effector-mass", str(cfg.effector_mass_kg)])
    if not cfg.auto_calibrate:
        args.append("--no-calibrate")
    if not cfg.gravity_compensation:
        args.append("--no-gravity-comp")

    if cfg.auto_calibrate:
        logger.warning(
            "Starting haptic_server with auto-calibration: an uncalibrated "
            "delta.3 will move to calibrate; keep hands clear."
        )
    logger.info("Spawning haptic_server: %s", " ".join(args))
    log_file = _open_server_log(log_dir, args)
    if log_file is None:
        return subprocess.Popen(args, start_new_session=True)
    try:
        return subprocess.Popen(
            args,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_file.close()


def _wait_for_server_ready(
    state_address: str,
    *,
    timeout_s: float,
    proc: subprocess.Popen[bytes] | None = None,
    log_path: Path | None = None,
    on_progress: Callable[[str | None], None] | None = None,
    progress_notice: str | None = None,
) -> None:
    """Poll the probe until it succeeds, the process exits, or time runs out.

    ``on_progress`` (if given) is called with ``progress_notice`` at the top
    of every pass, at most one probe timeout (0.5 s) apart.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        if on_progress is not None:
            on_progress(progress_notice)
        if proc is not None:
            code = proc.poll()
            if code is not None:
                raise RuntimeError(
                    f"Haptic server exited with code {code} before becoming "
                    f"ready.\n{_log_tail(log_path)}"
                )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        probe_timeout = min(0.5, remaining)
        if _haptic_server_alive(state_address, timeout_s=probe_timeout):
            return
        # Probe blocks for up to probe_timeout; loop immediately and re-probe
        # rather than adding another sleep.
    raise RuntimeError(
        f"Haptic server did not become ready within {timeout_s} s. "
        "Possible causes: calibration is taking longer than expected, "
        "the binary crashed at startup, or a stale IPC socket file is "
        f"preventing bind.\n{_log_tail(log_path)}"
    )


def _terminate_server(proc: subprocess.Popen[bytes]) -> None:
    """SIGTERM, wait 5 s, SIGKILL if still alive."""
    if proc.poll() is not None:
        return  # already exited
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        logger.warning(
            "haptic_server (pid=%d) did not exit within 5 s of SIGTERM; "
            "sending SIGKILL.",
            proc.pid,
        )
        proc.kill()
        proc.wait(timeout=2.0)


@contextmanager
def make_haptic_interface(
    cfg: HapticConfig,
    zmq_cfg: ZMQConfig,
    *,
    context: zmq.Context[Any] | None = None,
    mouse_queue: multiprocessing.queues.Queue[tuple[float, float]] | None = None,
    log_dir: Path | None = None,
    on_progress: Callable[[str | None], None] | None = None,
) -> Iterator[HapticInterface]:
    """Construct a HapticInterface from a resolved HapticConfig.

    Now a context manager so the dhd backend can own the haptic_server
    subprocess lifecycle when it spawns one. Mock backend yields
    immediately and owns no resources; the dhd backend yields a
    connected HapticClient (probing the configured state address first
    and either attaching, spawning, or raising depending on auto_start).

    Args:
        cfg: Resolved ``HapticConfig``. Must have ``backend`` set (and, for
            ``backend="dhd"``, a populated ``dhd`` block — the ``model_validator``
            on ``HapticConfig`` handles this automatically).
        zmq_cfg: ZMQ address configuration. Only consulted for ``backend="dhd"``.
        context: Optional ZMQ context. Only used for ``backend="dhd"``. If
            omitted, ``HapticClient`` creates and owns its own context.
        mouse_queue: Optional queue of ``(x_m, y_m)`` tuples. When provided
            alongside ``backend="dhd"`` and ``dhd.mouse_input=True``, a
            ``MouseBridge`` thread is started to forward positions to the
            server. Ignored for ``backend="mock"``.
        log_dir: Directory for ``haptic_server.log``, which captures the
            server's stdout/stderr when this factory spawns it. ``None``
            leaves the server's output on the inherited terminal.
        on_progress: Optional startup-progress callback, called at least
            every 0.5 s while waiting for a spawned server. It receives
            ``HAPTIC_CALIBRATION_NOTICE`` when the server is spawned with
            ``auto_calibrate`` (first just before spawning), else ``None``.

    Raises:
        ValueError: If ``backend="dhd"`` but the ``dhd`` config block is missing
            (should be impossible after validation; defensive check).
        RuntimeError: If ``backend="dhd"``, ``auto_start=False``, and no server
            is detected at the configured ZMQ state address.
    """
    if cfg.backend == "mock":
        yield MockHapticInterface()
        return

    if cfg.backend == "dhd":
        if cfg.dhd is None:
            raise ValueError(
                "HapticConfig.backend='dhd' but dhd block is None. "
                "Construct HapticConfig via its normal validation path."
            )

        pre_existing = _haptic_server_alive(zmq_cfg.haptic_state_address)
        if pre_existing:
            logger.info(
                "Attached to an already-running haptic server; its output "
                "is not captured in the session logs."
            )
        spawned: subprocess.Popen[bytes] | None = None

        if not pre_existing:
            if not cfg.dhd.auto_start:
                raise RuntimeError(
                    f"No haptic server detected at "
                    f"{zmq_cfg.haptic_state_address}, and "
                    f"haptic.dhd.auto_start is False. Either start the "
                    f"server manually (see docs/rig-setup.md) or remove "
                    f"the auto_start: false override from your rig config."
                )
            notice = HAPTIC_CALIBRATION_NOTICE if cfg.dhd.auto_calibrate else None
            if on_progress is not None and notice is not None:
                on_progress(notice)
            spawned = _spawn_haptic_server(cfg.dhd, zmq_cfg, log_dir=log_dir)
            server_log = log_dir / "haptic_server.log" if log_dir is not None else None
            if server_log is not None and not server_log.is_file():
                server_log = None  # could not be opened; output was inherited
            try:
                _wait_for_server_ready(
                    zmq_cfg.haptic_state_address,
                    timeout_s=cfg.dhd.startup_timeout_s,
                    proc=spawned,
                    log_path=server_log,
                    on_progress=on_progress,
                    progress_notice=notice,
                )
            except BaseException:
                _terminate_server(spawned)
                raise

        client = HapticClient(
            state_address=zmq_cfg.haptic_state_address,
            command_address=zmq_cfg.haptic_command_address,
            heartbeat_interval_s=cfg.dhd.heartbeat_interval_s,
            command_timeout_ms=cfg.dhd.command_timeout_ms,
            context=context,
        )
        bridge: MouseBridge | None = None
        try:
            with client:
                if cfg.dhd.mouse_input:
                    if mouse_queue is None:
                        raise ValueError(
                            "DhdConfig.mouse_input=True but no mouse_queue was provided. "
                            "Pass mouse_queue from the CLI (created when mouse_input=True)."
                        )
                    bridge = MouseBridge(
                        mouse_queue=mouse_queue,
                        command_address=zmq_cfg.haptic_command_address,
                        context=context,
                    )
                    bridge.start()
                yield client
        finally:
            if bridge is not None:
                bridge.request_stop()
                bridge.join(timeout=2.0)
            if spawned is not None:
                _terminate_server(spawned)
        return

    raise ValueError(f"Unknown haptic backend: {cfg.backend!r}")
