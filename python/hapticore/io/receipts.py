"""Reader for session and segment receipts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hapticore.io.errors import FormatMismatchError


def read_receipt(path: str | Path) -> dict[str, Any]:
    """Read a ``session_receipt.json`` or ``segment_receipt.json``.

    Raises:
        FileNotFoundError: ``path`` doesn't exist.
        FormatMismatchError: the file isn't a JSON object.
    """
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise FormatMismatchError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FormatMismatchError(f"{path} must hold a JSON object, not {type(data).__name__}")
    return data
