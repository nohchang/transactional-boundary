"""Boundary decorators for ``AsyncSession``.

The vocabulary is the synchronous package's, unchanged — **two decorators x
one ``read_only`` flag** — so there is nothing new to learn beyond ``await``.
What differs is mechanical: the wrapper is an ``async def``, the settling calls
are awaited, and every piece of boundary *state* is read and written through
``session.sync_session``.

That last point is the whole design. ``AsyncSession.info`` is not a copy of its
``sync_session``'s ``info``; it is the same dict. So the decision core in
``txbound._boundary`` — ownership, savepoint isolation, the read-only rules —
runs here unmodified, and the ORM events the runtime guard hangs off fire on
that same Session. Reaching through to it explicitly, rather than relying on
AsyncSession's proxied attributes, also avoids a trap: ``expire_on_commit`` is
**not** proxied, so assigning it on an AsyncSession silently does nothing.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
from collections.abc import Callable
from typing import (
    TYPE_CHECKING,
    Any,
    Concatenate,
    ParamSpec,
    Protocol,
    TypeVar,
    overload,
)

from sqlalchemy import text
from sqlalchemy.orm import Session

from .._boundary import (
    _LOCK_TIMEOUT_UNSET,
    enter_owning,
    enter_read_only_join,
    leave_owning,
    lock_timeout_statement,
    outer_is_writable,
    reject_deferred_body_function,
    reject_leaked_state,
    reject_read_only_pending,
    reject_savepoint_outside_transaction,
    require_session_first_and_keyword_only,
    resolve_ownership,
    restore_writable,
    savepoint_needs_begin_check,
    validate_lock_timeout,
)
from .._config import ConfigurationError, get_async_session_factory
from .._guard import (
    declaration_site,
    format_message,
    install_boundary_guard,
    is_fresh_session,
    looks_like_async_session,
    pending_write_summary,
    shared_connection_pool_name,
)

if TYPE_CHECKING:  # An async-only import, kept out of the runtime path.
    from sqlalchemy.ext.asyncio import AsyncSession

F = TypeVar("F", bound=Callable[..., Any])
# Same reasoning as the synchronous decorator's ParamSpec/Concatenate pair:
# @independent_transaction drops the session from the signature it wraps, so
# expressing that shape needs both.
P = ParamSpec("P")
R = TypeVar("R")
S = TypeVar("S")

_DECORATOR = "txbound.asyncio.@transactional"
_INDEPENDENT_DECORATOR = "txbound.asyncio.@independent_transaction"


@overload
def transactional(fn: F) -> F: ...


@overload
def transactional(*, read_only: bool = ...) -> Callable[[F], F]: ...


def transactional(fn: F | None = None, *, read_only: bool = False) -> Any:
    """This coroutine's body is one transaction.

    Identical in meaning to ``txbound.transactional``: it joins an enclosing
    boundary if one exists (REQUIRED propagation), a joined call runs inside a
    savepoint so a swallowed inner failure erases only the inner's write, and
    ``read_only=True`` commits nothing while making a write inside it raise.
    See the synchronous decorator's docstring for the reasoning behind each of
    those; nothing about them changes here.

    The session is found the same way — ``self.session`` or the positional
    arguments, left to right — but only an ``AsyncSession`` is accepted. A
    plain ``Session`` is rejected with a redirect rather than driven, because
    ``await session.commit()`` on one raises an unrelated ``TypeError`` about
    awaiting ``None``.
    """

    def decorate(func: F) -> F:
        # A generator body is refused for the reason it always was: calling it
        # runs none of the body, so the boundary would commit an empty session
        # and close before any work happened. A coroutine body is the one shape
        # this decorator exists for, hence allow_coroutine.
        reject_deferred_body_function(func, decorator=_DECORATOR, allow_coroutine=True)
        _reject_non_async_function(func, decorator=_DECORATOR)

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            session = resolve_async_session(func, args)
            if not resolve_ownership(
                session.sync_session, func, read_only=read_only
            ):
                async with _joined_boundary(session, func, read_only=read_only):
                    return await func(*args, **kwargs)
            async with _owning_boundary(session, func, read_only=read_only) as commit:
                result = await func(*args, **kwargs)
                await commit()
                return result

        return wrapper  # type: ignore[return-value]

    return decorate(fn) if fn is not None else decorate


@contextlib.asynccontextmanager
async def _joined_boundary(
    session: AsyncSession, func: Callable[..., Any], *, read_only: bool
):
    """The stretch that joins an enclosing boundary — see the synchronous
    ``_joined_boundary`` for why a savepoint, why ``WRITABLE`` is dropped
    *inside* the savepoint rather than before opening it, and what the
    ``savepoint_needs_begin_check`` pair below is refusing.
    """
    state = session.sync_session
    if not outer_is_writable(state):
        yield
        return
    if not read_only:
        if savepoint_needs_begin_check(state):
            # The flush and the checkout are what ``begin_nested()`` does on
            # the next line — see the synchronous shell for why measuring
            # before the flush answered the wrong question. The bind is read
            # off ``sync_session`` (it is the synchronous engine underneath),
            # but the connection has to come through the AsyncSession —
            # reaching for it on ``sync_session`` from a coroutine is the
            # MissingGreenlet error. ``driver_connection`` unwraps aiosqlite's
            # adapter to the same object pysqlite hands back on the sync side,
            # so the shared check sees one shape.
            await session.flush()
            raw = await (await session.connection()).get_raw_connection()
            reject_savepoint_outside_transaction(raw.driver_connection, func)
        async with session.begin_nested():
            yield
        return
    async with session.begin_nested():
        saved = enter_read_only_join(state)
        try:
            yield
            reject_read_only_pending(
                pending_write_summary(state),
                subject="transaction",
                decorator="@transactional(read_only=True)",
            )
        finally:
            # ``restore_writable``, not ``restore``: a join does not change
            # autoflush — the owning boundary did, further out — so putting
            # one back would revert a value this stretch does not own.
            restore_writable(state, saved)


@contextlib.asynccontextmanager
async def _owning_boundary(
    session: AsyncSession, func: Callable[..., Any], *, read_only: bool
):
    """The stretch that owns the boundary.

    Explicit commit/rollback rather than ``session.begin()``, for the reason
    the synchronous version documents: SQLAlchemy autobegins on the first
    query, so ``begin()`` on an already-queried session raises. ``func`` is
    carried for the leaked-state refusal's location, as it is on the
    synchronous side.
    """
    state = session.sync_session
    reject_leaked_state(state, func)
    saved = enter_owning(state, read_only=read_only)

    async def commit() -> None:
        if read_only:
            # Read before the rollback that discards it, raised after — see
            # reject_read_only_pending.
            pending = pending_write_summary(state)
            await session.rollback()
            reject_read_only_pending(
                pending,
                subject="transaction",
                decorator="@transactional(read_only=True)",
            )
            return
        await session.commit()

    try:
        yield commit
    except Exception:
        await session.rollback()
        raise
    finally:
        leave_owning(state, saved)


def resolve_async_session(func: Callable[..., Any], args: tuple) -> AsyncSession:
    """Find the AsyncSession on ``self.session`` or among the positionals.

    Searched left to right for the same reason the synchronous resolver is: on
    a ``classmethod`` the leading positional is ``cls`` and the session sits
    behind it.
    """
    for candidate in args:
        held = getattr(candidate, "session", None)
        # Rejected before either is accepted, so a synchronous Session cannot
        # slip through by sitting one position further along.
        if held is not None:
            _reject_sync_session(held, func)
        _reject_sync_session(candidate, func)
        if held is not None and looks_like_async_session(held):
            return held
        if looks_like_async_session(candidate):
            return candidate
    raise TypeError(
        format_message(
            f"Cannot find an AsyncSession for {func.__qualname__}.",
            "txbound.asyncio.@transactional works on service methods with "
            "self.session, or on coroutines that take an AsyncSession "
            "positionally.",
            "The session must be positional — only positional arguments are "
            "searched, so passing it by keyword (f(session=...)) is invisible "
            "here.",
        )
    )


def _reject_sync_session(obj: object, func: Callable[..., Any]) -> None:
    """A plain ``Session`` handed to an async decorator.

    Left to run, ``await session.commit()`` on one raises ``TypeError: object
    NoneType can't be used in 'await' expression`` from inside this package —
    a message that names neither the mistake nor the fix. It is the mirror of
    the synchronous decorators' AsyncSession rejection, and exists for the same
    reason: the two session types are interchangeable enough to be confused and
    not interchangeable at all where it counts.
    """
    if not isinstance(obj, Session):
        return
    raise TypeError(
        format_message(
            f"{func.__qualname__} received a synchronous Session. "
            "txbound.asyncio needs an AsyncSession.",
            "If this call chain is synchronous, use txbound's @transactional "
            "instead of txbound.asyncio's.",
            "If it is async, build the session with "
            "async_sessionmaker(bind=create_async_engine(url)).",
            where=declaration_site(func),
        )
    )


def _reject_non_async_function(func: Callable[..., Any], *, decorator: str) -> None:
    """A plain ``def`` under an async decorator.

    Caught at decoration time, so it fails at import rather than on the first
    call. Only this direction is new: the reverse — a synchronous decorator on
    an ``async def`` — has been rejected since 0.1.1, where it was silently
    discarding the write.
    """
    if inspect.iscoroutinefunction(func):
        return
    raise TypeError(
        format_message(
            f"{decorator} cannot be applied to {func.__qualname__} — it is "
            "not an async function.",
            "If this function is synchronous, use txbound's @transactional "
            "(from txbound, not txbound.asyncio).",
            "If it should be asynchronous, make it an async def taking an "
            "AsyncSession.",
            where=declaration_site(func),
        )
    )


# --------------------------------------------------------------------------- #
# @independent_transaction — REQUIRES_NEW                                     #
# --------------------------------------------------------------------------- #
# See the synchronous module's comment above its own _IndependentDecorator for
# why the parenthesised form needs a Protocol rather than a plain Callable
# return type, and why this class must sit above the overloads rather than
# between them. The reasoning is unchanged here, including the session type:
# a concrete ``AsyncSession`` in position 0 is what lets a method's ``self``
# fail to match the first overload and fall through to the second, exactly as
# a concrete ``Session`` does on the synchronous side.
class _IndependentDecorator(Protocol):
    @overload
    def __call__(
        self, fn: Callable[Concatenate[AsyncSession, P], R], /
    ) -> Callable[P, R]: ...

    @overload
    def __call__(
        self, fn: Callable[Concatenate[S, AsyncSession, P], R], /
    ) -> Callable[Concatenate[S, P], R]: ...


@overload
def independent_transaction(
    fn: Callable[Concatenate[AsyncSession, P], R], /
) -> Callable[P, R]: ...


@overload
def independent_transaction(
    fn: Callable[Concatenate[S, AsyncSession, P], R], /
) -> Callable[Concatenate[S, P], R]: ...


@overload
def independent_transaction(
    *, read_only: bool = ..., lock_timeout: str | None = ...
) -> _IndependentDecorator: ...


def independent_transaction(
    fn: F | None = None,
    *,
    read_only: bool = False,
    lock_timeout: str | None | object = _LOCK_TIMEOUT_UNSET,
) -> Any:
    """Always runs in a separate AsyncSession and a separate transaction.

    Identical in meaning to the synchronous decorator — writes made here
    survive the caller's rollback, the session is created and supplied by the
    decorator so a caller has no way to share one in, everything else is
    keyword-only, and ``lock_timeout`` bounds lock waits on PostgreSQL. See
    ``txbound._core.independent_transaction`` for why each of those is the way
    it is.
    """
    explicit = lock_timeout is not _LOCK_TIMEOUT_UNSET
    timeout = validate_lock_timeout(lock_timeout, explicit=explicit)

    def decorate(func: F) -> F:
        reject_deferred_body_function(
            func, decorator=_INDEPENDENT_DECORATOR, allow_coroutine=True
        )
        _reject_non_async_function(func, decorator=_INDEPENDENT_DECORATOR)
        is_method = require_session_first_and_keyword_only(func)

        def checked_head(args: tuple) -> tuple:
            allowed = 1 if is_method else 0
            if len(args) != allowed:
                raise TypeError(
                    format_message(
                        f"{func.__qualname__} runs in a separate transaction "
                        "and cannot take positional arguments.",
                        "The decorator supplies the session. Pass everything "
                        "else by keyword.",
                    )
                )
            return args

        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            head = checked_head(args)
            async with _separate_session_boundary(
                timeout, read_only, explicit=explicit, func=func
            ) as (session, commit):
                result = await func(*head, session, **kwargs)
                await commit()
                return result

        return wrapper  # type: ignore[return-value]

    return decorate(fn) if fn is not None else decorate


@contextlib.asynccontextmanager
async def _separate_session_boundary(
    lock_timeout: str | None,
    read_only: bool = False,
    *,
    explicit: bool,
    func: Callable[..., Any],
):
    """Open a separate AsyncSession and become the boundary owner for it."""
    session = get_async_session_factory()()
    # Before any boundary state is stamped onto it — the mirror of the
    # synchronous decorator rejecting an AsyncSession at the same point.
    _reject_sync_session(session, func)
    state = session.sync_session
    if not is_fresh_session(state):
        raise ConfigurationError(
            format_message(
                "The registered async_session_factory returned a session that "
                "is already in use — @independent_transaction needs a brand "
                "new one.",
                "The likely cause is registering an async_scoped_session with "
                "txbound.configure(). Those return the same session on every "
                "call within a context, so @independent_transaction ends up "
                "sharing the caller's own session and transaction instead of "
                "opening a separate one — which is the entire point of "
                "REQUIRES_NEW.",
                "Register an async_sessionmaker (or any factory that builds a "
                "new AsyncSession on every call) instead: "
                "txbound.configure(async_session_factory=async_sessionmaker("
                "bind=engine)).",
            )
        )
    shared_pool = shared_connection_pool_name(state)
    if shared_pool is not None:
        await session.close()
        raise ConfigurationError(
            format_message(
                f"@independent_transaction cannot run on a {shared_pool}: it "
                "hands out one shared connection, so this 'separate' session "
                "would sit on the caller's own transaction and its commit "
                "would commit the caller's uncommitted work too.",
                "This is usually a test setup. Point the tests that exercise "
                "@independent_transaction at a file-backed database "
                "(sqlite+aiosqlite:///./test.db) or a real one, instead of an "
                "in-memory URL (sqlite+aiosqlite://), which defaults to "
                "StaticPool.",
                "In production, use the default pool — "
                "create_async_engine(url, pool_size=...) — so every session "
                "checks out its own connection.",
                where=declaration_site(func),
            )
        )
    install_boundary_guard(session)
    saved = enter_owning(state, read_only=read_only)
    # On ``sync_session``, not on the AsyncSession: AsyncSession has no
    # expire_on_commit attribute at all, so setting it there would silently do
    # nothing and every entity this returns would raise DetachedInstanceError
    # on the caller's first attribute access.
    state.expire_on_commit = False

    async def commit() -> None:
        if read_only:
            pending = pending_write_summary(state)
            await session.rollback()
            reject_read_only_pending(
                pending,
                subject="independent transaction",
                decorator="@independent_transaction",
            )
            return
        await session.commit()

    try:
        # stacklevel=5, not the sync default of 6 — this call path has one
        # fewer frame between here and the caller (no _apply_lock_timeout
        # equivalent). See lock_timeout_statement's docstring for the count.
        statement = lock_timeout_statement(
            state, lock_timeout, explicit=explicit, stacklevel=5
        )
        if statement is not None:
            await session.execute(text(statement))
        yield session, commit
    except Exception:
        await session.rollback()
        raise
    finally:
        leave_owning(state, saved)
        await session.close()
