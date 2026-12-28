"""Tests for session seed resolution and per-trial params recording (PD.1)."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from hapticore.core.config import (
    DisplayConfig,
    ExperimentConfig,
    HapticConfig,
    RecordingConfig,
    SubjectConfig,
    SyncConfig,
    TaskConfig,
)
from hapticore.core.messages import TOPIC_EVENT, TrialResult
from hapticore.session import SessionManager
from hapticore.tasks.base import BaseTask, ParamSpec
from hapticore.tasks.trial_manager import TrialManager
from tests.typed_messages import deserialize


def _config(tmp_path: Path, seed: int | None) -> ExperimentConfig:
    return ExperimentConfig(
        experiment_name="seed_test",
        subject=SubjectConfig(subject_id="test-monkey"),
        haptic=HapticConfig(backend="mock"),
        display=DisplayConfig(backend="mock"),
        recording=RecordingConfig(
            save_dir=tmp_path, granularity="session", data_logging_enabled=False,
        ),
        task=TaskConfig(
            task_class="hapticore.tasks.center_out.CenterOutTask",
            conditions=[{"id": i} for i in range(8)],
            block_size=8,
            num_blocks=4,
            randomization="pseudorandom",
            seed=seed,
        ),
        sync=SyncConfig(backend="mock"),
    )


def _order(tm: TrialManager) -> list[Any]:
    out: list[Any] = []
    while (cond := tm.advance()) is not None:
        out.append(cond["id"])
    return out


class TestSessionSeed:
    def test_same_seed_same_order(self, tmp_path: Path) -> None:
        a = _order(SessionManager(_config(tmp_path, 1234)).trial_manager)
        b = _order(SessionManager(_config(tmp_path, 1234)).trial_manager)
        assert a == b
        assert len(a) == 32

    def test_different_seeds_different_order(self, tmp_path: Path) -> None:
        a = _order(SessionManager(_config(tmp_path, 1)).trial_manager)
        b = _order(SessionManager(_config(tmp_path, 2)).trial_manager)
        assert a != b

    def test_trial_order_seed_derivation_pinned(self, tmp_path: Path) -> None:
        # If this fails, the seed derivation (_stream_seed or the trial-order
        # stream index) changed. Restore the derivation; do NOT update the
        # constant, or receipts from old sessions stop replaying.
        # 4985326416798289662 is ADR-018's stream-0 value:
        # int(numpy.random.SeedSequence(1234, spawn_key=(0,))
        #     .generate_state(1, numpy.uint64)[0])
        config = _config(tmp_path, 1234)
        direct = TrialManager(
            conditions=config.task.conditions,
            block_size=config.task.block_size,
            num_blocks=config.task.num_blocks,
            randomization=config.task.randomization,
            seed=4985326416798289662,
        )
        assert _order(SessionManager(config).trial_manager) == _order(direct)

    def test_param_stream_seed_derivation_pinned(self, tmp_path: Path) -> None:
        # If this fails, the seed derivation (_stream_seed or the parameter
        # stream index) changed. Restore the derivation; do NOT update the
        # constant, or receipts from old sessions stop replaying.
        # 12340588001632913040 is ADR-018's stream-1 value:
        # int(numpy.random.SeedSequence(1234, spawn_key=(1,))
        #     .generate_state(1, numpy.uint64)[0])
        rng = SessionManager(_config(tmp_path, 1234)).param_rng
        direct = random.Random(12340588001632913040)
        assert [rng.random() for _ in range(5)] == [direct.random() for _ in range(5)]

    def test_caller_config_not_mutated(self, tmp_path: Path) -> None:
        config = _config(tmp_path, None)
        SessionManager(config)
        assert config.task.seed is None

    def test_unset_seed_recorded_in_receipt_and_reproducible(
        self, tmp_path: Path,
    ) -> None:
        config = _config(tmp_path, None)
        mgr = SessionManager(config)
        mgr.start()
        mgr.stop()
        assert mgr.session_dir is not None
        with (mgr.session_dir / "session_receipt.json").open() as f:
            receipt = json.load(f)
        seed = receipt["config_snapshot"]["task"]["seed"]
        assert isinstance(seed, int)
        assert 0 <= seed < 2**32
        assert "param_changes" not in receipt

        original = _order(mgr.trial_manager)
        replay = _order(SessionManager(_config(tmp_path, seed)).trial_manager)
        assert replay == original
        assert len(original) == 32

    def test_segment_receipt_records_seed(self, tmp_path: Path) -> None:
        mgr = SessionManager(_config(tmp_path, 99))
        mgr.start()
        try:
            mgr.start_recording()
            mgr.stop_recording()
        finally:
            mgr.stop()
        assert mgr.session_dir is not None
        receipts = list(mgr.session_dir.rglob("segment_receipt.json"))
        assert len(receipts) == 1
        with receipts[0].open() as f:
            assert json.load(f)["config_snapshot"]["task"]["seed"] == 99


class _ParamTask(BaseTask):
    PARAMS = {"hold_time": ParamSpec(type=float, default=0.5)}
    STATES = ["iti"]
    STATE_CODES = {"iti": 1}
    TRANSITIONS: list[dict[str, Any]] = []
    INITIAL_STATE = "iti"


class TestLogTrialParams:
    def test_log_trial_publishes_params(self) -> None:
        published: list[tuple[bytes, bytes]] = []
        bus = MagicMock()
        bus.publish.side_effect = lambda topic, payload: published.append((topic, payload))
        trial_manager = MagicMock()
        trial_manager.current_block = 2

        task = _ParamTask()
        task.setup({}, {"hold_time": 0.5}, bus, trial_manager, MagicMock())
        task.log_trial("success")

        results = [
            deserialize(p, TrialResult)
            for t, p in published
            if t == TOPIC_EVENT and b"TrialResult" in p
        ]
        assert len(results) == 1
        assert results[0].params == task.params == {"hold_time": 0.5}
