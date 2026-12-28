"""Errors and warnings raised when reading a session directory."""

from __future__ import annotations

from typing import Any

# Format versions the readers know. Reading any other version is refused.
SUPPORTED_FORMAT_VERSIONS: tuple[int, ...] = (1, 2)


class UnsupportedFormatError(ValueError):
    """A receipt names a ``data_format_version`` the readers don't know."""


class FormatMismatchError(ValueError):
    """A file is missing or doesn't match its format version's snapshot."""


class IncompleteSegmentWarning(UserWarning):
    """A segment's receipt says ``complete: false``; it loaded anyway."""


class TruncatedStreamWarning(UserWarning):
    """``haptic.msgpack`` ends in a partial map; the complete samples loaded."""


def check_supported_version(version: Any) -> int:
    """Return ``version`` if the readers support it.

    Raises:
        UnsupportedFormatError: naming ``version`` and the supported ones.
    """
    if (
        not isinstance(version, int)
        or isinstance(version, bool)
        or version not in SUPPORTED_FORMAT_VERSIONS
    ):
        raise UnsupportedFormatError(
            f"Unsupported data_format_version {version!r}; "
            f"supported versions: {list(SUPPORTED_FORMAT_VERSIONS)}"
        )
    return version
