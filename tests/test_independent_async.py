"""@independent_transaction on an AsyncSession (REQUIRES_NEW).

Mirrors tests/test_independent.py. The rejections differ in one direction each:
here a synchronous Session coming out of the factory is the mistake, and a
plain ``def`` under the decorator is the other.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_scoped_session, async_sessionmaker

from txbound._config import ConfigurationError, configure, reset
from txbound._guard import BoundaryError, install_boundary_guard
from txbound.asyncio import independent_transaction, transactional

from .conftest import Order

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _configured(async_session_factory):
    reset()
    configure(async_session_factory=async_session_factory)
    yield
    reset()


@independent_transaction
async def record(session, *, label):
    session.add(Order(label=label))
    return label


@independent_transaction(read_only=True)
async def peek(session):
    return (await session.execute(text("select count(*) from orders"))).scalar()


async def test_it_opens_its_own_session_and_commits(async_session_factory):
    assert await record(label="a") == "a"
    session = async_session_factory()
    assert (
        await session.execute(text("select count(*) from orders"))
    ).scalar() == 1


async def test_its_write_survives_the_caller_rolling_back(
    async_session_factory,
):
    """The reason this decorator exists: a record of *why* a transaction failed
    must not vanish with the transaction it describes."""
    session = async_session_factory()
    install_boundary_guard(session)

    class Svc:
        def __init__(self, session):
            self.session = session

        @transactional
        async def run(self):
            # No flush here, deliberately — matching the sync/postgres
            # analogues (test_independent.py's
            # test_commits_independently_of_outer_rollback and
            # test_postgres.py's test_independent_transaction_survives_
            # outer_rollback). Forcing the outer's write to the DB before
            # calling the independent transaction would hold a write lock on
            # this file-backed SQLite database, and it allows only one writer
            # at a time — the independent transaction's own INSERT then hits
            # ``sqlite3.OperationalError: database is locked`` immediately
            # (aiosqlite's default busy_timeout is 0, so this is a lock
            # conflict, not a hang). Leaving this unflushed keeps the write
            # ORM-pending only, so it never reaches the connection at all
            # before the eventual rollback discards it.
            self.session.add(Order(label="outer"))
            await record(label="audit")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await Svc(session).run()
    labels = (
        (await async_session_factory().execute(text("select label from orders")))
        .scalars()
        .all()
    )
    assert labels == ["audit"]


async def test_read_only_returns_values():
    """A read-only independent transaction can return a value — unlike a
    write one, this never returns an ORM entity (see
    test_a_returned_entity_is_still_usable_after_the_session_closes for that
    guarantee), so there is no DetachedInstanceError trap to avoid. Exercises
    the branch in ``commit()`` where ``reject_read_only_pending`` finds
    nothing pending and returns quietly, letting the wrapper hand the read's
    value back — the sync side names this ``test_read_only_returns_values``
    too."""
    await record(label="a")
    assert await peek() == 1


async def test_read_only_commits_nothing_and_names_what_it_held():
    @independent_transaction(read_only=True)
    async def stray(session):
        session.add(Order(label="stray"))

    with pytest.raises(BoundaryError, match="read-only independent transaction"):
        await stray()


async def test_the_decorator_supplies_the_session_and_forbids_positionals():
    with pytest.raises(TypeError, match="cannot take positional arguments"):
        await record("a")


async def test_the_first_parameter_must_be_named_session():
    with pytest.raises(TypeError, match="must be 'session'"):

        @independent_transaction
        async def wrong(db, *, label):
            pass


async def test_method_signature_is_self_session_then_keyword_only(
    async_session_factory,
):
    """The other shape ``require_session_first_and_keyword_only`` accepts: a
    method, where ``self`` leads and the decorator's own session follows it.
    ``checked_head`` must let exactly the ``self`` positional through (not 0,
    not 2) and the wrapper must thread it back in ahead of the session it
    supplies — ``func(*head, session, **kwargs)`` — so this is the one test
    that exercises ``is_method=True`` at all; every other async test here
    decorates a module-level function."""

    class S:
        @independent_transaction
        async def record(self, session, *, label):
            session.add(Order(label=label))

    await S().record(label="a")
    session = async_session_factory()
    assert (
        await session.execute(text("select count(*) from orders"))
    ).scalar() == 1


async def test_a_plain_def_is_refused():
    with pytest.raises(TypeError, match="not an async function"):

        @independent_transaction
        def wrong(session, *, label):
            pass


async def test_a_synchronous_factory_is_refused(session_factory):
    """A ``session_factory`` registered in the async slot by mistake. Without
    this the first ``await session.commit()`` fails on a TypeError about
    awaiting None, having already stamped boundary state onto a session that
    cannot honour it."""
    reset()
    configure(async_session_factory=session_factory)
    with pytest.raises(TypeError, match="synchronous Session"):
        await record(label="a")


async def test_an_async_scoped_session_never_gets_as_far_as_a_boundary(async_engine):
    """async_scoped_session hands back the same session every call, so the
    'separate' transaction would be the caller's own — the whole point of
    REQUIRES_NEW lost silently.

    Refused at registration. The call-time refusal below still exists and still
    matters, but it can only fire once something else has taken the session:
    an independent transaction that runs *first* would get one that looks
    brand new, commit it, close it, and hand the same object to the request
    handler afterwards.
    """
    import asyncio

    maker = async_sessionmaker(bind=async_engine)
    scoped = async_scoped_session(maker, scopefunc=asyncio.current_task)
    reset()
    try:
        with pytest.raises(ConfigurationError, match="async_scoped_session"):
            configure(async_session_factory=scoped)
    finally:
        await scoped.remove()


async def test_a_memoizing_factory_is_refused(async_session_factory):
    """The mistake is not "must be named async_scoped_session" — any factory
    that hands back a session already mid-transaction defeats REQUIRES_NEW the
    same way, and only the call-time check can see that one."""
    shared = async_session_factory()
    await shared.execute(text("SELECT 1"))  # in_transaction() is now True
    reset()
    configure(async_session_factory=lambda: shared)
    with pytest.raises(ConfigurationError, match="already in use"):
        await record(label="a")


async def test_a_shared_connection_pool_is_refused():
    """sqlite+aiosqlite:// (in memory) defaults to StaticPool — the same
    defect class as the synchronous in-memory default, reached by a different
    route."""
    from sqlalchemy.ext.asyncio import create_async_engine

    engine = create_async_engine("sqlite+aiosqlite://")
    maker = async_sessionmaker(bind=engine)
    reset()
    configure(async_session_factory=maker)
    try:
        with pytest.raises(ConfigurationError, match="StaticPool"):
            await record(label="a")
    finally:
        await engine.dispose()


async def test_a_returned_entity_is_still_usable_after_the_session_closes():
    """expire_on_commit has to be set on the *sync_session*: an AsyncSession
    has no such attribute, so assigning it there does nothing and the caller
    gets DetachedInstanceError on the first attribute it touches."""

    @independent_transaction
    async def create(session, *, label):
        order = Order(label=label)
        session.add(order)
        await session.flush()
        return order

    order = await create(label="a")
    assert order.label == "a"


async def test_an_explicit_lock_timeout_warns_on_a_dialect_that_cannot_honour_it():
    @independent_transaction(lock_timeout="500ms")
    async def bounded(session):
        return 1

    with pytest.warns(UserWarning, match="has no effect on the 'sqlite' dialect"):
        assert await bounded() == 1


async def test_a_bad_lock_timeout_is_refused_at_decoration_time():
    with pytest.raises(ValueError, match="is not a duration"):

        @independent_transaction(lock_timeout="soon")
        async def bounded(session):
            pass


async def test_the_default_lock_timeout_is_quiet():
    """It was never a choice the caller made, so it must not warn."""

    @independent_transaction
    async def quiet(session):
        return 1

    assert await quiet() == 1


async def test_a_missing_async_factory_names_the_slot_to_fill():
    reset()
    with pytest.raises(ConfigurationError, match="async_session_factory"):
        await record(label="a")
