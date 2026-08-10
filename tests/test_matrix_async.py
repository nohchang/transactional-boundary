"""Exhaustive async combination matrices, generated rather than hand-listed.

Separate from tests/test_matrix.py because the axes genuinely differ: there is
no bulk_* write shape on an AsyncSession (only the run_sync path to it), the
body kind is always ``async def``, and the rejections are mirrored -- a plain
Session is refused here, a plain def is refused here. Merging the two behind an
``is_async`` flag would put a conditional in every cell and defeat the point of
a matrix, which is that the combinations can be read at a glance.

The spec's fourth axis -- await shapes: session, helper, external, omitted --
is a static property, not a runtime one. Three of its four cells cannot be
judged by running them (an omitted await produces no event at all, which is
exactly why it needs static analysis), so that axis is enumerated in
tests/check/test_rules_async.py instead.

A  every way to *apply* the decorators (decorator x call form x target shape)
B  every outer/inner *nesting*, judged by invariants
B2 every outer/inner nesting again, with the inner made to write and then
   fail, judged against a computed per-cell row count
C  every *write shape* x every session state

A and C are judged against the documented answer for the cell. B is judged
against invariants instead, for the same reason tests/test_matrix.py's B is:
encoding a per-cell expectation there would only restate the implementation.

B2 exists because B's own cells never give the outer a write of its own to
protect, so none of them can prove the flagship guarantee: that swallowing an
inner's failure leaves the outer's already-flushed work alone. B2 reuses B's
OUTER/INNER lists rather than inventing new ones, so the two read as siblings,
and it is judged per-cell after all -- the answer is computed from the
mechanics of each cell, not restated from the implementation, and one cell's
real answer was not the one planned (see its own comment).

Not a module-wide ``pytestmark``: ``test_the_matrices_did_not_shrink`` below is
a plain synchronous function (it only checks list lengths), and pytest-asyncio
warns -- promoted to a failure by ``filterwarnings = ["error"]`` -- when a
non-async test carries the asyncio marker. So the marker goes on each async
test individually, the same way tests/test_transactional_async.py does it.
"""

from __future__ import annotations

import itertools

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, insert, text, update
from sqlalchemy.exc import OperationalError

from txbound._config import configure, reset
from txbound._guard import (
    DEPTH,
    WRITABLE,
    BoundaryError,
    install_boundary_guard,
    mark_read_only_entrypoint,
)
from txbound.asyncio import independent_transaction, transactional

from .conftest import Order

asyncio_test = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _configured(async_session_factory):
    reset()
    configure(async_session_factory=async_session_factory)
    yield
    reset()


@pytest_asyncio.fixture
async def guarded(async_session_factory):
    """An AsyncSession with the guard installed, closed for us afterwards."""
    opened = []

    def _open(read_only_entrypoint=False):
        session = async_session_factory()
        install_boundary_guard(session)
        if read_only_entrypoint:
            mark_read_only_entrypoint(session)
        opened.append(session)
        return session

    yield _open
    for session in opened:
        try:
            await session.rollback()
        finally:
            await session.close()


async def _count_label(factory, tag):
    session = factory()
    result = await session.execute(
        text("select count(*) from orders where label = :tag"), {"tag": tag}
    )
    return result.scalar()


# --------------------------------------------------------------------------- #
# Matrix A -- every way to apply the decorators                               #
# --------------------------------------------------------------------------- #
# Built as source and exec'd for the reason the sync matrix is: whether
# @staticmethod/@classmethod sits above or below the boundary decorator is a
# syntactic combination, and that stacking order is exactly where a decorator
# breaks.
FORMS_T = [
    "@transactional",
    "@transactional()",
    "@transactional(read_only=False)",
    "@transactional(read_only=True)",
]
FORMS_I = [
    "@independent_transaction",
    "@independent_transaction()",
    "@independent_transaction(read_only=False)",
    "@independent_transaction(read_only=True)",
    "@independent_transaction(lock_timeout=None)",
    "@independent_transaction(read_only=True, lock_timeout=None)",
]
SHAPES = ["module_function", "instance_method", "staticmethod", "classmethod"]

_BODY_T = {
    "module_function": (
        "{d}\nasync def target(session, tag):\n    session.add(Order(label=tag))\n"
    ),
    "instance_method": (
        "class C:\n"
        "    def __init__(self, session):\n"
        "        self.session = session\n"
        "    {d}\n"
        "    async def run(self, tag):\n"
        "        self.session.add(Order(label=tag))\n"
    ),
    "staticmethod": (
        "class C:\n"
        "    @staticmethod\n"
        "    {d}\n"
        "    async def run(session, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
    "classmethod": (
        "class C:\n"
        "    @classmethod\n"
        "    {d}\n"
        "    async def run(cls, session, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
}
_BODY_I = {
    "module_function": (
        "{d}\nasync def target(session, *, tag):\n    session.add(Order(label=tag))\n"
    ),
    "instance_method": (
        "class C:\n"
        "    {d}\n"
        "    async def run(self, session, *, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
    "staticmethod": (
        "class C:\n"
        "    @staticmethod\n"
        "    {d}\n"
        "    async def run(session, *, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
    "classmethod": (
        "class C:\n"
        "    @classmethod\n"
        "    {d}\n"
        "    async def run(cls, session, *, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
}


def _build(template: str, decorator: str) -> dict:
    namespace = {
        "transactional": transactional,
        "independent_transaction": independent_transaction,
        "Order": Order,
    }
    exec(compile(template.format(d=decorator), "<matrix>", "exec"), namespace)
    return namespace


@pytest.mark.parametrize("decorator, shape", list(itertools.product(FORMS_T, SHAPES)))
@asyncio_test
async def test_every_transactional_application(
    decorator, shape, guarded, async_session_factory
):
    """Applying @transactional any documented way must work, and the write
    must land unless the boundary is read-only."""
    namespace = _build(_BODY_T[shape], decorator)
    tag = f"T|{decorator}|{shape}"
    session = guarded()
    read_only = "read_only=True" in decorator

    async def call():
        if shape == "module_function":
            await namespace["target"](session, tag)
        elif shape == "instance_method":
            await namespace["C"](session).run(tag)
        else:
            await namespace["C"].run(session, tag)

    if read_only:
        # An unflushed add inside a read-only boundary is caught at the end of
        # the boundary rather than vanishing on the rollback.
        with pytest.raises(BoundaryError):
            await call()
        return

    await call()
    assert await _count_label(async_session_factory, tag) == 1


@pytest.mark.parametrize("decorator, shape", list(itertools.product(FORMS_I, SHAPES)))
@asyncio_test
async def test_every_independent_application(decorator, shape, async_session_factory):
    """Same for @independent_transaction, including on a classmethod -- the
    decorator has to see past a leading ``cls`` to find the session slot."""
    namespace = _build(_BODY_I[shape], decorator)
    tag = f"I|{decorator}|{shape}"
    read_only = "read_only=True" in decorator

    async def call():
        if shape == "module_function":
            await namespace["target"](tag=tag)
        elif shape == "instance_method":
            await namespace["C"]().run(tag=tag)
        else:
            await namespace["C"].run(tag=tag)

    if read_only:
        with pytest.raises(BoundaryError):
            await call()
        return

    await call()
    assert await _count_label(async_session_factory, tag) == 1


@asyncio_test
async def test_transactional_finds_the_session_past_a_leading_cls(guarded):
    """The classmethod case called out explicitly, because it is the one that
    shipped broken on the synchronous side: ``resolve_session`` stopped at
    ``args[0]``, which for a classmethod is ``cls``, so the session at
    ``args[1]`` was never found. ``resolve_async_session`` has to get this
    right too."""

    class Service:
        @classmethod
        @transactional
        async def run(cls, session, label):
            session.add(Order(label=label))

    session = guarded()
    await Service.run(session, "via-classmethod")  # must not raise


# --------------------------------------------------------------------------- #
# Matrix B -- every nesting, judged by invariants                             #
# --------------------------------------------------------------------------- #
OUTER = ["none", "tx", "tx_ro"]
INNER = ["tx", "tx_ro", "indep", "indep_ro"]


def _inner_callable(kind: str, tag: str, writes: bool):
    async def work(session):
        if writes:
            session.add(Order(label=tag))
            await session.flush()

    if kind == "tx":
        return transactional(work)
    if kind == "tx_ro":
        return transactional(read_only=True)(work)

    if kind == "indep":
        wrapped = independent_transaction(work)
    else:
        wrapped = independent_transaction(read_only=True)(work)

    async def call_wrapped(_session):
        return await wrapped()

    return call_wrapped


def _expected_row_count(outer: str, inner: str, writes: bool) -> int:
    """The documented answer for one (outer, inner, writes) cell.

    * a read-only inner (``tx_ro``/``indep_ro``) never adds a row, whatever it
      attempted and whatever the outer did.
    * an independent inner's write survives regardless of the outer -- its
      own session commits on its own, unaffected by the outer's eventual
      commit or rollback.
    * a ``tx`` inner joins the outer, so its fate is the outer's: ``none``
      makes the inner itself the boundary owner (nothing to join, so it
      commits directly); ``tx`` joins a writable boundary that goes on to
      commit; ``tx_ro`` joins a boundary whose WRITABLE is already False, so
      the write is rejected before it can land.
    """
    if not writes:
        return 0
    if inner in ("tx_ro", "indep_ro"):
        return 0
    if inner == "indep":
        return 1
    return 0 if outer == "tx_ro" else 1


@pytest.mark.parametrize(
    "outer, inner, writes",
    list(itertools.product(OUTER, INNER, [False, True])),
)
@asyncio_test
async def test_nesting_holds_its_invariants(
    outer, inner, writes, guarded, async_session_factory
):
    """Whatever the right answer is for a given nesting, these must hold:

    * nothing but ``BoundaryError`` escapes,
    * the session's boundary state is exactly what it was before the call --
      a boundary that leaks depth/writable/autoflush corrupts every later
      boundary on that session,
    * the session is still usable afterwards,
    * the write actually landed -- or did not -- exactly as
      ``_expected_row_count`` documents: a read-only inner never adds a row,
      an independent inner's write survives whatever the outer does, and a
      joining ``tx`` inner's fate follows the outer's own commit or rollback.
    """
    tag = f"{outer}|{inner}|{writes}"
    call_inner = _inner_callable(inner, tag, writes)
    session = guarded()

    async def body(s):
        await call_inner(s)

    outer_call = {
        "none": body,
        "tx": transactional(body),
        "tx_ro": transactional(read_only=True)(body),
    }[outer]

    before = (
        session.info.get(DEPTH, 0),
        session.info.get(WRITABLE, False),
        session.autoflush,
    )
    try:
        await outer_call(session)
    except BoundaryError:
        pass  # a rejection is a legitimate outcome for many cells

    after = (
        session.info.get(DEPTH, 0),
        session.info.get(WRITABLE, False),
        session.autoflush,
    )
    assert after == before, f"boundary state leaked: {before} -> {after}"

    await session.rollback()
    # must not raise PendingRollbackError
    await session.execute(text("select count(*) from orders"))

    expected = _expected_row_count(outer, inner, writes)
    actual = await _count_label(async_session_factory, tag)
    assert actual == expected, (
        f"{outer}/{inner}/writes={writes}: expected {expected} row(s) "
        f"labelled {tag!r}, found {actual}"
    )


# --------------------------------------------------------------------------- #
# Matrix B2 -- outer swallows an inner that writes and then fails             #
# --------------------------------------------------------------------------- #
# Matrix B's own cells never give the outer a write of its own to protect, so
# none of them can prove the flagship guarantee this package's README leads
# with: that swallowing an inner's failure leaves the outer's already-flushed
# work alone. This is also the shape the package has already shipped broken
# once (a savepoint test that passed with begin_nested() deleted), so it gets
# its own sweep across every inner kind rather than the one case
# tests/test_transactional_async.py's
# test_a_savepoint_isolates_a_swallowed_inner_failure already pins.
#
# Every cell: the outer writes and flushes its own row, then calls an inner
# that writes and flushes its own row and then unconditionally raises -- and
# the outer's own application code catches whatever comes back and returns
# normally. Reuses OUTER/INNER rather than inventing new lists, so this reads
# as B's sibling at a glance.
def _failing_inner_callable(kind: str, tag: str):
    async def work(session):
        session.add(Order(label=tag))
        await session.flush()
        raise ValueError(f"{kind} inner fails")

    if kind == "tx":
        return transactional(work)
    if kind == "tx_ro":
        return transactional(read_only=True)(work)

    if kind == "indep":
        wrapped = independent_transaction(work)
    else:
        wrapped = independent_transaction(read_only=True)(work)

    async def call_wrapped(_session):
        return await wrapped()

    return call_wrapped


# Every exception a swallowing caller has to be ready for here, across all
# four inner kinds -- see _expected_swallow_outcome's docstring for which
# kind produces which, and why one of them is not the exception work() itself
# raises.
_SWALLOWED_EXCEPTIONS = (ValueError, BoundaryError, OperationalError)


def _expected_swallow_outcome(outer: str) -> tuple[int, int]:
    """(outer_rows, inner_rows) once the boundary has closed. Independent of
    ``inner`` -- that uniformity, across four different rejection mechanisms,
    is the point of this matrix, not an oversight.

    Only ``outer="tx"`` ever gets far enough to have a write of its own to
    protect: its own flush happens *before* the inner is ever called, so for
    ``outer="none"`` (no boundary at all) and ``outer="tx_ro"`` (a boundary
    that is itself read-only) that very flush is what raises -- the inner is
    never invoked, and there is nothing of the outer's left to survive
    either.

    For ``outer="tx"``, every inner kind reaches ``(1, 0)`` -- but not all of
    them by the planned route. A joined ``tx`` inner rolls back to a
    savepoint; a joined ``tx_ro`` and a separate ``indep_ro`` are both
    rejected by the guard before any SQL for the write is sent. A plain
    ``indep`` inner is different from all three, and not in the way
    expected: its own separate session's INSERT collides with the outer's
    still-open, already-flushed transaction on the same file-backed SQLite
    database and raises ``sqlite3.OperationalError`` ("database is locked")
    -- not the ``ValueError`` ``work()`` tries to raise, because the INSERT
    never gets far enough to run it. The row outcome is identical either
    way (the write never lands), but the exception is not the one this
    matrix set out to provoke. Confirmed empirically before writing this
    assertion, not assumed.
    """
    if outer != "tx":
        return (0, 0)
    return (1, 0)


@pytest.mark.parametrize("outer, inner", list(itertools.product(OUTER, INNER)))
@asyncio_test
async def test_swallowed_inner_failure_spares_the_outers_write(
    outer, inner, guarded, async_session_factory, async_engine
):
    """Whatever mechanism stopped the inner, the outer's already-flushed row
    must survive it and the inner's must not -- once the outer's own code has
    caught the failure and returned normally."""
    # Only the "indep" cell ever waits on anything (see
    # _expected_swallow_outcome): its own session needs a second physical
    # connection, since the outer's is already checked out, and that new
    # connection is what inherits sqlite3's default 5-second connect timeout
    # -- five full seconds spent proving a lock conflict is real. Shortened
    # on this test's own throwaway engine so the wait is bounded to
    # milliseconds instead, without touching the shared fixture other tests
    # rely on for their own (unrelated) retry behaviour.
    @event.listens_for(async_engine.sync_engine, "connect")
    def _short_busy_timeout(dbapi_connection, connection_record):  # noqa: ANN001
        dbapi_connection.execute("PRAGMA busy_timeout = 50")

    outer_tag = f"outer|{outer}|{inner}"
    inner_tag = f"inner|{outer}|{inner}"
    call_inner = _failing_inner_callable(inner, inner_tag)
    session = guarded()

    async def body(s):
        s.add(Order(label=outer_tag))
        await s.flush()
        try:
            await call_inner(s)
        except _SWALLOWED_EXCEPTIONS:
            pass

    outer_call = {
        "none": body,
        "tx": transactional(body),
        "tx_ro": transactional(read_only=True)(body),
    }[outer]

    try:
        await outer_call(session)
    except BoundaryError:
        # The outer's own write can itself be rejected before the inner is
        # ever reached -- see _expected_swallow_outcome for when and why.
        pass

    await session.rollback()

    expected_outer, expected_inner = _expected_swallow_outcome(outer)
    actual_outer = await _count_label(async_session_factory, outer_tag)
    actual_inner = await _count_label(async_session_factory, inner_tag)
    assert (actual_outer, actual_inner) == (expected_outer, expected_inner), (
        f"{outer}/{inner}: expected outer={expected_outer}/inner={expected_inner}, "
        f"found outer={actual_outer}/inner={actual_inner}"
    )


# --------------------------------------------------------------------------- #
# Matrix C -- every write shape x every session state                         #
# --------------------------------------------------------------------------- #
WRITE_SHAPES = {
    "orm_flush": lambda s: s.add(Order(label="x")),
    "core_insert": lambda s: s.execute(insert(Order).values(label="x")),
    "core_update": lambda s: s.execute(update(Order).values(label="x")),
    "core_delete": lambda s: s.execute(delete(Order)),
    "text_dml": lambda s: s.execute(text("UPDATE orders SET label = 'x'")),
    "run_sync_bulk": lambda s: s.run_sync(
        lambda inner: inner.bulk_insert_mappings(Order, [{"label": "x"}])
    ),
}
# What each shape must have done to the table once its boundary has actually
# committed -- checked from a fresh session, after the boundary has closed, so
# "no exception" is never mistaken for "the write landed". The seed row
# (label="seed") is what core_update/text_dml relabel and what core_delete
# removes; the other three add a second row alongside it.
_WRITE_VERIFY = {
    "orm_flush": lambda labels: labels == {"seed", "x"},
    "core_insert": lambda labels: labels == {"seed", "x"},
    "core_update": lambda labels: labels == {"x"},
    "core_delete": lambda labels: labels == set(),
    "text_dml": lambda labels: labels == {"x"},
    "run_sync_bulk": lambda labels: labels == {"seed", "x"},
}
SESSION_STATES = ["no_boundary", "write_boundary", "read_only_boundary"]


async def _order_labels(factory) -> set[str]:
    session = factory()
    rows = (await session.execute(text("select label from orders"))).scalars().all()
    return set(rows)


async def _apply_write(action, session):
    """Run one WRITE_SHAPES entry and force it to reach the guard.

    Four of the six shapes execute their DML the moment they are awaited
    (``execute``/``run_sync`` fire the guard's ``do_orm_execute`` or
    ``before_execute`` hooks immediately), but ``orm_flush`` only queues the
    object -- with autoflush off, nothing reaches ``before_flush`` until
    something flushes. The explicit flush below is a no-op for the other five
    shapes (nothing left pending) and is exactly what makes ``orm_flush``
    observable under ``no_boundary``, where nothing else in the test would
    ever trigger one.
    """
    outcome = action(session)
    if hasattr(outcome, "__await__"):
        outcome = await outcome
    await session.flush()
    return outcome


@pytest.mark.parametrize(
    "shape, state",
    [
        pytest.param(shape, state, id=f"{shape}-{state}")
        for shape, state in itertools.product(WRITE_SHAPES, SESSION_STATES)
    ],
)
@asyncio_test
async def test_guard_covers_every_write_shape(
    shape, state, guarded, async_session_factory
):
    """Outside a boundary, and inside a read-only one, every shape must raise;
    inside a write boundary every shape must succeed, and its write must
    actually be there once the boundary has closed."""
    action = WRITE_SHAPES[shape]
    session = guarded()
    seed = async_session_factory()  # something for update/delete to touch
    seed.add(Order(label="seed"))
    await seed.commit()

    async def body(s):
        await _apply_write(action, s)

    call = {
        "no_boundary": body,
        "write_boundary": transactional(body),
        "read_only_boundary": transactional(read_only=True)(body),
    }[state]

    if state == "write_boundary":
        await call(session)
        labels = await _order_labels(async_session_factory)
        assert _WRITE_VERIFY[shape](labels), f"{shape} did not land: {labels}"
    else:
        with pytest.raises(BoundaryError):
            await call(session)


def test_the_matrices_did_not_shrink():
    """An axis emptied by accident produces zero parametrized cases and still
    reports green. These numbers are the tripwire."""
    assert len(FORMS_T) * len(SHAPES) + len(FORMS_I) * len(SHAPES) == 40
    assert len(OUTER) * len(INNER) * 2 == 24
    assert len(OUTER) * len(INNER) == 12
    assert len(WRITE_SHAPES) * len(SESSION_STATES) == 18
