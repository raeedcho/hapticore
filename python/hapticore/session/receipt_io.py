"""Helpers shared by the session and segment receipts.

Atomic JSON writes and paired monotonic/UTC clock readings.
"""

from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path
from typing import Any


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
