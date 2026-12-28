"""CI guard: the on-disk session format cannot change without a version bump.

Runs a short mock session, describes what it wrote (file names, TSV headers,
receipt keys, ``HapticState`` fields), and compares the description with the
committed snapshot ``hapticore/data_format/v{DATA_FORMAT_VERSION}.json``.

The snapshot catches structural changes only. A change of meaning that keeps
the names (a column's units or clock) needs a bump too, and this test can't
see it. The interior of ``config_snapshot`` is left out, except the
``RippleRecordingConfig`` field names (``event_code_byte``, ``sma_inputs``
and the like decide how a reader decodes a segment), because config fields
change often; ``software.git_commit`` identifies the schema that wrote it.
"""

from __future__ import annotations

import dataclasses
import difflib
import json
import re
from pathlib import Path
from typing import Any

import hapticore.data_format
from hapticore.core.config import RippleRecordingConfig, load_session_config
from hapticore.core.messages import HapticState
from hapticore.data_format import DATA_FORMAT_VERSION
from hapticore.session import SessionManager

ROOT = Path(__file__).parents[2]
CONFIGS = ROOT / "configs"
SNAPSHOT_DIR = Path(hapticore.data_format.__file__).parent


def _strip_prefix(name: str, prefix: str) -> str:
    return name[len(prefix):] if name.startswith(prefix) else name


def _describe(session_dir: Path, session_id: str, segment: str) -> dict[str, Any]:
    segment_dir = session_dir / segment
    prefix = f"{session_id}_{segment}_"

    segment_files = sorted(
        f"{p.parent.relative_to(segment_dir).as_posix()}/".removeprefix("./")
        + _strip_prefix(p.name, prefix)
        for p in segment_dir.rglob("*")
        if p.is_file()
    )

    tsv_headers: dict[str, list[str]] = {}
    for path in sorted((segment_dir / "behavior").glob("*.tsv")):
        header = path.read_text().splitlines()[0]
        tsv_headers[_strip_prefix(path.name, prefix)] = header.split("\t")
    notes = (session_dir / "notes.tsv").read_text().splitlines()[0]
    tsv_headers["notes.tsv"] = notes.split("\t")

    session_receipt = json.loads((session_dir / "session_receipt.json").read_text())
    segment_receipt = json.loads((segment_dir / "segment_receipt.json").read_text())

    return {
        "data_format_version": DATA_FORMAT_VERSION,
        "session_dir_entries": sorted(
            p.name + ("/" if p.is_dir() else "") for p in session_dir.iterdir()
        ),
        "segment_dir_files": segment_files,
        "tsv_headers": tsv_headers,
        "session_receipt_keys": sorted(session_receipt),
        "segment_receipt_keys": sorted(segment_receipt),
        "event_codes_entry_keys": sorted(segment_receipt["event_codes"][0]),
        "param_specs_entry_keys": sorted(segment_receipt["param_specs"][0]),
        "software_keys": sorted(segment_receipt["software"]),
        "clocks_keys": sorted(segment_receipt["clocks"]),
        "timing_keys": sorted(segment_receipt["timing"]),
        "recording_keys": sorted(segment_receipt["recording"]),
        "session_receipt_segments_entry_keys": sorted(session_receipt["segments"][0]),
        "session_receipt_segments_entry_timing_keys": sorted(
            session_receipt["segments"][0]["timing"]
        ),
        "ripple_recording_config_fields": sorted(RippleRecordingConfig.model_fields),
        "haptic_msgpack_fields": [f.name for f in dataclasses.fields(HapticState)],
    }


def _run_mock_session(save_dir: Path) -> dict[str, Any]:
    config = load_session_config(
        rig=CONFIGS / "rig" / "ci.yaml",
        subject=CONFIGS / "subject" / "example_subject.yaml",
        experiment=CONFIGS / "experiments" / "center_out.yaml",
        overrides={"recording": {"save_dir": str(save_dir)}},
    )
    session = SessionManager(config)
    session.start()
    try:
        session.start_recording()
        session.stop_recording()
    finally:
        session.stop()
    assert session.session_dir is not None
    assert session.session_id is not None
    return _describe(session.session_dir, session.session_id, "seg-001")


def test_snapshots_cover_every_version() -> None:
    versions = sorted(
        int(m.group(1))
        for p in SNAPSHOT_DIR.glob("v*.json")
        if (m := re.fullmatch(r"v(\d+)\.json", p.name))
    )
    assert versions, f"no snapshots in {SNAPSHOT_DIR}"
    assert versions == list(range(1, DATA_FORMAT_VERSION + 1)), (
        f"snapshots {versions} must be exactly v1..v{DATA_FORMAT_VERSION}: every "
        "version needs its snapshot and none may be newer than DATA_FORMAT_VERSION"
    )


def test_data_format_matches_committed_snapshot(tmp_path: Path) -> None:
    actual = _run_mock_session(tmp_path)
    text = json.dumps(actual, indent=2, sort_keys=True) + "\n"
    snapshot = SNAPSHOT_DIR / f"v{DATA_FORMAT_VERSION}.json"

    if not snapshot.exists():
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(text)
        raise AssertionError(
            f"{snapshot} did not exist; wrote it. Review it and commit it."
        )

    expected = snapshot.read_text()
    if text != expected:
        diff = "".join(difflib.unified_diff(
            expected.splitlines(keepends=True),
            text.splitlines(keepends=True),
            fromfile=f"committed v{DATA_FORMAT_VERSION}.json",
            tofile="written by this session",
        ))
        raise AssertionError(
            "The on-disk session format changed. Bump DATA_FORMAT_VERSION in "
            "hapticore/data_format/__init__.py, add the new version's snapshot "
            "under python/hapticore/data_format/, and update docs/architecture.md "
            "§ Data directory structure. Never edit an existing snapshot.\n" + diff
        )
