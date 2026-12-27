"""Dashboard subpackage — processes that create GUI windows in child processes.

All dashboard processes use the ``"spawn"`` multiprocessing start method
to avoid inheriting Qt/PsychoPy state from the parent (which may already
have a QApplication when launched via ``hapticore gui``).
"""

import multiprocessing
import multiprocessing.synchronize
from multiprocessing.context import SpawnProcess as SpawnProcess

_spawn_ctx = multiprocessing.get_context("spawn")

# Re-exported so subclasses can use the spawn-context Process as a base class.
