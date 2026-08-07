"""Boundary decorators.

The vocabulary is **two decorators x one ``read_only`` flag**. The two axes
are orthogonal, so there is nothing to memorize about combinations — the
decorator decides where the session comes from, and the flag decides whether
anything gets committed:

- ``@transactional`` (write): joins an enclosing boundary if one exists
  (REQUIRED propagation). ``read_only=True``: commits nothing; a write
  inside it raises.
- ``@independent_transaction`` (write): always opens a separate session
  (REQUIRES_NEW). ``read_only=True``: a pure read outside a request.

These decorators enforce that writing outside a declared boundary raises
``BoundaryError`` — see ``_guard.py`` for that half of the contract.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import re
import warnings
from collections.abc import Callable
from typing import Any, Concatenate, ParamSpec, Protocol, TypeVar, overload

from sqlalchemy.orm import Session

from ._config import ConfigurationError, get_session_factory
from ._guard import (
    DEPTH,
    WRITABLE,
    BoundaryError,
    boundary_depth,
    format_message,
    install_boundary_guard,
    is_async_session,
    is_fresh_session,
    is_read_only_entrypoint,
    looks_like_session,
    pending_write_summary,
    shared_connection_pool_name,
)

F = TypeVar("F", bound=Callable[..., Any])
# ``@independent_transaction`` is the one decorator here that *changes* the
# signature it wraps: it supplies the session, so the session parameter is
# gone from the caller's view. ParamSpec + Concatenate is what expresses
# "drop the leading Session, keep everything else exactly as it was".
P = ParamSpec("P")
R = TypeVar("R")
S = TypeVar("S")


# The overloads exist so a decorated function keeps its signature. Without
# them the decorator returns ``Any``, every decorated call silently loses
# type checking, and the parenthesised form (``@transactional(read_only=
# True)``) is an outright error under ``mypy --strict``
# ("untyped decorator makes function untyped"). This package ships
# ``py.typed`` and is aimed at codebases that type-check, so erasing their
# types would take away with one hand what the static checker gives with the
# other.
@overload
def transactional(fn: F) -> F: ...


@overload
def transactional(*, read_only: bool = ...) -> Callable[[F], F]: ...


def transactional(fn: F | None = None, *, read_only: bool = False) -> Any:
    """This function's body is one transaction.

    The session is looked up from ``self.session`` (a service method) or from
    the positional arguments, searched left to right. Searching past the first
    is what makes a ``classmethod`` work: there the leading positional is
    ``cls``, and the session the caller passed sits behind it.

    If a boundary already exists further out, this **joins** it — only the
    outermost boundary commits. That is what lets two services compose
    without the first one committing early and leaving a partial write
    behind. If a separate transaction is genuinely needed, use
    ``@independent_transaction`` instead.

    A joined (inner) call runs **inside a savepoint**. So if the inner call
    fails and the outer one swallows the exception, only what the inner call
    wrote disappears — the outer's work survives. "The outer swallowed the
    inner's failure" does not become "the inner's partial write got
    committed".

    Note for Spring users: this is where the behaviour differs from Spring's
    REQUIRED, which opens no savepoint (that is NESTED there) — in Spring, a
    swallowed inner failure marks the whole transaction rollback-only and the
    outer commit raises ``UnexpectedRollbackException``. Here the inner's
    write is erased and the outer commits normally.

    ``read_only=True`` commits nothing, and a write inside it raises
    ``BoundaryError``. A write that strayed into a read path fails during
    development instead of quietly vanishing. This holds whether the call
    owns the boundary or joins one further out — a joined ``read_only=True``
    call drops the session's writable flag for its own stretch and restores
    the outer's value once it returns, so joining a write boundary does not
    inherit its writability (see ``_joined_boundary``).

    A session that its entrypoint marked read-only (a read HTTP method's
    request, say) cannot open a write boundary at all — that raises
    ``BoundaryError`` too. Once committed, a record like that can't be
    undone, so this cuts the write off before the commit
    (``mark_read_only_entrypoint``).
    """

    def decorate(func: F) -> F:
        _reject_deferred_body_function(func)

        def prepare(args: tuple) -> tuple[Session, bool]:
            """Resolve the session and decide "am I the owner?"."""
            session = resolve_session(func, args)
            if not read_only and is_read_only_entrypoint(session):
                raise BoundaryError(
                    format_message(
                        "Cannot open a write transaction on a session its "
                        "entrypoint declared read-only "
                        "(mark_read_only_entrypoint).",
                        "If this only reads, use "
                        "@transactional(read_only=True).",
                        "If it must write, stop marking this entrypoint "
                        "read-only — for HTTP that usually means moving the "
                        "work out of a GET/HEAD/OPTIONS handler.",
                        "If a read-only entrypoint genuinely must record "
                        "something, use @independent_transaction.",
                        where=func.__qualname__,
                    )
                )
            if boundary_depth(session) > 0:
                if not read_only and not session.info.get(WRITABLE):
                    raise BoundaryError(
                        format_message(
                            "Cannot open a write transaction inside a "
                            "read-only transaction.",
                            "Drop read_only from the enclosing boundary.",
                            "If the outer boundary is correctly read-only, "
                            "move this call outside it.",
                            where=func.__qualname__,
                        )
                    )
                return session, False
            return session, True

        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            session, is_owner = prepare(args)
            if not is_owner:
                with _joined_boundary(session, func, read_only=read_only):
                    return func(*args, **kwargs)
            with _owning_boundary(session, read_only=read_only) as commit:
                result = func(*args, **kwargs)
                commit()
                return result

        return wrapper  # type: ignore[return-value]

    return decorate(fn) if fn is not None else decorate


@contextlib.contextmanager
def _joined_boundary(session: Session, func: Callable[..., Any], *, read_only: bool):
    """The stretch that joins an enclosing boundary. A failure rolls back
    **only that stretch**.

    A joined call does not commit. So if the inner call fails and the outer
    one swallows the exception, the inner's partial write would otherwise
    ride out on the outer's commit. A savepoint stops that — wrapping the
    inner stretch in a savepoint makes a failure there erase **exactly what
    the inner call wrote**.

    Why a savepoint — trying to decide this by counting "did the inner call
    actually write?" is always wrong. An inner read can trigger ``autoflush``
    and flush the **outer's** pending writes, so counting write events can't
    tell which writes are the inner's and which are the outer's. A savepoint
    draws the boundary **structurally** instead of by counting, so this
    ambiguity never arises.

    ``begin_nested()`` flushes the outer's pending writes **before** opening
    the savepoint (a SQLAlchemy guarantee). So the outer's work sits outside
    the savepoint, and rolling back the inner does not take it down too. A
    side effect is that the outer's row locks are acquired a little earlier —
    the same trade-off a write boundary's ``autoflush=True`` makes.

    ``read_only=True`` here means the same thing it does at the top of the
    boundary: nothing this stretch does gets committed, and a write inside it
    raises. ``WRITABLE`` is what ``_reject_if_outside_boundary`` (in
    ``_guard.py``) checks, and it is a **session-global** flag — a joined
    call does not own it, it only inherits whatever the outermost boundary
    last set. Left alone, a read-only join inside a write boundary would
    inherit ``WRITABLE=True`` from that outer boundary and its writes would
    look exactly as legitimate as the outer's own. So this drops ``WRITABLE``
    for the duration of a read-only join and restores the outer's value on
    the way out — the flag becomes accurate for the stretch it actually
    describes instead of only for the outermost one.

    No savepoint is opened when the *outer* is not writable — there is
    nothing to roll back on a transaction that cannot write, whether or not
    this particular call also asked for ``read_only``. (A non-read-only call
    reaching here with a non-writable outer would already have been rejected
    by ``prepare``'s own read-only-boundary check, before ``_joined_boundary`` is ever
    entered.)
    """
    outer_writable = bool(session.info.get(WRITABLE)) and isinstance(session, Session)
    if not outer_writable:
        # Either the whole enclosing stack is already read-only, or session
        # is a stand-in (a mock in a unit test) — there is no write to
        # isolate, so run as-is.
        yield
        return

    if not read_only:
        with session.begin_nested():
            yield
        return

    previous_writable = session.info.get(WRITABLE)
    # WRITABLE flips to False *inside* the `with` block, after
    # begin_nested() has done its own pre-savepoint flush (see the
    # docstring above) — not before entering it. That flush is of the
    # outer's own pending, legitimate writes; flipping the flag first would
    # make the guard see that flush happen while WRITABLE is already False
    # and reject the outer's own write as if it were this stretch's.
    with session.begin_nested():
        session.info[WRITABLE] = False
        try:
            yield
            # A write with no intervening flush (session.add() alone) never
            # reaches the guard's before_flush event, so it can sit in
            # session.new/dirty without ever raising — the same shape
            # _owning_boundary's own read-only commit() already guards against
            # (see there for why). Left unchecked here, this savepoint's
            # clean RELEASE on the way out would let that state ride along
            # to the outer's eventual commit.
            pending = pending_write_summary(session)
            if pending:
                raise BoundaryError(
                    format_message(
                        "A read-only transaction left uncommitted changes: "
                        f"{pending}",
                        "If the change is correct, drop read_only from "
                        "@transactional(read_only=True).",
                        "If this should only read, remove the "
                        "session.add/delete calls.",
                    )
                )
        finally:
            session.info[WRITABLE] = previous_writable


@contextlib.contextmanager
def _owning_boundary(session: Session, *, read_only: bool):
    """The stretch that owns the boundary. Calls the ``commit`` it hands out
    once the body finishes.

    Uses explicit commit/rollback instead of ``session.begin()``. SQLAlchemy
    2.0 autobegins a transaction on the first query, so calling ``begin()``
    on a session the entrypoint (or earlier code) already queried raises "A
    transaction is already begun". ``commit()`` finalizes an implicitly
    begun transaction fine, so this dead end does not exist for it.
    """
    # The guard in _guard.py only sees writes that reach the database (a
    # flush, a Core/text DML execute). A session.add() that is never flushed
    # produces no event at all — it sits in session.new, invisible to the
    # guard, until *something* flushes this session. If that something is
    # this boundary turning autoflush on, the orphaned add() commits right
    # alongside this boundary's own legitimate write, and it does so with no
    # error at any point. This boundary did not create that state and has no
    # way to tell "was this meant to be part of me" from "this leaked in from
    # outside" — so it refuses to open over it rather than guessing. Checked
    # here (not disposed of) because unlike the guard's rejection, this state
    # was never declared illegitimate — it is not this boundary's call to
    # discard someone else's pending work, only to decline owning it.
    pending = pending_write_summary(session)
    if pending:
        raise BoundaryError(
            format_message(
                "This session already has uncommitted changes from outside "
                f"this boundary: {pending}.",
                "A boundary only commits work done inside it. Flush or "
                "roll back the session before opening a new boundary on it.",
                "If this state belongs to an enclosing boundary, this "
                "function is being called incorrectly as the top-level "
                "entry point — call it from inside that boundary instead.",
            )
        )
    previous_autoflush = session.autoflush
    previous_writable = session.info.get(WRITABLE, False)
    session.info[DEPTH] = boundary_depth(session) + 1
    session.info[WRITABLE] = not read_only
    # In a write boundary, let "write then immediately read" work without an
    # explicit flush. Values the DB assigns (sequence ids, server defaults)
    # still need a flush().
    session.autoflush = not read_only

    def commit() -> None:
        if read_only:
            # Nothing a read path left behind gets committed. The event
            # guard catches writes that reach the DB (a flush, core DML),
            # but ``session.add()`` with no flush in between never reaches
            # the DB, so the guard never sees it — a read-only boundary has
            # autoflush off, so this shape actually happens. Left alone, it
            # would just vanish on rollback, so check for it here and fail
            # loudly instead.
            pending = pending_write_summary(session)
            session.rollback()
            if pending:
                raise BoundaryError(
                    format_message(
                        "A read-only transaction left uncommitted changes: "
                        f"{pending}",
                        "If the change is correct, drop read_only from "
                        "@transactional(read_only=True).",
                        "If this should only read, remove the "
                        "session.add/delete calls.",
                    )
                )
            return
        # If commit() itself fails (a constraint violation, say), the except
        # clause below also catches that and rolls back — the session is
        # never handed back to its entrypoint in a "needs rollback" state.
        session.commit()

    try:
        yield commit
    except Exception:
        session.rollback()
        raise
    finally:
        session.info[DEPTH] = boundary_depth(session) - 1
        session.info[WRITABLE] = previous_writable
        session.autoflush = previous_autoflush


def resolve_session(func: Callable[..., Any], args: tuple) -> Session:
    """Find the session on ``self.session`` or among the positional arguments.

    Positional arguments are searched **in order**, and the first one that is
    a session (or that carries one on ``.session``) wins. Stopping at
    ``args[0]`` would have meant ``@transactional`` silently did not work on a
    ``classmethod``: there ``args[0]`` is ``cls``, and the session the caller
    passed sits at ``args[1]``. ``@independent_transaction`` already accepts
    that shape — it looks for a leading ``self``/``cls`` explicitly — so
    stopping short here made the two decorators disagree about a shape only
    one of them had a reason to reject.

    Scanning further is safe rather than merely convenient: the search accepts
    only something that already passes ``looks_like_session``, so a wider
    search cannot start accepting non-sessions, and the precedence is
    unchanged for every shape that already resolved at ``args[0]``.
    """
    for candidate in args:
        held = getattr(candidate, "session", None)
        # Rejected before either is accepted, so an AsyncSession never slips
        # through by sitting a position further along than it used to.
        if held is not None:
            _reject_async_session(held, func)
        _reject_async_session(candidate, func)
        if held is not None and looks_like_session(held):
            return held
        if looks_like_session(candidate):
            return candidate
    raise TypeError(
        format_message(
            f"Cannot find a session for {func.__qualname__}.",
            "@transactional works on service methods with self.session, or "
            "on functions that take a Session positionally.",
            "The session must be positional — only positional arguments are "
            "searched, so passing it by keyword (f(session=...)) is invisible "
            "here.",
        )
    )


def _reject_async_session(obj: object, func: Callable[..., Any]) -> None:
    """AsyncSession passes ``looks_like_session`` — it has ``info``,
    ``commit``, and ``rollback`` too. But both decorators' ``commit()`` call
    ``session.commit()`` without ``await``, which on an ``AsyncSession``
    just returns an unawaited coroutine and commits nothing — silently,
    except for a ``RuntimeWarning`` most applications never surface.

    Async is not supported this release, so this is rejected here — in
    ``resolve_session`` before a boundary ever opens on it, and in
    ``_separate_session_boundary`` before it is stamped with any boundary state at all.
    """
    if not is_async_session(obj):
        return
    raise NotImplementedError(
        format_message(
            f"{func.__qualname__} received an AsyncSession. AsyncSession is "
            "not supported in this release — only a synchronous Session is.",
            "Support for AsyncSession is planned for a following release.",
            "For now, use a synchronous Session (sessionmaker(bind=engine)) "
            "here, and run it off the event loop (asyncio.to_thread, or a "
            "sync worker) if the rest of your call chain is async.",
            where=func.__qualname__,
        )
    )


def _reject_deferred_body_function(
    func: Callable[..., Any], *, decorator: str = "@transactional"
) -> None:
    """Reject a function whose body does not run when it is called.

    Three kinds share one failure. Calling a generator function, an async
    generator function, or an ``async def`` does not execute the body — it
    hands back a generator or a coroutine, and the body runs later, on the
    caller's schedule. A boundary wrapped around *that call* therefore commits
    (or rolls back) an empty session and closes immediately, and the body —
    where the reads and writes actually are — runs entirely after the boundary
    is gone. Nothing raises anywhere. The call returns what looks like a
    successful result and the write is simply lost.

    Named for the shared property rather than for generators, because
    ``async def`` was the case the old name did not cover and the omission was
    invisible: a plain coroutine function reports ``False`` from *both*
    ``isgeneratorfunction`` and ``isasyncgenfunction``, so it fell straight
    through the check into exactly the silent loss described above.

    Caught at decoration time, so this fails at import rather than the first
    time the function is called.
    """
    if inspect.isasyncgenfunction(func):
        kind, article = "async generator function", "an"
    elif inspect.isgeneratorfunction(func):
        kind, article = "generator function", "a"
    elif inspect.iscoroutinefunction(func):
        raise TypeError(
            format_message(
                f"{decorator} cannot be applied to {func.__qualname__} — it "
                "is an async function.",
                "Calling an async function does not run its body; it returns "
                "a coroutine. The boundary commits an empty session and "
                "closes before the body — the part that does the work — ever "
                "runs, so the write is lost with no error anywhere.",
                "AsyncSession is not supported in this release. Move the "
                "database work into a synchronous function, put "
                f"{decorator} on that function, and call it from your async "
                "code with asyncio.to_thread(...).",
                "Async boundaries are planned for the next release.",
                where=func.__qualname__,
            )
        )
    else:
        return
    raise TypeError(
        format_message(
            f"{decorator} cannot be applied to {func.__qualname__} — it is "
            f"{article} {kind}.",
            "Calling a generator function does not run its body; it only "
            "returns a generator object. A boundary around that call "
            "commits an empty session and returns before the body — the "
            "part that actually does the work — ever runs.",
            f"Put the boundary around each step instead: call a "
            f"{decorator}-decorated helper from inside the generator's "
            "loop, or make this function eager (build and return a list) so "
            "the boundary actually wraps its execution.",
            where=func.__qualname__,
        )
    )


# --------------------------------------------------------------------------- #
# @independent_transaction — REQUIRES_NEW                                     #
# --------------------------------------------------------------------------- #
# "3s" is the default, but we must be able to tell "the user typed 3s" from
# "the user typed nothing" — only the first deserves a warning when the
# dialect cannot honour it.
_LOCK_TIMEOUT_DEFAULT = "3s"
_LOCK_TIMEOUT_UNSET = object()
# What PostgreSQL accepts for lock_timeout: an integer (milliseconds) or a
# number with a unit. Anything else is rejected before it can reach the
# interpolated SET LOCAL statement in _apply_lock_timeout.
_LOCK_TIMEOUT_FORMAT = re.compile(r"\d+(\.\d+)? ?(us|ms|s|min|h|d)?")


# The parenthesised form has to accept the same two shapes the bare form does.
# A plain ``Callable[[...], ...]`` return type can only describe one of them,
# and a third module-level overload would not help: both would match the same
# ``independent_transaction(read_only=True)`` call, so the first would always
# win and a method would be checked against the function shape. Returning a
# Protocol moves the choice to where the decorator is *applied*, which is the
# point at which the two shapes are actually distinguishable.
#
# Defined above the overloads, not between them: mypy requires an overload
# series to be consecutive, and a class body in the middle silently splits it
# — the trailing overloads stop being registered at all.
class _IndependentDecorator(Protocol):
    @overload
    def __call__(
        self, fn: Callable[Concatenate[Session, P], R], /
    ) -> Callable[P, R]: ...

    @overload
    def __call__(
        self, fn: Callable[Concatenate[S, Session, P], R], /
    ) -> Callable[Concatenate[S, P], R]: ...


# Two shapes reach here, and the decorator removes the session from both.
# A plain function ``(session, *, ...)`` becomes ``(*, ...)``; a method
# ``(self, session, *, ...)`` becomes ``(self, *, ...)``. The function
# overload is listed first: a method's ``self`` is not a ``Session``, so it
# cannot match the first form, while a plain function has too few positional
# parameters to match the second.
@overload
def independent_transaction(
    fn: Callable[Concatenate[Session, P], R], /
) -> Callable[P, R]: ...


@overload
def independent_transaction(
    fn: Callable[Concatenate[S, Session, P], R], /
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
    """Always runs in a separate session and a separate transaction (Spring's
    REQUIRES_NEW).

    Writes made here survive an outer rollback. That is what you record
    failure reasons with — "a write that must survive the rollback caused by
    the failure it is recording" is exactly this shape.

    ``read_only=True`` means the same thing it does on ``@transactional`` —
    nothing gets committed, and a write inside it raises ``BoundaryError``. A
    spot that only **reads**, outside of a request (a scheduler's due-date
    lookup, a background handler's rate lookup), has no reason to open a
    writable transaction. The flag carries the same meaning on both
    decorators, so there is nothing extra to remember.

    **A read-only call must return values only.** The session ends with a
    rollback and closes right after, so returning an ORM entity means the
    caller hits ``DetachedInstanceError`` the moment it touches an attribute.
    (The write side can return a committed entity because
    ``expire_on_commit=False``.)

    SQLAlchemy cannot hold two transactions on one session, so it cannot park
    the outer one the way JPA can. **It has to be a separate session — which
    means a separate connection** — and three things follow from that.

    1. The identity map differs → an ORM object loaded outside must not be
       used in here.
    2. The outer's uncommitted rows are invisible in here.
    3. Updating a row the outer already holds a lock on is a **deadlock**.

    1 and 2 are blocked by the signature — this decorator creates the session
    and supplies it as the first argument, and everything else is
    keyword-only. There is no shape in which a caller passes a session in, so
    a session can never be shared. Not accepting an ORM model as a keyword
    argument is a separate, static concern — outside what this decorator can
    enforce at runtime.

    3 cannot be caught statically, so this fails fast instead — ``lock_timeout``
    cuts a lock wait off with a clear lock error instead of hanging until the
    connection pool times out. Only PostgreSQL can honour it; passing an
    explicit value on another dialect raises a ``UserWarning`` instead of
    silently doing nothing, so a caller never believes they have a bound on
    lock waits when they do not. The default is quiet on every dialect — it
    was never a choice the caller made.

    ``lock_timeout=None`` turns that limit off. This exists because some paths
    **intentionally need to wait** — a batch job serializing across instances
    with ``pg_advisory_xact_lock``, for instance. PostgreSQL's ``lock_timeout``
    also applies to advisory lock waits, so leaving it on would cancel the
    second runner instead of letting it wait its turn. The "fail fast" path
    (hot-path recording) and the "must wait" path (batch serialization) are
    not lumped under the same default.
    """
    explicit = lock_timeout is not _LOCK_TIMEOUT_UNSET
    timeout: str | None = _LOCK_TIMEOUT_DEFAULT if not explicit else lock_timeout  # type: ignore[assignment]
    # The value is interpolated into ``SET LOCAL lock_timeout = '...'`` (the
    # statement takes no bind parameters), so only a plain duration may pass.
    # Checked at decoration time: a typo fails at import, not on the first
    # contended lock in production.
    if explicit and timeout is not None:
        if not isinstance(timeout, str) or not _LOCK_TIMEOUT_FORMAT.fullmatch(timeout):
            raise ValueError(
                f"lock_timeout={timeout!r} is not a duration. Use a number "
                "with an optional unit — '3s', '500ms', '1min' — or None "
                "for no limit."
            )

    def decorate(func: F) -> F:
        _reject_deferred_body_function(func, decorator="@independent_transaction")
        is_method = _require_session_first_and_keyword_only(func)

        def checked_head(args: tuple) -> tuple:
            """Validate the positional arguments the caller passed and return
            only the leading part (``self``, if any)."""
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
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            head = checked_head(args)
            with _separate_session_boundary(
                timeout, read_only, explicit=explicit, func=func
            ) as (session, commit):
                result = func(*head, session, **kwargs)
                commit()
                return result

        return wrapper  # type: ignore[return-value]

    return decorate(fn) if fn is not None else decorate


@contextlib.contextmanager
def _separate_session_boundary(
    lock_timeout: str | None,
    read_only: bool = False,
    *,
    explicit: bool,
    func: Callable[..., Any],
):
    """Open a separate session and become the boundary owner for it."""
    session = get_session_factory()()
    _reject_async_session(session, func)
    if not is_fresh_session(session):
        raise ConfigurationError(
            format_message(
                "The registered session_factory returned a session that is "
                "already in use — @independent_transaction needs a brand "
                "new one.",
                "The likely cause is registering a scoped_session (or "
                "async_scoped_session) with txbound.configure(). Those "
                "return the same session on every call within a context, so "
                "@independent_transaction ends up sharing the caller's own "
                "session and transaction instead of opening a separate one "
                "— which is the entire point of REQUIRES_NEW.",
                "Register a sessionmaker (or any factory that builds a new "
                "Session on every call) instead: "
                "txbound.configure(session_factory=sessionmaker(bind=engine)).",
            )
        )
    # A fresh session is not enough — it must also land on its own connection.
    # See ``shared_connection_pool_name`` for what these pools do to a
    # REQUIRES_NEW commit. Closed first: this session is ours (it passed
    # ``is_fresh_session``), so unlike the scoped_session rejection above there
    # is no caller still holding it.
    shared_pool = shared_connection_pool_name(session)
    if shared_pool is not None:
        session.close()
        raise ConfigurationError(
            format_message(
                f"@independent_transaction cannot run on a {shared_pool}: it "
                "hands out one shared connection, so this 'separate' session "
                "would sit on the caller's own transaction and its commit "
                "would commit the caller's uncommitted work too.",
                "This is usually a test setup. Point the tests that exercise "
                "@independent_transaction at a file-backed database "
                "(sqlite:///./test.db) or a real one, instead of an in-memory "
                "SQLite URL (sqlite://) or poolclass=StaticPool.",
                "In production, use the default pool — "
                "create_engine(url, pool_size=...) — so every session checks "
                "out its own connection.",
                where=func.__qualname__,
            )
        )
    install_boundary_guard(session)
    session.info[DEPTH] = boundary_depth(session) + 1
    session.info[WRITABLE] = not read_only
    session.autoflush = not read_only
    # This session closes when the function returns. With the default
    # (expire_on_commit=True), the attributes of whatever gets returned would
    # expire at commit, and touching them after the session closes raises
    # DetachedInstanceError. An independent transaction exists to hand a value
    # back to a caller that has no session of its own, so this is off.
    session.expire_on_commit = False

    def commit() -> None:
        if read_only:
            # Nothing a read path left behind gets committed. If
            # session.add() is never followed by a flush, it never reaches
            # the DB and the guard never sees it (a read-only session has
            # autoflush off), so check for it here and fail loudly instead of
            # letting it silently vanish on rollback.
            pending = pending_write_summary(session)
            session.rollback()
            if pending:
                raise BoundaryError(
                    format_message(
                        "A read-only independent transaction left "
                        f"uncommitted changes: {pending}",
                        "If the change is correct, drop read_only from "
                        "@independent_transaction.",
                        "If this should only read, remove the "
                        "session.add/delete calls.",
                    )
                )
            return
        session.commit()

    try:
        _apply_lock_timeout(session, lock_timeout, explicit=explicit)
        yield session, commit
    except Exception:
        session.rollback()
        raise
    finally:
        session.info[DEPTH] = boundary_depth(session) - 1
        session.info[WRITABLE] = False
        session.close()


def _apply_lock_timeout(
    session: Session, lock_timeout: str | None, *, explicit: bool
) -> None:
    """Limit lock waits on PostgreSQL.

    ``None`` applies no limit — some paths exist specifically to wait for a
    lock, such as serialising batch runs behind an advisory lock.

    Other dialects cannot honour this. Passing through in silence would leave
    a caller believing they have a bound on lock waits when they do not, so
    an explicitly requested timeout says so. A default the caller never chose
    stays quiet.
    """
    if lock_timeout is None:
        return
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        if explicit:
            warnings.warn(
                f"lock_timeout={lock_timeout!r} has no effect on the "
                f"{bind.dialect.name!r} dialect; only postgresql is "
                "supported. Remove it, or expect no bound on lock waits "
                "here.",
                UserWarning,
                stacklevel=5,
            )
        return
    from sqlalchemy import text

    session.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout}'"))


def _require_session_first_and_keyword_only(func: Callable[..., Any]) -> bool:
    """Enforce the ``(session, *, ...)`` shape — checked at import time.

    For a method, that is ``(self, session, *, ...)``. Either way, **there is
    no place for a caller to pass a session in** — that is the whole point of
    this check. A shared-session shape that cannot even be written down means
    the mistake of passing in an ORM object from a different identity map, or
    reading an outer uncommitted row, cannot happen in the first place.

    Returns whether ``func`` is a method.
    """
    params = list(inspect.signature(func).parameters.values())
    is_method = bool(params) and params[0].name in ("self", "cls")
    rest = params[1:] if is_method else params

    if not rest or rest[0].name != "session":
        position = "second" if is_method else "first"
        raise TypeError(
            format_message(
                f"The {position} parameter of @independent_transaction must "
                "be 'session'.",
                f"Rename the {position} parameter of {func.__qualname__} to "
                "'session' — the decorator creates a separate session and "
                "passes it there.",
            )
        )
    # **kwargs is allowed — it cannot be passed positionally, so it does not
    # defeat the purpose (leaving callers no place to pass a session in).
    # *args is not allowed.
    allowed = (inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.VAR_KEYWORD)
    for param in rest[1:]:
        if param.kind not in allowed:
            raise TypeError(
                format_message(
                    f"'{param.name}' in {func.__qualname__} must be "
                    "keyword-only.",
                    f"Change the signature to (session, *, {param.name}, "
                    "...) — so callers cannot miss that this runs in a "
                    "separate session.",
                )
            )
    return is_method
