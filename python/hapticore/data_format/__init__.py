"""Definition of the on-disk session format.

A leaf package: it imports nothing from the rig, so both the writer
(``hapticore.session``) and the readers (``hapticore.io``) can import it
without pulling in zmq, Qt, or PsychoPy.

``DATA_FORMAT_VERSION`` is the version of the on-disk session format (files,
TSV columns, receipt keys). Any structural change bumps it; see
``tests/integration/test_data_format.py``. ``v{N}.json`` next to this file
snapshots what version N wrote.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

DATA_FORMAT_VERSION = 2


def snapshot(version: int) -> dict[str, Any]:
    """Return the snapshot of format ``version``.

    Raises:
        FileNotFoundError: no snapshot exists for ``version``.
    """
    resource = resources.files(__package__).joinpath(f"v{version}.json")
    result: dict[str, Any] = json.loads(resource.read_text(encoding="utf-8"))
    return result


__all__ = ["DATA_FORMAT_VERSION", "snapshot"]
