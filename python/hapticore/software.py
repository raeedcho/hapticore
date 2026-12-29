"""The identity of the running Hapticore software: version and git state.

A leaf module: it imports nothing from the rig, so ``hapticore.session`` (which
records it in receipts) and ``hapticore.io`` (whose exporter records its own)
can both use it without pulling in zmq.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import hapticore

_GIT_TIMEOUT_S = 5.0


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
