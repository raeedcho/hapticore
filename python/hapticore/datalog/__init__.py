"""Behavioral data logging to disk.

``DataLoggerProcess`` subscribes to the ZMQ event bus and haptic state
stream and writes events (TSV) and haptic state (flat binary) to the
session's behavior/ directory.
"""

from __future__ import annotations

from hapticore.datalog.data_logger_process import DataLoggerProcess

# Version of the on-disk session format (files, TSV columns, receipt keys).
# Any structural change bumps it; see tests/integration/test_data_format.py.
DATA_FORMAT_VERSION = 1

__all__ = ["DATA_FORMAT_VERSION", "DataLoggerProcess"]
