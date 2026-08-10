"""Where txbound gets a fresh session from.

``@independent_transaction`` always runs in its own session, so it needs a way
to make one. Register the factories once at startup::

    txbound.configure(session_factory=SessionLocal)

For async decorators, register separately::

    txbound.configure(async_session_factory=AsyncSessionLocal)

Both slots are independent — registering one does not fill the other. A
codebase migrating to async can register the async factory in a different
module or startup phase without losing the synchronous one.

``@transactional`` does not need either — it finds the session in its arguments.
The asymmetry is deliberate: a joining boundary must reuse the caller's session,
an independent one must not.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session

from ._guard import format_message

if TYPE_CHECKING:  # An async-only import, kept out of the runtime path.
    from sqlalchemy.ext.asyncio import AsyncSession


class ConfigurationError(RuntimeError):
    """txbound needs a session factory and none was registered."""


_session_factory: Callable[[], Session] | None = None
_async_session_factory: Callable[[], AsyncSession] | None = None


def configure(
    *,
    session_factory: Callable[[], Session] | None = None,
    async_session_factory: Callable[[], AsyncSession] | None = None,
) -> None:
    """Register the factories ``@independent_transaction`` opens sessions with.

    Two slots, one per world, because the two decorators cannot share a factory
    — ``txbound.asyncio.@independent_transaction`` needs something it can
    ``await``, and the synchronous one needs something it must not.

    Both are optional and at least one is required, which keeps the existing
    single-argument call valid: this is additive, not a signature change. A
    call filling one slot leaves the other alone, so an application migrating
    to async can register them in two places without losing the first.
    """
    if session_factory is None and async_session_factory is None:
        raise TypeError(
            "configure() needs at least one factory: session_factory=... for "
            "the synchronous decorators, async_session_factory=... for "
            "txbound.asyncio."
        )
    global _session_factory, _async_session_factory
    if session_factory is not None:
        if not callable(session_factory):
            raise TypeError(
                "session_factory must be callable, got "
                f"{type(session_factory).__name__}"
            )
        _reject_scoped_session(session_factory, slot="session_factory")
        _session_factory = session_factory
    if async_session_factory is not None:
        if not callable(async_session_factory):
            raise TypeError(
                "async_session_factory must be callable, got "
                f"{type(async_session_factory).__name__}"
            )
        _reject_scoped_session(async_session_factory, slot="async_session_factory")
        _async_session_factory = async_session_factory


# Both registries memoize rather than build: they hand back the *same* session
# for every call within a context. Names, not classes — see
# ``_scoped_registry_name`` for why they are not imported.
_SCOPED_REGISTRY_CLASSES = {
    "scoped_session": "sessionmaker(bind=engine)",
    "async_scoped_session": "async_sessionmaker(bind=engine)",
}


def _scoped_registry_name(factory: object) -> str | None:
    """Name of the scoped-registry class this factory is, or ``None``.

    Matched by walking the MRO for the class name, the technique
    ``_guard.is_async_session`` uses and for the same reason: importing
    ``async_scoped_session`` would put ``sqlalchemy.ext.asyncio`` on the import
    path of the synchronous half of this package, which must keep working for a
    caller who never installed greenlet. Walking by name also catches a
    subclass of either registry, which an ``isinstance`` against the concrete
    class would too but a ``type(...) is`` check would not.
    """
    for cls in type(factory).__mro__:
        if cls.__name__ in _SCOPED_REGISTRY_CLASSES and cls.__module__.startswith(
            "sqlalchemy."
        ):
            return cls.__name__
    return None


def _reject_scoped_session(factory: object, *, slot: str) -> None:
    """Refuse a ``scoped_session``/``async_scoped_session`` at registration.

    ``@independent_transaction`` already refuses one of these at call time, but
    only when the session the registry hands back is *detectably* in use — and
    that depends on ordering. An independent transaction that runs before
    anything else has taken the scoped session gets one that looks brand new,
    commits it and closes it, and the request handler then receives that very
    object back from the registry. "Always a separate session" quietly did not
    happen, and nothing said so.

    Registration is the one moment where the answer does not depend on what ran
    first, so the documented rule ("both raise ``ConfigurationError``") becomes
    the real one by being enforced here. The call-time check stays: it is the
    one that catches a factory that memoizes without being one of these two
    classes.

    Either registry is refused in either slot. A ``scoped_session`` in the async
    slot is already wrong for a second reason, but "you registered a scoped
    registry" is the mistake worth naming first.
    """
    name = _scoped_registry_name(factory)
    if name is None:
        return
    raise ConfigurationError(
        format_message(
            f"{slot}={name}(...) hands back the caller's own session on "
            "every call within a context, so @independent_transaction would "
            "share the caller's session and transaction instead of opening a "
            "separate one — which is the entire point of REQUIRES_NEW. Its "
            "commit would commit the caller's uncommitted work, and the "
            "caller's rollback would take its own write down with it.",
            "Register a factory that builds a new session on every call: "
            f"txbound.configure({slot}={_SCOPED_REGISTRY_CLASSES[name]}).",
            "Keep using the scoped registry in the entrypoint that hands "
            "sessions to @transactional — nothing about that changes. Only "
            "txbound.configure() needs a factory that builds.",
        )
    )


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


def get_async_session_factory() -> Callable[[], AsyncSession]:
    """The registered async factory.

    Checked at call time, not at decoration time, so ``configure()`` does not
    have to run before the modules that use the decorator are imported.
    """
    if _async_session_factory is None:
        raise ConfigurationError(
            "No async session factory registered.\n"
            "  fix: call txbound.configure(async_session_factory="
            "AsyncSessionLocal) at startup, before any txbound.asyncio "
            "@independent_transaction function runs.\n"
            "  note: the synchronous session_factory slot is separate — "
            "registering one does not fill the other."
        )
    return _async_session_factory


def reset() -> None:
    """Forget both registered factories. For tests."""
    global _session_factory, _async_session_factory
    _session_factory = None
    _async_session_factory = None
