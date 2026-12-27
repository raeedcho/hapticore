"""Typed wrapper around ``hapticore.core.messages.deserialize`` for tests.

``deserialize`` is annotated as returning the whole ``MessageType`` union, so
every attribute access on its result fails type checking. Tests always know
which class they asked for; this wrapper returns that class.
"""

from __future__ import annotations

from typing import TypeVar, cast

from hapticore.core.messages import deserialize as _deserialize

_M = TypeVar("_M")


def deserialize(data: bytes, msg_type: type[_M]) -> _M:
    """Deserialize ``data`` as ``msg_type`` with the return type narrowed."""
    return cast(_M, _deserialize(data, msg_type))  # type: ignore[arg-type]
