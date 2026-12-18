"""Display backend factory.

The display backend is unusual: the production path is a subprocess
(``DisplayProcess``) plus a ZMQ client (``DisplayClient``), while the mock
path is a single in-process class. ``make_display_interface()`` is a
context manager so callers get uniform lifecycle handling regardless of
which backend the config selects.
"""

from __future__ import annotations

import logging
import multiprocessing.queues
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, cast

import msgpack
import zmq

from hapticore.core.config import DisplayConfig, ZMQConfig
from hapticore.core.interfaces import DisplayInterface
from hapticore.core.messages import TOPIC_EVENT, DisplayFlip, deserialize
from hapticore.core.messaging import EventPublisher

if TYPE_CHECKING:
    from hapticore.display.process import DisplayProcess

__all__ = ["make_display_interface"]

logger = logging.getLogger(__name__)

# Longest we wait for the display to prove its command path works (PsychoPy
# window creation can be slow). Same allowance as the workspace mirror.
_DISPLAY_READY_TIMEOUT_S = 10.0

# Period of the clear() probes sent while waiting for the first DisplayFlip.
_DISPLAY_READY_PROBE_PERIOD_S = 0.05

# Time we'll wait for DisplayProcess.join() before falling back to terminate().
_DISPLAY_SHUTDOWN_TIMEOUT_S = 5.0
_DISPLAY_TERMINATE_JOIN_TIMEOUT_S = 2.0


def _wait_for_display_ready(
    proc: DisplayProcess,
    client: DisplayInterface,
    event_address: str,
    *,
    on_progress: Callable[[str | None], None] | None = None,
) -> None:
    """Block until a ``clear`` sent through ``client`` comes back as a flip.

    Publishes ``clear()`` every 50 ms until a ``DisplayFlip`` whose changes
    include a ``clear`` arrives on ``event_address``. That proves the
    main-to-display command path works end to end. Heartbeats are ignored
    because they only prove the display-to-main direction. ``on_progress``
    (if given) is called with ``None`` before each probe.

    Raises:
        RuntimeError: If the process exits during the wait, or no flip
            arrives within ``_DISPLAY_READY_TIMEOUT_S``.
    """
    ctx = zmq.Context()
    # RECONNECT_IVL must be set before connect(); EventSubscriber doesn't
    # expose it, and the default 100 ms can add that much to startup.
    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.LINGER, 0)
    sub.setsockopt(zmq.RECONNECT_IVL, 10)
    sub.connect(event_address)
    sub.subscribe(TOPIC_EVENT)
    try:
        deadline = time.monotonic() + _DISPLAY_READY_TIMEOUT_S
        while True:
            if not proc.is_alive():
                raise RuntimeError(
                    "DisplayProcess exited during startup "
                    f"(exit code {proc.exitcode})."
                )
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    "DisplayProcess did not confirm a display command "
                    f"within {_DISPLAY_READY_TIMEOUT_S}s."
                )
            if on_progress is not None:
                on_progress(None)
            client.clear()
            poll_end = time.monotonic() + _DISPLAY_READY_PROBE_PERIOD_S
            while True:
                remaining_ms = max(0, int((poll_end - time.monotonic()) * 1000))
                if not sub.poll(remaining_ms):
                    break
                _topic, payload = sub.recv_multipart()
                if msgpack.unpackb(payload, raw=False).get("__msg_type__") != "DisplayFlip":
                    continue  # heartbeat or other message type
                flip = cast(DisplayFlip, deserialize(payload, DisplayFlip))
                if any(
                    isinstance(c, dict) and c.get("action") == "clear"
                    for c in flip.changes
                ):
                    return
    finally:
        sub.close()
        ctx.term()


@contextmanager
def make_display_interface(
    cfg: DisplayConfig,
    zmq_cfg: ZMQConfig,
    *,
    publisher: EventPublisher,
    mouse_queue: multiprocessing.queues.Queue[tuple[float, float]] | None = None,
    log_dir: Path | None = None,
    on_progress: Callable[[str | None], None] | None = None,
) -> Iterator[DisplayInterface]:
    """Construct a DisplayInterface from a resolved DisplayConfig.

    Yields a DisplayInterface implementation. For ``backend="psychopy"``,
    spawns a ``DisplayProcess`` on entry and tears it down on exit, and
    blocks until a display command round-trips (a ``clear`` comes back as a
    ``DisplayFlip``), so the first command the caller sends is not dropped.
    For ``backend="mock"``, yields a ``MockDisplay`` with no subprocess.

    Args:
        cfg: Resolved ``DisplayConfig``.
        zmq_cfg: ZMQ address configuration. Only consulted for
            ``backend="psychopy"`` (passed to ``DisplayProcess``);
            ``display_event_address`` is also used for the startup wait.
        publisher: Shared ``EventPublisher`` used by ``DisplayClient`` to
            publish display commands. Required for ``backend="psychopy"``;
            unused for ``backend="mock"`` but the kwarg is required so
            callers don't accidentally forget it when switching backends.
        mouse_queue: Optional queue passed through to ``DisplayProcess``
            for mouse-driven haptic mode. Unused by ``MockDisplay``.
        log_dir: Directory for ``display.log``; ``None`` logs to stderr only.
        on_progress: Optional startup-progress callback, called with ``None``
            every 50 ms while waiting for the display (psychopy only).

    Raises:
        RuntimeError: For ``psychopy``, if the process exits during startup
            or nothing comes back within ``_DISPLAY_READY_TIMEOUT_S``.
        ValueError: If ``cfg.backend`` is not one of the supported values.
    """
    if cfg.backend == "mock":
        from hapticore.display.mock import MockDisplay
        yield MockDisplay()
        return

    if cfg.backend == "psychopy":
        from hapticore.display.client import DisplayClient
        from hapticore.display.process import DisplayProcess

        proc: DisplayProcess = DisplayProcess(
            cfg, zmq_cfg, headless=False, mouse_queue=mouse_queue,
            log_dir=log_dir,
        )
        proc_started = False
        try:
            proc.start()
            proc_started = True
            client = DisplayClient(publisher)
            _wait_for_display_ready(
                proc, client, zmq_cfg.display_event_address,
                on_progress=on_progress,
            )
            yield client
        finally:
            if proc_started:
                proc.request_shutdown()
                proc.join(timeout=_DISPLAY_SHUTDOWN_TIMEOUT_S)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=_DISPLAY_TERMINATE_JOIN_TIMEOUT_S)
                    if proc.is_alive():
                        logger.warning(
                            "DisplayProcess (pid=%d) still alive after terminate(); "
                            "may leak. Run `kill -9 %d` to clean up manually.",
                            proc.pid, proc.pid,
                        )
        return

    raise ValueError(f"Unknown display backend: {cfg.backend!r}")
