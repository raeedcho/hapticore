"""Typed wrapper around ``hapticore.core.messages.deserialize`` for tests.

``deserialize`` is annotated as returning the whole ``MessageType`` union, so
every attribute access on its result fails type checking. Tests always know
which class they asked for; this wrapper returns that class.
"""

from __future__ import annotations

from typing import TypeVar, cast

from hapticore.core.messages import MessageType
from hapticore.core.messages import deserialize as _deserialize

_M = TypeVar("_M", bound=MessageType)


def deserialize(data: bytes, msg_type: type[_M]) -> _M:
    """Deserialize ``data`` as ``msg_type`` with the return type narrowed."""
    # mypy won't match ``type[_M]`` (a TypeVar bound to a union) against the
    # parameter's ``type[A] | type[B] | ...``, though ``type[MessageType]`` is
    # the same thing spelled as a union of classes.
    return cast(_M, _deserialize(data, cast("type[MessageType]", msg_type)))
