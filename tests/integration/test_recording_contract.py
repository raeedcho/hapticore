"""CI check that a session's host-side event-code records agree.

Runs a whole ``--fast`` center-out session against a pseudo-terminal that
stands in for the Teensy, then compares the host's records of every event
code: the ``StateTransition`` rows in ``events.tsv``, the ``E`` lines in
``teensy_commands.tsv``, the bytes ``SyncProcess`` wrote to the serial
port, and the segment receipt's ``event_codes``. The hardware suite covers
the device half of the chain (serial port to NEV).
"""

from __future__ import annotations

import json
import os
import select
import threading
import time
from collections.abc import Callable
from pathlib import Path

from hapticore.core.config import load_session_config
from hapticore.session import SessionManager
from hapticore.tasks.controller import TaskController

CONFIGS = Path(__file__).parents[2] / "configs"

# ADR-022 reserves 255 for the framework and bringup tests; no task sends it.
BARRIER_CODE = 255
TRIALS = 8


def _wait_for(cond: Callable[[], bool], what: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _read_tsv(path: Path) -> list[dict[str, str]]:
    lines = path.read_text().splitlines()
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"), strict=True)) for line in lines[1:]]


class _PtyDrain:
    """Reads a pty master on a background thread so writes never block."""

    def __init__(self, master: int) -> None:
        self._master = master
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._data = b""
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        # Keep draining until asked to stop, then take whatever is left.
        while True:
            stopping = self._stop.is_set()
            if select.select([self._master], [], [], 0.02)[0]:
                try:
                    chunk = os.read(self._master, 4096)
                except OSError:
                    return
                with self._lock:
                    self._data += chunk
            elif stopping:
                return

    def finish(self) -> list[str]:
        self._stop.set()
        self._thread.join(10.0)
        assert not self._thread.is_alive()
        with self._lock:
            return self._data.decode("ascii").splitlines()


def test_session_host_records_agree(tmp_path: Path) -> None:
    master, slave = os.openpty()
    drain = _PtyDrain(master)
    drain.start()
    try:
        config = load_session_config(
            rig=CONFIGS / "rig" / "ci.yaml",
            subject=CONFIGS / "subject" / "example_subject.yaml",
            experiment=CONFIGS / "experiments" / "center_out.yaml",
            overrides={
                "sync": {"backend": "teensy", "teensy": {"port": os.ttyname(slave)}},
                "task": {"num_blocks": 1},
                "recording": {"save_dir": str(tmp_path)},
            },
        )
        module_path, class_name = config.task.task_class.rsplit(".", 1)
        task_cls = getattr(__import__(module_path, fromlist=[class_name]), class_name)
        task = task_cls()

        with SessionManager(config) as session:
            # Same --fast override as hapticore.cli._run.
            params = dict(config.task.params) if config.task.params else {}
            for name, spec in task.PARAMS.items():
                if spec.unit == "s" and spec.type is float:
                    params[name] = 0.001

            controller = TaskController(
                task=task,
                haptic=session.haptic,
                display=session.display,
                sync=session.sync,
                audio=session.audio,
                event_publisher=session.publisher,
                trial_manager=session.trial_manager,
                params=params or None,
                poll_rate_hz=1000.0,
                param_rng=session.param_rng,
            )
            try:
                controller.setup()
                session.start_recording(active_params=controller.configured_params)
                segment_dir = session.current_segment_dir
                assert segment_dir is not None
                behavior = segment_dir / "behavior"
                controller.run()

                # Barrier: once E255 is logged, every earlier command was
                # written and logged. A code sent just before stop_recording
                # can miss the log by design.
                session.sync.send_event_code(BARRIER_CODE)
                teensy_log = next(behavior.glob("*_teensy_commands.tsv"))
                _wait_for(
                    lambda: f"E{BARRIER_CODE}"
                    in [r["command"] for r in _read_tsv(teensy_log)],
                    f"E{BARRIER_CODE} in teensy_commands.tsv",
                )
            finally:
                session.stop_recording()
                controller.teardown()
    finally:
        written = drain.finish()
        os.close(master)
        os.close(slave)

    events = _read_tsv(next(behavior.glob("*_events.tsv")))
    state_rows = [r for r in events if r["msg_type"] == "state"]
    logged = [r["command"] for r in _read_tsv(teensy_log)]

    # No vacuous pass.
    assert sum(r["name"] == "iti" for r in state_rows) == TRIALS

    # Codes agree: events.tsv state rows vs E lines in teensy_commands.tsv.
    event_codes = [int(r["event_code"]) for r in state_rows]
    assert logged.count(f"E{BARRIER_CODE}") == 1
    logged_codes = [
        int(c[1:]) for c in logged if c.startswith("E") and c != f"E{BARRIER_CODE}"
    ]
    assert event_codes == logged_codes

    # Every write is logged: the port saw exactly the logged lines, then at
    # most the stop commands written after the logger closed.
    assert written[: len(logged)] == logged
    assert set(written[len(logged):]) <= {"T0", "S0"}

    # The receipt decodes them, with the same names.
    receipt = json.loads((segment_dir / "segment_receipt.json").read_text())
    names = {e["code"]: e["name"] for e in receipt["event_codes"]}
    for row in state_rows:
        assert names.get(int(row["event_code"])) == row["name"]
