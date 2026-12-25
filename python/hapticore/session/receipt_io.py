"""Helpers shared by the session and segment receipts.

Atomic JSON writes, the software identity, and paired monotonic/UTC clock
readings.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import hapticore

_GIT_TIMEOUT_S = 5.0


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as JSON to ``path`` so a crash never leaves a partial file.

    The JSON goes to a temporary file in the same directory, which then
    replaces ``path`` with ``os.replace()``. The temporary file is opened
    with ``open()`` so the umask applies, as for every other file in the
    session directory (``mkstemp`` would force mode 0600). Each receipt has
    one writer, so a fixed temporary name is safe.
    """
    tmp_path = path.with_name(f".{path.name}.tmp")
    try:
        with open(tmp_path, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def clock_pair() -> tuple[float, datetime.datetime]:
    """Read ``time.monotonic()`` and the UTC time back to back."""
    return time.monotonic(), datetime.datetime.now(datetime.UTC)


def clock_pair_json(pair: tuple[float, datetime.datetime]) -> dict[str, Any]:
    """Receipt form of a ``clock_pair()`` reading."""
    return {"monotonic_s": pair[0], "utc": pair[1].isoformat()}


def _git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        timeout=_GIT_TIMEOUT_S,
        check=True,
    )
    return result.stdout


def collect_software_info() -> dict[str, Any]:
    """Identify the software writing a session: version and git state.

    ``git_commit`` and ``git_dirty`` are ``None`` when git or the
    repository is unavailable.
    """
    git_commit: str | None = None
    git_dirty: bool | None = None
    try:
        git_commit = _git("rev-parse", "HEAD").strip()
        git_dirty = bool(_git("status", "--porcelain").strip())
    except (OSError, subprocess.SubprocessError):
        git_commit = None
        git_dirty = None
    return {
        "hapticore_version": hapticore.__version__,
        "git_commit": git_commit,
        "git_dirty": git_dirty,
    }
