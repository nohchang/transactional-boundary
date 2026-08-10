"""The savepoint and REQUIRES_NEW contracts on a real engine, asynchronously.

The URL is derived from TXBOUND_POSTGRES_URL by swapping the driver rather than
read from a second environment variable: one variable that CI already sets
cannot drift out of step with the synchronous suite, and a second one would
silently skip this whole file the day someone set only the first.
"""

import asyncio
import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from txbound._config import configure, reset
from txbound._guard import install_boundary_guard
from txbound.asyncio import independent_transaction, transactional

from .conftest import Base, Order, User

_SYNC_URL = os.environ.get("TXBOUND_POSTGRES_URL")
POSTGRES_URL = (
    _SYNC_URL.replace("postgresql+psycopg2://", "postgresql+asyncpg://")
    if _SYNC_URL
    else None
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not POSTGRES_URL,
        reason="TXBOUND_POSTGRES_URL not set — savepoint semantics need a real engine",
    ),
]


@pytest_asyncio.fixture
async def pg_async_factory():
    engine = create_async_engine(POSTGRES_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(bind=engine, autoflush=False)
    # Hands out tracked sessions and closes them all afterwards, for the same
    # reason tests/conftest.py does -- see the note there. Here it matters
    # twice over: an unclosed session left "idle in transaction" also blocks
    # the DROP TABLE below.
    handed_out = []

    def factory():
        session = maker()
        handed_out.append(session)
        return session

    reset()
    configure(async_session_factory=factory)
    yield factory
    reset()
    for session in handed_out:
        await session.close()
    # Every session a test opens must be closed. One left "idle in transaction"
    # holds ACCESS SHARE on these tables and DROP TABLE waits behind it — on
    # PostgreSQL that hangs the suite with no message. sqlite never showed this
    # because it does not take those locks. Bound the wait so a leak names
    # itself instead of stalling.
    async with engine.connect() as conn:
        await conn.execute(text("SET lock_timeout = '5s'"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.commit()
    await engine.dispose()


async def test_savepoint_isolates_inner_partial_write(pg_async_factory):
    """The whole point: outer swallows inner's failure, inner's write vanishes."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        async def inner(self, label):
            self.session.add(Order(label=label))
            raise ValueError("inner fails")

        @transactional
        async def outer(self, name, label):
            self.session.add(User(name=name))
            try:
                await self.inner(label)
            except ValueError:
                pass

    session = pg_async_factory()
    install_boundary_guard(session)
    await S(session).outer("kept", "discarded")
    await session.close()

    async with pg_async_factory() as check:
        user_count = (await check.execute(text("select count(*) from users"))).scalar()
        order_count = (
            await check.execute(text("select count(*) from orders"))
        ).scalar()
        assert user_count == 1, "outer write must survive"
        assert order_count == 0, "inner partial write must be gone"


async def test_independent_transaction_survives_outer_rollback(pg_async_factory):
    class S:
        def __init__(self, session):
            self.session = session

        @independent_transaction
        async def audit(self, session, *, label):
            session.add(Order(label=label))

        @transactional
        async def work(self):
            self.session.add(User(name="doomed"))
            await self.audit(label="kept")
            raise ValueError("outer fails")

    session = pg_async_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError):
        await S(session).work()
    await session.close()

    async with pg_async_factory() as check:
        user_count = (await check.execute(text("select count(*) from users"))).scalar()
        order_count = (
            await check.execute(text("select count(*) from orders"))
        ).scalar()
        assert user_count == 0
        assert order_count == 1


async def test_lock_timeout_applies_to_row_contention(pg_async_factory):
    """PostgreSQL applies lock_timeout to ordinary row-lock waits, so a row
    held by one independent transaction makes a second one contending for the
    *same row* fail fast rather than hang until the pool gives up.

    Each ``@independent_transaction`` call opens a brand-new session from the
    factory's pool, so ``holder`` and ``contender`` genuinely run on two
    different backends -- there is no reentrancy trap to route around here
    the way the advisory-lock case needs one, because a row lock is only ever
    visible to *other* backends in the first place.

    Raised as ``DBAPIError``, not ``OperationalError``: asyncpg's error
    translation maps ``LockNotAvailableError`` through its ``PostgresError``
    ancestor to the dialect's generic ``Error``, one step short of the
    ``OperationalError`` that psycopg2's translation gives the same condition
    on the synchronous side (see ``test_postgres.py``'s
    ``test_lock_timeout_applies_to_advisory_lock``). Both are the same
    SQLSTATE (55P03) surfacing through different drivers' mappings.
    """
    seed = pg_async_factory()
    seed.add(User(id=1, name="row"))
    await seed.commit()

    locked = asyncio.Event()
    release = asyncio.Event()

    @independent_transaction
    async def holder(session):
        await session.execute(text("SELECT id FROM users WHERE id = 1 FOR UPDATE"))
        locked.set()
        await release.wait()

    @independent_transaction(lock_timeout="200ms")
    async def contender(session):
        await locked.wait()
        await session.execute(text("UPDATE users SET name = 'x' WHERE id = 1"))

    holder_task = asyncio.create_task(holder())
    try:
        with pytest.raises(DBAPIError, match="lock timeout"):
            await contender()
    finally:
        release.set()
        await holder_task


async def test_lock_timeout_none_waits_instead_of_raising(pg_async_factory):
    """``lock_timeout=None`` applies no limit at all -- a waiter must sit
    behind the held row for as long as it takes, rather than raising."""
    seed = pg_async_factory()
    seed.add(User(id=1, name="row"))
    await seed.commit()

    locked = asyncio.Event()

    @independent_transaction
    async def holder(session):
        await session.execute(text("SELECT id FROM users WHERE id = 1 FOR UPDATE"))
        locked.set()
        await asyncio.sleep(0.3)
        # Returning commits, which releases the row lock.

    @independent_transaction(lock_timeout=None)
    async def waiter(session):
        await locked.wait()
        await session.execute(text("UPDATE users SET name = 'waited' WHERE id = 1"))

    holder_task = asyncio.create_task(holder())
    await waiter()  # must not raise -- it has to wait for holder to release
    await holder_task

    async with pg_async_factory() as check:
        name = (
            await check.execute(text("SELECT name FROM users WHERE id = 1"))
        ).scalar()
        assert name == "waited"


async def test_a_delegating_outer_rolls_the_inner_back(pg_async_factory):
    """The async half of the same shape — see the synchronous file for why it
    is worth asserting on a backend that has never got it wrong."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        async def inner(self):
            self.session.add(Order(label="inner"))
            await self.session.flush()

        @transactional
        async def delegate_then_raise(self):
            await self.inner()
            raise ValueError("boom")

    session = pg_async_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError, match="boom"):
        await S(session).delegate_then_raise()
    await session.close()

    check = pg_async_factory()
    assert (await check.execute(text("select count(*) from orders"))).scalar() == 0
    await check.close()
