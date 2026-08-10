"""The boundary's decision core, shared by the synchronous and async decorators.

Almost nothing a boundary does is I/O. In ``_owning_boundary`` the only calls
that touch a database are ``commit()`` and ``rollback()``; everything else
reads or writes ``session.info`` and ``session.autoflush``. That part is what
lives here, and it is portable to the async world **as written**, because
``AsyncSession.info`` is not a copy of its ``sync_session``'s ``info`` -- it is
the same dict object. So an async decorator hands these functions
``session.sync_session`` and gets identical bookkeeping, rather than a parallel
implementation that has to be kept in step.

Sharing this much and no more is deliberate. The decorators' shells stay
separate -- ``def`` versus ``async def``, awaited calls, their own rejection
wording -- because the async world has no ``bulk_*`` shape and needs different
advice in its messages, and folding those together produces conditionals rather
than clarity. What is shared is the part where every boundary defect found so
far actually lived: the decisions. Two copies of that would double the chance
of fixing one and not the other.
"""

from __future__ import annotations

import inspect
import re
import warnings
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from ._config import ConfigurationError
from ._guard import (
    DEPTH,
    WRITABLE,
    BoundaryError,
    boundary_depth,
    declaration_site,
    format_message,
    is_read_only_entrypoint,
    pending_write_summary,
)


@dataclass(frozen=True)
class Saved:
    """The session state a boundary displaced and has to put back.

    Carried as one value rather than two locals so that a shell which forgets
    to restore one of them cannot compile -- ``restore`` takes this or nothing.
    """

    autoflush: bool
    writable: bool


def resolve_ownership(
    session: Session, func: Callable[..., Any], *, read_only: bool
) -> bool:
    """Is this call the owner of the boundary (True) or a joiner (False)?

    Raises rather than answering in the two cases where opening a write
    boundary is illegitimate no matter which decorator asked.
    """
    if not read_only and is_read_only_entrypoint(session):
        raise BoundaryError(
            format_message(
                "Cannot open a write transaction on a session its "
                "entrypoint declared read-only "
                "(mark_read_only_entrypoint).",
                "If this only reads, use @transactional(read_only=True).",
                "If it must write, stop marking this entrypoint read-only — "
                "for HTTP that usually means moving the work out of a "
                "GET/HEAD/OPTIONS handler.",
                "If a read-only entrypoint genuinely must record something, "
                "use @independent_transaction.",
                where=declaration_site(func),
            )
        )
    if boundary_depth(session) > 0:
        if not read_only and not session.info.get(WRITABLE):
            raise BoundaryError(
                format_message(
                    "Cannot open a write transaction inside a read-only "
                    "transaction.",
                    "Drop read_only from the enclosing boundary.",
                    "If the outer boundary is correctly read-only, move this "
                    "call outside it.",
                    where=declaration_site(func),
                )
            )
        return False
    return True


def reject_leaked_state(session: Session, func: Callable[..., Any]) -> None:
    """The guard in _guard.py only sees writes that reach the database (a
    flush, a Core/text DML execute). A session.add() that is never flushed
    produces no event at all — it sits in session.new, invisible to the
    guard, until *something* flushes this session. If that something is
    this boundary turning autoflush on, the orphaned add() commits right
    alongside this boundary's own legitimate write, and it does so with no
    error at any point. This boundary did not create that state and has no
    way to tell "was this meant to be part of me" from "this leaked in from
    outside" — so it refuses to open over it rather than guessing. Checked
    here (not disposed of) because unlike the guard's rejection, this state
    was never declared illegitimate — it is not this boundary's call to
    discard someone else's pending work, only to decline owning it.
    """
    pending = pending_write_summary(session)
    if pending:
        raise BoundaryError(
            format_message(
                "This session already has uncommitted changes from outside "
                f"this boundary: {pending}.",
                "A boundary only commits work done inside it. Flush or roll "
                "back the session before opening a new boundary on it.",
                "If this state belongs to an enclosing boundary, this "
                "function is being called incorrectly as the top-level entry "
                "point — call it from inside that boundary instead.",
                where=declaration_site(func),
            )
        )


def enter_owning(session: Session, *, read_only: bool) -> Saved:
    """Stamp the boundary onto the session and return what to put back.

    ``autoflush`` follows ``read_only`` for the reason the sync decorator
    already documents: in a write boundary "write then immediately read"
    should work without an explicit flush, and in a read-only one nothing
    should reach the database at all.
    """
    saved = Saved(
        autoflush=session.autoflush,
        writable=bool(session.info.get(WRITABLE, False)),
    )
    session.info[DEPTH] = boundary_depth(session) + 1
    session.info[WRITABLE] = not read_only
    session.autoflush = not read_only
    return saved


def leave_owning(session: Session, saved: Saved) -> None:
    session.info[DEPTH] = boundary_depth(session) - 1
    restore(session, saved)


def restore(session: Session, saved: Saved) -> None:
    session.info[WRITABLE] = saved.writable
    session.autoflush = saved.autoflush


def restore_writable(session: Session, saved: Saved) -> None:
    """Put WRITABLE back, and nothing else.

    A join never changes autoflush -- the owning boundary did, further out --
    so restoring one here would revert a value this stretch is not
    responsible for.
    """
    session.info[WRITABLE] = saved.writable


def outer_is_writable(session: Session) -> bool:
    """Is the enclosing boundary writable?

    ``isinstance(session, Session)`` is here because a mock session in a unit
    test is not a real ``Session`` and has no write to isolate — it reads as
    not-writable regardless of what its ``info`` mock returns.
    """
    return bool(session.info.get(WRITABLE)) and isinstance(session, Session)


def enter_read_only_join(session: Session) -> Saved:
    """Drop ``WRITABLE`` for the stretch a read-only join covers.

    Called *inside* the savepoint block, never before it -- see the sync
    ``_joined_boundary``'s comment: ``begin_nested()`` flushes the outer's own
    pending writes on the way in, and flipping the flag first would make the
    guard reject that flush as if it were this stretch's write.
    """
    saved = Saved(
        autoflush=session.autoflush, writable=bool(session.info.get(WRITABLE))
    )
    session.info[WRITABLE] = False
    return saved


# The one dialect whose driver decides for itself when a transaction starts.
# Everything else opens one before the first statement, so a SAVEPOINT there
# always lands inside a transaction and there is nothing to check.
_DEFERRED_BEGIN_DIALECT = "sqlite"

# The remedy, written out so it can be pasted. Assembled from a list because
# ``format_message`` indents only the first line of a fix, and a code block has
# to carry its own indentation past that.
_BEGIN_CONTROL_REMEDY = "\n".join(
    [
        "Take BEGIN control away from the driver, once, where the engine "
        "is created:",
        "",
        '           @event.listens_for(engine, "connect")',
        "           def _disable_driver_begin(dbapi_connection, record):",
        "               dbapi_connection.isolation_level = None",
        "",
        '           @event.listens_for(engine, "begin")',
        "           def _emit_begin(conn):",
        '               conn.exec_driver_sql("BEGIN")',
        "",
    ]
)


def savepoint_needs_begin_check(session: Session) -> bool:
    """Is this a bind whose driver may not have opened a transaction yet?

    Only SQLite's DBAPI defers ``BEGIN`` until it sees DML, so only SQLite can
    reach a ``SAVEPOINT`` with no transaction underneath. Answered from the
    dialect name alone — no connection is checked out — so the check below
    costs a PostgreSQL boundary nothing.

    Read defensively: a session with no bind, or a stand-in in a unit test,
    classifies as "nothing to check" the way ``shared_connection_pool_name``
    does.
    """
    get_bind = getattr(session, "get_bind", None)
    if not callable(get_bind):
        return False
    try:
        bind = get_bind()
    except Exception:
        return False
    dialect = getattr(getattr(bind, "dialect", None), "name", None)
    return dialect == _DEFERRED_BEGIN_DIALECT


def reject_savepoint_outside_transaction(
    driver_connection: Any, func: Callable[..., Any]
) -> None:
    """Refuse to open a savepoint that a RELEASE would turn into a commit.

    pysqlite and aiosqlite do not emit ``BEGIN`` until they see DML. An outer
    ``@transactional`` that has written **nothing at all** before its first
    joined call — a service method that only orchestrates — therefore reaches
    the inner boundary with no transaction open. The ``SAVEPOINT`` is issued in
    autocommit mode, its ``RELEASE`` commits outright, and the outer's rollback
    finds nothing left to undo: the inner's write survives a failure that was
    supposed to erase it, with no error anywhere.

    "Written nothing at all" is the whole of it, and it is narrower than it
    first looks: an outer that queued a single ``session.add()`` is already
    safe, because the flush below starts the transaction for it. The README's
    *Composing services* example is in that safe group — it adds a ``User``
    before it delegates — so this does not refuse the shape that section
    teaches.

    ``in_transaction`` on the driver connection is what separates that from the
    safe cases. It reflects sqlite3's own ``sqlite3_get_autocommit()``, so it
    reports True both when the driver started a transaction itself (the outer
    already wrote) and when an engine-level listener issued an explicit
    ``BEGIN`` — the remedy below — and False in exactly the broken shape. Both
    drivers expose it: pysqlite on its ``Connection``, aiosqlite on the
    ``Connection`` it proxies, which is what ``driver_connection`` hands back
    in either world.

    **Read it after the pre-savepoint flush, not before.** ``begin_nested()``
    flushes the outer's pending ORM state before emitting ``SAVEPOINT``, and it
    is that flush which starts the driver's transaction — so an outer that
    called ``session.add(...)`` without an explicit ``flush()`` is safe, and
    measuring first called it broken. Both shells therefore flush before
    asking. A pending-state summary is not a substitute for the measurement: an
    outer that wrote through Core DML (``session.execute(insert(...))``) has an
    open transaction and *nothing* pending, so inferring from what is pending
    gets that shape backwards.

    Refused rather than worked around. This package already rejects a shared
    connection pool outright instead of letting ``@independent_transaction``
    quietly stop being independent; this is the same class of silent defeat —
    a guarantee the package sells, defeated below the level any of its own
    assertions can see — so it gets the same treatment. Working around it here
    would mean this package taking BEGIN control of an engine it does not own,
    which changes the transaction behaviour of every query the application
    makes through that engine, not only the ones inside a boundary.

    Checked on the **write** arm only. A read-only join writes nothing, so its
    own ``RELEASE`` commits nothing and this message — which is entirely about
    a write surviving a rollback — would not be true of it. The shape a
    read-only-arm check would actually hit is not an application that only
    reads (``outer_is_writable`` turns a read-only join under a read-only outer
    away before this) but a write outer that reads before it writes: the
    ordinary orchestrator, refused for a ``SELECT``. Every path where atomicity
    can be lost still runs through the write arm, and an engine that needs the
    remedy gets it the moment it joins a write boundary — with a message that
    is then accurate.
    """
    if getattr(driver_connection, "in_transaction", True):
        return
    raise ConfigurationError(
        format_message(
            "A joined @transactional boundary opens a SAVEPOINT, and this "
            "SQLite connection has no transaction open to put it in. The "
            "driver does not emit BEGIN until it sees DML, so an outer "
            "boundary that has issued no write of its own yet reaches here "
            "in autocommit mode — and having queried first does not change "
            "that, because a SELECT starts no transaction on this driver. "
            "The SAVEPOINT then lands outside any transaction, its RELEASE "
            "commits outright, and the outer's rollback has nothing left to "
            "undo: the inner call's write survives the failure that was "
            "supposed to erase it.",
            _BEGIN_CONTROL_REMEDY,
            "For an AsyncEngine, listen on engine.sync_engine — Core events "
            "live on the synchronous engine underneath.",
            "PostgreSQL and every other dialect need none of this; their "
            "drivers open the transaction before the first statement.",
            where=declaration_site(func),
        )
    )


def reject_read_only_pending(
    pending: str | None, *, subject: str, decorator: str
) -> None:
    """Refuse to let a read-only boundary end while holding ORM changes.

    Takes the summary rather than the session, because the caller has to read
    it *before* the rollback that discards it and raise *after* -- a helper
    that read the session itself would always find it empty.

    ``session.add()`` with no flush after it never reaches the database, so
    the runtime guard never sees it (a read-only boundary has autoflush off).
    Left alone it would simply vanish at rollback; this is what makes it fail
    loudly instead.
    """
    if not pending:
        return
    raise BoundaryError(
        format_message(
            f"A read-only {subject} left uncommitted changes: {pending}",
            f"If the change is correct, drop read_only from {decorator}.",
            "If this should only read, remove the session.add/delete calls.",
        )
    )


def reject_deferred_body_function(
    func: Callable[..., Any], *, decorator: str, allow_coroutine: bool = False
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

    ``allow_coroutine`` is what the async decorators pass. For them a
    coroutine function is the only accepted shape -- but a generator function
    still is not, and the failure it produces is identical, so they reuse this
    rather than growing a check that would drift from this one.
    """
    if inspect.isasyncgenfunction(func):
        kind, article = "async generator function", "an"
    elif inspect.isgeneratorfunction(func):
        kind, article = "generator function", "a"
    elif inspect.iscoroutinefunction(func) and not allow_coroutine:
        raise TypeError(
            format_message(
                f"{decorator} cannot be applied to {func.__qualname__} — it "
                "is an async function.",
                "Calling an async function does not run its body; it returns "
                "a coroutine. The boundary commits an empty session and "
                "closes before the body — the part that does the work — ever "
                "runs, so the write is lost with no error anywhere.",
                "Use txbound.asyncio instead: from txbound.asyncio import "
                f"{decorator.lstrip('@')} — it takes an AsyncSession and "
                "awaits the body inside the boundary.",
                "If the session here is a synchronous Session, keep this "
                "decorator and move the database work into a def, calling it "
                "with asyncio.to_thread(...).",
                where=declaration_site(func),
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
            where=declaration_site(func),
        )
    )


def require_session_first_and_keyword_only(func: Callable[..., Any]) -> bool:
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


# "3s" is the default, but we must be able to tell "the user typed 3s" from
# "the user typed nothing" — only the first deserves a warning when the
# dialect cannot honour it.
_LOCK_TIMEOUT_DEFAULT = "3s"
_LOCK_TIMEOUT_UNSET: Any = object()
# What PostgreSQL accepts for lock_timeout: an integer (milliseconds) or a
# number with a unit. Anything else is rejected before it can reach the
# interpolated SET LOCAL statement in lock_timeout_statement.
_LOCK_TIMEOUT_FORMAT = re.compile(r"\d+(\.\d+)? ?(us|ms|s|min|h|d)?")


def validate_lock_timeout(
    lock_timeout: str | None | object, *, explicit: bool
) -> str | None:
    """The value is interpolated into ``SET LOCAL lock_timeout = '...'`` (the
    statement takes no bind parameters), so only a plain duration may pass.
    Checked at decoration time: a typo fails at import, not on the first
    contended lock in production.
    """
    timeout: str | None = _LOCK_TIMEOUT_DEFAULT if not explicit else lock_timeout  # type: ignore[assignment]
    if explicit and timeout is not None:
        if not isinstance(timeout, str) or not _LOCK_TIMEOUT_FORMAT.fullmatch(timeout):
            raise ValueError(
                f"lock_timeout={timeout!r} is not a duration. Use a number "
                "with an optional unit — '3s', '500ms', '1min' — or None "
                "for no limit."
            )
    return timeout


def lock_timeout_statement(
    session: Session,
    lock_timeout: str | None,
    *,
    explicit: bool,
    stacklevel: int = 6,
) -> str | None:
    """The SQL to bound lock waits with, or ``None`` when there is none to run.

    Split from the execution so both worlds share the dialect decision and the
    warning -- the only difference between them is whether the returned
    statement is executed with ``await``.

    ``None`` applies no limit — some paths exist specifically to wait for a
    lock, such as serialising batch runs behind an advisory lock.

    Other dialects cannot honour this. Passing through in silence would leave
    a caller believing they have a bound on lock waits when they do not, so
    an explicitly requested timeout says so. A default the caller never chose
    stays quiet.

    ``stacklevel`` is not a single constant shared by both worlds: it counts
    frames from this ``warnings.warn`` call up to the decorated function's
    *caller*, and the two call paths have different depths between here and
    there. The default (6) is the synchronous path, tuned by hand in Task 1 —
    ``lock_timeout_statement`` -> ``_apply_lock_timeout`` ->
    ``_separate_session_boundary`` -> the ``@contextlib.contextmanager``
    frame -> ``wrapper`` -> caller. The async path has no
    ``_apply_lock_timeout`` equivalent (its wrapper calls this function
    directly), so it is one frame shallower and passes 5 explicitly — see
    ``txbound.asyncio._core``.
    """
    if lock_timeout is None:
        return None
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        if explicit:
            warnings.warn(
                f"lock_timeout={lock_timeout!r} has no effect on the "
                f"{bind.dialect.name!r} dialect; only postgresql is "
                "supported. Remove it, or expect no bound on lock waits here.",
                UserWarning,
                stacklevel=stacklevel,
            )
        return None
    return f"SET LOCAL lock_timeout = '{lock_timeout}'"
