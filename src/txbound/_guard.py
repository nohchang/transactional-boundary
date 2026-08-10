"""Runtime transaction boundary guard.

The boundary is declared by **the function that does the work**. Entry points
(HTTP requests, background workers, schedulers) only create the session and
hand it down — they never decide when it commits. That is what lets "will
this code commit" be answered by a single line above the function you are
reading.

If a write happens outside a declared boundary, this module raises
``BoundaryError`` instead of letting the write fail silently. A write method
missing its decorator fails loudly rather than quietly saving nothing — this
guard is the precondition that makes the decorator-only design in the rest
of the package safe. Decorators without this guard would trade explicitness
for safety instead of getting both.
"""

from __future__ import annotations

import inspect
import sys
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sqlalchemy import Delete, Insert, TextClause, Update, event
from sqlalchemy.exc import IllegalStateChangeError
from sqlalchemy.orm import Session

# Per-session boundary state. This lives on ``session.info`` rather than a
# ContextVar because a single context can have more than one session alive at
# once — the request-owned session behind ``@transactional`` and a separate
# ``@independent_transaction`` session opened inside it are both normal at the
# same time. Keying state by context would let the two sessions clobber each
# other's depth. A side effect is that thread/asyncio-task propagation is a
# non-issue too — state never travels unless the session itself does.
DEPTH = "tx_depth"
WRITABLE = "tx_writable"
GUARDED = "tx_guard_installed"
# Lives on the Connection's own ``info`` (not the session's) — see
# ``_guard_bulk_write`` for why a fourth shape needs a listener scoped to the
# connection instead of the session.
CONNECTION_GUARDED = "tx_connection_guard_installed"
# The entrypoint that handed out this session declared "nothing will be
# committed through it" (a read-only HTTP method, for example).
READ_ONLY_ENTRYPOINT = "tx_read_only_entrypoint"


class BoundaryError(RuntimeError):
    """A write was attempted without a transaction boundary."""


RULE_REF = "See: https://github.com/nohchang/transactional-boundary#boundaries"
# The guard fires from inside a SQLAlchemy event. Everything above it on the
# stack is this module and SQLAlchemy internals, so "the function to fix" is
# the first frame outside both.
_PACKAGE_DIR = str(Path(__file__).resolve().parent)
_SQLALCHEMY_MODULE_PREFIX = "sqlalchemy"


def _is_own_frame(filename: str) -> bool:
    """Is this frame inside txbound's own package (this guard, the
    decorators)?"""
    return filename.startswith(_PACKAGE_DIR)


def _is_sqlalchemy_frame(frame: Any) -> bool:
    """Is this frame inside SQLAlchemy itself (the event machinery, the ORM
    flush/execute internals that call into the guard)?

    Checked by module name (``frame.f_globals["__name__"]``) rather than by
    looking for ``"site-packages"`` in the filename. A ``pip install .``
    deployment puts the *application* under site-packages too, right next to
    txbound and SQLAlchemy — a path-substring check would skip straight past
    the application frame we actually want to blame and keep walking until it
    found something further out, naming the wrong function entirely. The
    module name is stable regardless of where any of the three (txbound,
    SQLAlchemy, the application) happen to be installed.
    """
    module_name = frame.f_globals.get("__name__", "")
    return module_name == _SQLALCHEMY_MODULE_PREFIX or module_name.startswith(
        _SQLALCHEMY_MODULE_PREFIX + "."
    )


def _blame_location() -> str | None:
    """Where the guarded code lives, so the person reading the error can go
    straight to the line that needs the decorator.

    Walks the stack for the first frame that is neither txbound's own package
    nor SQLAlchemy — that is the application code that made the write, whether
    it happens to live in a project checkout or under site-packages in a real
    deployment.

    Under an ``AsyncSession``, that walk alone comes up empty: SQLAlchemy runs
    the flush on a greenlet it spawns for the occasion, and a greenlet's own
    frame chain stops at its entry point rather than continuing onto whatever
    called into it. The application coroutine that awaited the write is real,
    but it is sitting on the *parent* greenlet's stack, not this one — so the
    ordinary walk has to hand off to ``_blame_across_greenlets`` to find it.
    """
    return _blame_from(inspect.currentframe()) or _blame_across_greenlets()


def _blame_from(frame: Any) -> str | None:
    """The existing walk, starting at a frame the caller chose."""
    while frame is not None:
        filename = frame.f_code.co_filename
        if not _is_own_frame(filename) and not _is_sqlalchemy_frame(frame):
            where = _readable_path(filename)
            return f"{where}:{frame.f_lineno} ({frame.f_code.co_qualname})"
        frame = frame.f_back
    return None


def _readable_path(filename: str) -> Path:
    """The shortest path that still identifies the file — relative to the
    working directory when it sits underneath it, absolute otherwise."""
    try:
        return Path(filename).resolve().relative_to(Path.cwd())
    except ValueError:
        return Path(filename)


def _blame_across_greenlets() -> str | None:
    """Where the write came from when the flush is running under AsyncSession.

    SQLAlchemy runs the synchronous ORM work in a greenlet it spawns, and a
    greenlet's ``f_back`` chain ends at that greenlet's own entry point -- the
    application coroutine that awaited the write is on the *parent* greenlet's
    stack, which the ordinary walk cannot reach. Left unhandled, every async
    guard message would print "Add @transactional to the function at the
    location above" with no location above it: the advice would name a place
    the reader cannot see.

    ``greenlet`` is read out of ``sys.modules`` rather than imported. It is
    SQLAlchemy's async-only dependency, and the synchronous half of this
    package must not acquire an import for a fallback it never takes. If it is
    not loaded, no async work is in flight and there is nothing to find.
    """
    greenlet = sys.modules.get("greenlet")
    if greenlet is None:
        return None
    parent = getattr(greenlet.getcurrent(), "parent", None)
    while parent is not None:
        where = _blame_from(parent.gr_frame)
        if where is not None:
            return where
        parent = getattr(parent, "parent", None)
    return None


# Appended to a decorator-time ``where:`` so it cannot be read as the call
# site. The guard's own ``where:`` names the line that made the write; these
# refusals fire before the body runs and can only name where the boundary is
# declared, which is a different place and usually a different file.
_DECLARATION_SUFFIX = " — where the boundary is declared, not the call site"


def declaration_site(func: Callable[..., Any]) -> str:
    """``path:line (Qualname)`` for the function a decorator is refusing.

    Every guard-event message carries ``path:line (function)``; the refusals
    raised from the decorator itself used to carry a qualified name alone, so
    the same package answered "where?" in two different formats and the shorter
    one read as degraded. A decorator genuinely cannot know the caller's line —
    but it knows exactly where the function it wraps is declared, which is the
    line the reader has to edit anyway (the decorator is on it).

    Read from ``__code__`` rather than through ``inspect.getsourcelines``: no
    source file has to be readable at runtime, and a deployment that ships only
    ``.pyc`` still gets an answer. ``co_firstlineno`` on a decorated function is
    the first decorator's line, which is the boundary declaration itself.

    Falls back to the qualified name alone for anything without a ``__code__``
    — a callable object, a ``functools.partial``, a mock in a unit test — so a
    stand-in can never turn a refusal into an ``AttributeError``.
    """
    name = getattr(func, "__qualname__", None) or repr(func)
    code = getattr(func, "__code__", None)
    if code is None:
        return f"{name}{_DECLARATION_SUFFIX}"
    where = _readable_path(code.co_filename)
    return f"{where}:{code.co_firstlineno} ({name}){_DECLARATION_SUFFIX}"


FIX_LABEL = "fix: "
# From the second line on, indent by the width of the label so the list of
# fixes reads as one block.
FIX_INDENT = " " * len(FIX_LABEL)


def format_message(problem: str, *fixes: str, where: str | None = None) -> str:
    """Assemble one guard message: what went wrong, then where, then what to do.

    ``fixes`` is **one action per line**. Splitting a single sentence across
    multiple arguments would let the indentation cut it mid-sentence — write
    a long fix as one string instead.
    """
    lines = [problem]
    if where:
        lines.append(f"  where: {where}")
    for i, fix in enumerate(fixes):
        lines.append(f"  {FIX_LABEL if i == 0 else FIX_INDENT}{fix}")
    lines.append(f"  {RULE_REF}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Guard — reject writes outside a boundary                                    #
# --------------------------------------------------------------------------- #
def install_boundary_guard(session: Session) -> None:
    """Restrict this session's writes to happen inside a boundary.

    Catches **every write that goes through the session**. There are four
    shapes and all four need catching.

    | Shape           | Example                                    |
    |------------------|--------------------------------------------|
    | ORM flush        | ``session.add(x)`` → flush                 |
    | Core DML         | an ORM-bypassing update/delete execution   |
    | Text DML         | ``session.execute(text("UPDATE ..."))``    |
    | Legacy bulk      | ``session.bulk_insert_mappings(...)``      |

    Core DML is caught separately because some codebases route DML through a
    query builder rather than the ORM — looking only at ORM state would miss
    the most common write shape in those codebases. Text DML is caught
    separately because ``TextClause`` reports ``is_insert``/``is_update`` as
    False — the first two checks alone let hand-written SQL straight through.

    Legacy bulk (``bulk_insert_mappings``, ``bulk_update_mappings``,
    ``bulk_save_objects``) is caught separately, and by a different
    mechanism, because it bypasses both of the session-level hooks above:
    ``Session._bulk_save_mappings`` does not run a flush (no
    ``before_flush``) and does not go through ``Session.execute`` (no
    ``do_orm_execute``) — it grabs the transaction's ``Connection`` directly
    and calls ``connection.execute(...)`` on it. The only event left that
    still fires is the *connection's* ``before_execute``, so this listens for
    ``after_begin`` to get that connection and attaches the check there
    instead (see ``_guard_bulk_write``).

    SELECT and session-configuration statements (``SET``) pass through. Reads
    are fine without a boundary.

    **Scope of the guarantee**: writes that go through the session are
    blocked here. Writes that bypass the session and grab a connection
    directly (``session.connection().execute(...)``, ``engine.connect()``)
    never trigger this event, so a static check has to cover that gap. The
    runtime guard and the static check together leave no hole, and this is
    the line between what each one is responsible for.

    Handed an ``AsyncSession``, this attaches to the plain ``Session`` it
    drives (``.sync_session``). That is the whole async adaptation: an
    AsyncSession carries no ORM events of its own -- every one of the four
    write shapes above fires on the Session underneath, including the bulk
    shape, which is reachable through ``await session.run_sync(...)``. Nothing
    else needs adjusting, because ``.info`` is the *same dict* on both objects,
    so the boundary state these listeners read is shared already -- including
    the GUARDED flag right below, which therefore dedups correctly no matter
    which of the two objects a caller passes in.
    """
    if is_async_session(session):
        session = session.sync_session
    if session.info.get(GUARDED):
        return
    session.info[GUARDED] = True

    @event.listens_for(session, "before_flush")
    def _guard_orm_write(
        sess: Session, flush_context, instances
    ) -> None:  # noqa: ANN001
        _reject_if_outside_boundary(sess, "ORM write")

    @event.listens_for(session, "do_orm_execute")
    def _guard_core_dml(state) -> None:  # noqa: ANN001
        if state.is_insert or state.is_update or state.is_delete:
            _reject_if_outside_boundary(state.session, "core DML")
        elif is_text_write(state.statement):
            _reject_if_outside_boundary(state.session, "text DML")

    @event.listens_for(session, "after_begin")
    def _guard_bulk_setup(sess, transaction, connection) -> None:  # noqa: ANN001
        _attach_bulk_write_guard(sess, connection)


def _attach_bulk_write_guard(session: Session, connection: Any) -> None:
    """Catch ``bulk_insert_mappings``/``bulk_update_mappings``/
    ``bulk_save_objects`` — the fourth write shape, which never reaches a
    session-level event at all (see ``install_boundary_guard``).

    ``after_begin`` fires once per real transaction and again for every
    savepoint opened on it (``session.begin_nested()``), but hands back the
    *same* ``Connection`` object each time — a savepoint is on the same
    database connection, not a new one. So the listener must be attached
    once per connection *checkout*, not once per savepoint.

    The dedup key must live and die with the listener. The listener is
    registered on the per-checkout ``Connection`` wrapper, which is
    discarded when the transaction ends — but ``connection.info`` is stored
    on the *pooled connection record* and survives checkin. A plain boolean
    there outlives the listener it stands for: after the first
    commit/rollback the flag would stay set forever while the listener is
    gone, and every later ``bulk_*`` call on that pooled connection would
    escape the guard — on this session and on any other session that checks
    the same connection out later. A weakref to the wrapper ties the flag
    to the listener's actual lifetime: same live wrapper (a savepoint
    re-fire) is deduped, a fresh checkout compares unequal and re-attaches.
    """
    attached = connection.info.get(CONNECTION_GUARDED)
    if attached is not None and attached() is connection:
        return
    connection.info[CONNECTION_GUARDED] = weakref.ref(connection)

    @event.listens_for(connection, "before_execute")
    def _guard_bulk_write(
        conn, clauseelement, multiparams, params, execution_options
    ) -> None:  # noqa: ANN001
        if isinstance(clauseelement, (Insert, Update, Delete)):
            _reject_if_outside_boundary(session, "bulk write", dispose=False)


# Hand-written SQL that is **not** a write. Only the leading keyword is
# inspected — looking any further risks pulling a word out of a string
# literal into the classification, so this is the safest upper bound.
#
# ``SET``/``RESET`` have to be here. The boundary mechanism itself uses
# ``SET LOCAL lock_timeout``, so misclassifying it as a write would kill every
# independent transaction.
_TEXT_READ_KEYWORDS = frozenset(
    {
        "SELECT",
        "WITH",  # data-modifying CTEs are singled out below
        "VALUES",
        "TABLE",
        "SHOW",
        "EXPLAIN",
        "ANALYZE",
        "DESCRIBE",
        "SET",
        "RESET",
    }
)

# Only used to spot a data-modifying CTE (``WITH ... INSERT ...``).
_TEXT_WRITE_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE"})


def is_text_write(statement: Any) -> bool:
    """Is this ``text()`` statement a write?

    ``TextClause`` reports ``is_insert``/``is_update``/``is_delete`` as False
    across the board, so structure alone can't classify it. Look at the
    leading keyword of the SQL string instead.

    Note that the ``is_text`` attribute can't be used to filter these out
    either — that flag is only True for text wrapped in a SELECT
    (``TextualSelect``); a bare ``text()`` reports False. Hence classifying
    by keyword instead of by type.

    **Unknown statements count as writes.** The read statements have a
    short, closed list of leading keywords, but writes do not — ``DO $$ ...
    $$``, ``CALL proc()``, ``REFRESH MATERIALIZED VIEW``, ``VACUUM``,
    ``LOCK TABLE`` are all ways to sidestep a fixed list of write keywords.
    Rather than silently letting a statement missing from the list through,
    this fails toward requiring a boundary — that false positive is fixed by
    adding a boundary or one line to this list, whereas the opposite mistake
    is a write escaping the boundary undetected.

    A statement starting with ``WITH`` can be followed by an
    INSERT/UPDATE/DELETE (PostgreSQL's data-modifying CTEs), so the whole
    statement is searched for those keywords. Using them as identifiers
    alongside a CTE is assumed not to happen.
    """
    if not isinstance(statement, TextClause):
        return False
    sql = _strip_leading_noise(str(statement))
    if not sql:
        return False
    head = sql.split(None, 1)[0].upper().lstrip("(").rstrip(";")
    if head == "WITH":
        words = {w.strip("(),;").upper() for w in sql.split()}
        return bool(words & _TEXT_WRITE_KEYWORDS)
    return head not in _TEXT_READ_KEYWORDS


def _strip_leading_noise(sql: str) -> str:
    """Strip leading whitespace and comments (``--``, ``/* */``)."""
    text_ = sql.strip()
    while True:
        if text_.startswith("--"):
            _, _, text_ = text_.partition("\n")
            text_ = text_.strip()
        elif text_.startswith("/*"):
            _, _, text_ = text_.partition("*/")
            text_ = text_.strip()
        else:
            return text_


def pending_write_summary(session: Session) -> str | None:
    """Summarize the uncommitted ORM changes on this session, or None.

    ``session.dirty`` is a "may have changed" set, so ``is_modified`` filters
    it down to actual changes. Entity values are never included — only class
    names and counts, so nothing sensitive leaks into an error message or a
    log line.
    """
    changed: dict[str, int] = {}
    for obj in (*session.new, *session.deleted):
        name = type(obj).__name__
        changed[name] = changed.get(name, 0) + 1
    for obj in session.dirty:
        if not session.is_modified(obj):
            continue
        name = type(obj).__name__
        changed[name] = changed.get(name, 0) + 1
    if not changed:
        return None
    return ", ".join(f"{name}×{count}" for name, count in sorted(changed.items()))


def _reject_if_outside_boundary(
    session: Session, kind: str, *, dispose: bool = True
) -> None:
    """``dispose`` controls whether the depth-0 branch calls
    ``session.rollback()`` before raising — see the comment on that call for
    why it exists at all. Bulk writes (``kind="bulk write"``) pass
    ``dispose=False``: ``Session._bulk_save_mappings`` never puts anything in
    ``session.new``/``dirty`` (its input is transient dicts or objects that
    are explicitly *not* associated with the session), so there is nothing to
    dispose of, and it already runs its own
    ``transaction.rollback(_capture_exception=True)`` around this call in its
    ``except`` block. Calling ``session.rollback()`` ourselves first would
    close that same ``SessionTransaction`` out from under it, and its own
    rollback then raises ``ResourceClosedError`` instead of propagating our
    ``BoundaryError``.
    """
    if session.info.get(WRITABLE):
        return
    where = _blame_location()
    if boundary_depth(session) > 0:
        raise BoundaryError(
            format_message(
                f"A write happened inside a read-only transaction ({kind}).",
                "If the write is correct, drop read_only from the "
                "@transactional(read_only=True) boundary.",
                "If this should only read, move the write into a method "
                "that has a write boundary.",
                where=where,
            )
        )
    # No boundary is open at all, so there is no legitimate pending work on
    # this session to protect — everything in session.new/dirty/deleted right
    # now *is* the rejected write. If we raise without disposing of it, it
    # sits in the session waiting for whatever @transactional runs on this
    # same session next (a caught-and-continued worker loop, a reused
    # request-scoped session) to turn autoflush on and commit it — the error
    # message below would be a lie. session.expunge_all() would be the wrong
    # tool here: it is safe only because there is no enclosing boundary to
    # protect, but it is not "the surgical fix for this object" — it is "the
    # only thing on this session is illegitimate right now, so discard all of
    # it." session.rollback() achieves the same disposal and is the more
    # standard way to say it. Called from inside before_flush, this aborts
    # the flush in progress before any SQL for it is issued, so it undoes
    # exactly the state this event was about to flush.
    if dispose:
        _dispose_rejected_state(session)
    raise BoundaryError(
        format_message(
            f"A write happened outside a transaction boundary ({kind}). "
            "Nothing will be saved.",
            "Add @transactional to the function at the location above.",
            "If this helper only runs inside an existing boundary, decorate "
            "its caller instead.",
            where=where,
        )
    )


def _dispose_rejected_state(session: Session) -> None:
    """Discard the write this guard just rejected, whichever call triggered
    the flush.

    ``session.rollback()`` is the disposal — see the comment at the call site
    for why the state must not be left behind at all. It is illegal from one
    place the guard fires from, though. ``session.commit()`` flushes from
    inside ``SessionTransaction._prepare_impl()``, and a ``rollback()`` there
    raises ``IllegalStateChangeError`` **before** the ``BoundaryError`` below
    is ever constructed: the caller got a SQLAlchemy state-machine error naming
    ``txbound/_guard.py`` instead of the message that tells them what they did.
    And it disposed of nothing — a failed ``_prepare_impl`` leaves
    ``session.new`` exactly as it was, so the rejected write stayed on the
    session and rode out on the next commit. That shape is
    ``session.add(...)`` followed by ``session.commit()``, which is the first
    thing anyone tries after installing this package.

    ``expunge_all()`` is the fallback rather than the default because it says
    less: it detaches every instance from the session without touching
    transaction state, so it works from inside ``_prepare_impl``, but it also
    leaves the transaction open for the caller to unwind. Where ``rollback()``
    is legal it remains the disposal, unchanged. Both empty
    ``session.new``/``dirty``/``deleted``, which is what "the rejected write
    does not survive" means here.
    """
    try:
        session.rollback()
    except IllegalStateChangeError:
        session.expunge_all()


def looks_like_session(obj: object) -> bool:
    """Duck-type check for "is this something we can treat as a Session".

    A real ``Session`` always passes. A non-``Session`` also passes if it has
    ``info``, ``commit``, and ``rollback`` — the shape unit tests substitute
    when they put a mock in the session slot to exercise service logic
    without a database. Production code always hands this a real ``Session``;
    if it somehow doesn't, that surfaces immediately at commit rather than
    being silently accepted here, so accepting the mock shape costs nothing
    in production and saves tests from wiring up a real database.

    ``AsyncSession`` also passes this check — it has ``info``, ``commit``,
    and ``rollback`` too, ``commit``/``rollback`` are just coroutine methods
    instead of plain ones. That is exactly the shape this duck-type check
    cannot tell apart, so callers that need to refuse ``AsyncSession`` (see
    ``is_async_session``) must check for it separately, before relying on
    this function's answer.
    """
    if isinstance(obj, Session):
        return True
    return all(hasattr(obj, name) for name in ("info", "commit", "rollback"))


def looks_like_async_session(obj: object) -> bool:
    """Duck-type check for "is this something the async decorators can drive".

    A real ``AsyncSession`` passes. So does anything carrying ``sync_session``
    alongside ``info``/``commit``/``rollback`` -- the shape a unit test's mock
    has to present anyway, since the async decorators reach through
    ``.sync_session`` for every piece of state they touch. A plain ``Session``
    does **not** pass: it has no ``sync_session``, which is exactly the
    difference that makes ``await session.commit()`` fail on it.
    """
    if is_async_session(obj):
        return True
    return all(
        hasattr(obj, name) for name in ("sync_session", "info", "commit", "rollback")
    )


def is_async_session(obj: object) -> bool:
    """Is this a SQLAlchemy ``AsyncSession`` (or a subclass of it)?

    Checked by walking the MRO for a class literally named ``AsyncSession``
    that lives in ``sqlalchemy.ext.asyncio``, instead of
    ``isinstance(obj, AsyncSession)``. The latter needs
    ``from sqlalchemy.ext.asyncio import AsyncSession`` at module import
    time, and this module is the synchronous half of the package — it must
    keep working, with this exact check, for a caller who never installed
    the asyncio extras and never will. Walking the MRO by name answers "is
    this an AsyncSession" without ever importing the class it is asking
    about.
    """
    for cls in type(obj).__mro__:
        if cls.__name__ == "AsyncSession" and cls.__module__.startswith(
            "sqlalchemy.ext.asyncio"
        ):
            return True
    return False


# Pools that hand out the *same* DBAPI connection to every checkout.
# ``SingletonThreadPool`` is the default for an in-memory SQLite URL
# (``sqlite://``); ``StaticPool`` is the recipe SQLAlchemy's own docs give for
# sharing one in-memory database across a test suite.
_SHARED_CONNECTION_POOLS = frozenset({"SingletonThreadPool", "StaticPool"})


def shared_connection_pool_name(session: Session) -> str | None:
    """Name of the pool class this session's bind reuses one connection from,
    or ``None`` when every checkout gets its own.

    ``@independent_transaction`` promises a separate session **on a separate
    connection** — that is what makes its commit independent of the caller's
    transaction. A pool that hands the same connection to every checkout
    breaks the promise below the level ``is_fresh_session`` can see: the
    session really is brand new, but it lands on the connection the outer
    transaction is already using. Its ``commit()`` then commits the outer's
    uncommitted work too, and the outer's later rollback has nothing left to
    undo — silently, with no error anywhere.

    This is the same failure ``is_fresh_session`` rejects a ``scoped_session``
    for, one layer down, so it gets the same treatment. Matched by walking the
    MRO for the class name (the way ``is_async_session`` does) so a subclass
    of either pool is caught too, and read defensively because a mock session
    in a unit test has no usable bind.
    """
    get_bind = getattr(session, "get_bind", None)
    if not callable(get_bind):
        return None
    try:
        bind = get_bind()
    except Exception:
        # No bind configured, or a stand-in object — nothing to classify.
        return None
    pool = getattr(bind, "pool", None)
    if pool is None:
        return None
    for cls in type(pool).__mro__:
        if cls.__name__ in _SHARED_CONNECTION_POOLS:
            return cls.__name__
    return None


def boundary_depth(session: Session) -> int:
    """Current boundary depth. A mock session reads as 0 (i.e. "I am the owner").

    A mock's ``info`` returns another mock for any attribute access, so using
    the value as-is would be misread as "an outer transaction already
    exists" and skip the commit path.
    """
    depth = session.info.get(DEPTH, 0)
    return depth if isinstance(depth, int) else 0


def is_fresh_session(session: Session) -> bool:
    """Is this a session nobody has started using yet?

    ``@independent_transaction`` needs a genuinely new session to stamp its
    own boundary state onto. A ``scoped_session``/``async_scoped_session`` —
    or any other factory that memoizes rather than builds — hands back the
    *same* session object every call instead, and that object fails at least
    one of these:

    - ``GUARDED`` is already set — some earlier code (typically the
      entrypoint, right before opening its own ``@transactional`` boundary)
      already called ``install_boundary_guard`` on it.
    - ``boundary_depth`` is already above 0 — a ``@transactional`` boundary
      is currently open on it.
    - it already has a transaction in progress — something has queried or
      written through it before this call ever saw it.

    Checked as ``session.info.get(GUARDED)`` rather than by calling
    ``install_boundary_guard`` and inspecting the result — callers install
    the guard on the *same* session right after this check passes, and that
    call must not make an already-fresh session look "already guarded".
    Order matters: call this before ``install_boundary_guard``, not after.

    ``in_transaction`` is read defensively (mock sessions in unit tests may
    not define it) the same way ``boundary_depth`` defends against a mock's
    ``info``.
    """
    if session.info.get(GUARDED) or boundary_depth(session) > 0:
        return False
    in_transaction = getattr(session, "in_transaction", None)
    if callable(in_transaction) and in_transaction():
        return False
    return True


# --------------------------------------------------------------------------- #
# Entry-point declaration — "this session will commit nothing"                #
# --------------------------------------------------------------------------- #
def mark_read_only_entrypoint(session: Session) -> None:
    """Prevent a write boundary from being opened on this session.

    Attach this to the session behind a read-only HTTP method
    (GET/HEAD/OPTIONS). If that request calls into a write service, it is cut
    off with ``BoundaryError`` **before the commit** — once committed, a
    record like that can't be undone, and the client has already received a
    success response.

    A spot that genuinely needs to write during a read request (an audit
    trail, say) should use ``@independent_transaction``. Its separate session
    is unaffected by this flag, so the exception stays visible as a
    declaration.
    """
    session.info[READ_ONLY_ENTRYPOINT] = True


def is_read_only_entrypoint(session: Session) -> bool:
    """Did the entrypoint declare itself read-only?

    Compared with ``is True`` because of mock sessions in unit tests — a
    mock's ``info`` returns a truthy mock for any key, so a loose truthiness
    check would misclassify every mock-based test as a read-only entrypoint
    (the same reason ``boundary_depth`` defends with ``isinstance``).
    """
    return session.info.get(READ_ONLY_ENTRYPOINT) is True
