"""Where txbound gets a fresh session from.

``@independent_transaction`` always runs in its own session, so it needs a way
to make one. Register the factory once at startup::

    txbound.configure(session_factory=SessionLocal)

``@transactional`` does not need this — it finds the session in its arguments.
The asymmetry is deliberate: a joining boundary must reuse the caller's session,
an independent one must not.
"""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy.orm import Session


class ConfigurationError(RuntimeError):
    """txbound needs a session factory and none was registered."""


_session_factory: Callable[[], Session] | None = None


def configure(*, session_factory: Callable[[], Session]) -> None:
    """Register the factory ``@independent_transaction`` uses to open sessions."""
    if not callable(session_factory):
        raise TypeError(
            f"session_factory must be callable, got {type(session_factory).__name__}"
        )
    global _session_factory
    _session_factory = session_factory


def get_session_factory() -> Callable[[], Session]:
    """The registered factory.

    Checked at call time, not at decoration time, so ``configure()`` does not
    have to run before the modules that use the decorator are imported.
    """
    if _session_factory is None:
        raise ConfigurationError(
            "No session factory registered.\n"
            "  fix: call txbound.configure(session_factory=SessionLocal) at startup, "
            "before any @independent_transaction function runs."
        )
    return _session_factory


def reset() -> None:
    """Forget the registered factory. For tests."""
    global _session_factory
    _session_factory = None
