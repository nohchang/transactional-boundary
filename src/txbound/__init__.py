"""Transaction boundaries declared by the function that does the work.

The entrypoint (HTTP handler, worker, scheduler) creates a session and owns its
lifetime. When that work is committed is declared by the function doing it::

    @transactional
    def register(self, ...): ...

A write with no boundary raises ``BoundaryError`` instead of being silently
discarded. That guard is the precondition for the rest of the design — without
it, decorators buy explicitness at the cost of safety.
"""

from ._config import ConfigurationError, configure
from ._core import independent_transaction, transactional
from ._guard import BoundaryError, install_boundary_guard, mark_read_only_entrypoint

__version__ = "1.0.0"

__all__ = [
    "BoundaryError",
    "ConfigurationError",
    "configure",
    "independent_transaction",
    "install_boundary_guard",
    "mark_read_only_entrypoint",
    "transactional",
]
