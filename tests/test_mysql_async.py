"""The savepoint and REQUIRES_NEW contracts on MySQL and MariaDB, asynchronously.

The URL is derived from TXBOUND_MYSQL_URL by swapping the driver rather than
read from a second environment variable: one variable that CI already sets
cannot drift out of step with the synchronous suite, and a second one would
silently skip this whole file the day someone set only the first.
"""

import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from txbound._config import configure, reset
from txbound._guard import BoundaryError, install_boundary_guard
from txbound.asyncio import independent_transaction, transactional

from .conftest import Base, Order, User

_SYNC_URL = os.environ.get("TXBOUND_MYSQL_URL")
MYSQL_URL = (
    _SYNC_URL.replace("mysql+pymysql://", "mysql+aiomysql://") if _SYNC_URL else None
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not MYSQL_URL,
        reason="TXBOUND_MYSQL_URL not set — savepoint semantics need a real engine",
    ),
]


@pytest_asyncio.fixture
async def mysql_async_factory():
    engine = create_async_engine(MYSQL_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(bind=engine, autoflush=False)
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
    # DROP TABLE waits on a metadata lock; lock_wait_timeout bounds that wait
    # so a leaked session names itself instead of stalling the suite. Same
    # reason the synchronous fixture does it.
    async with engine.connect() as conn:
        await conn.execute(text("SET SESSION lock_wait_timeout = 5"))
        await conn.run_sync(Base.metadata.drop_all)
        await conn.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_savepoint_isolates_inner_partial_write(mysql_async_factory):
    """The whole point, awaited: outer swallows inner's failure, inner's write
    vanishes."""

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

    session = mysql_async_factory()
    install_boundary_guard(session)
    await S(session).outer("kept", "discarded")
    await session.close()

    check = mysql_async_factory()
    assert await check.scalar(text("SELECT count(*) FROM users")) == 1
    assert await check.scalar(text("SELECT count(*) FROM orders")) == 0


@pytest.mark.asyncio
async def test_three_level_nesting(mysql_async_factory):
    """The async counterpart of the synchronous three-level test: the
    deepest boundary's savepoint rolls back on its own, independently of the
    savepoint between it and the outermost."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        async def level3(self):
            self.session.add(Order(label="l3"))
            raise ValueError("deepest fails")

        @transactional
        async def level2(self):
            self.session.add(Order(label="l2"))
            try:
                await self.level3()
            except ValueError:
                pass

        @transactional
        async def level1(self):
            self.session.add(User(name="l1"))
            await self.level2()

    session = mysql_async_factory()
    install_boundary_guard(session)
    await S(session).level1()
    await session.close()

    check = mysql_async_factory()
    assert await check.scalar(text("SELECT count(*) FROM users")) == 1
    result = await check.execute(text("SELECT label FROM orders"))
    labels = set(result.scalars().all())
    assert labels == {"l2"}, "level3 rolled back, level2 kept"


@pytest.mark.asyncio
async def test_read_only_join_savepoint_isolates_write(mysql_async_factory):
    """A write attempted inside a read_only=True join must vanish via the
    savepoint, awaited."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        async def outer(self):
            self.session.add(User(name="kept"))
            try:
                await self.readonly_but_writes()
            except BoundaryError:
                pass

        @transactional(read_only=True)
        async def readonly_but_writes(self):
            self.session.add(Order(label="discarded"))

    session = mysql_async_factory()
    install_boundary_guard(session)
    await S(session).outer()
    await session.close()

    check = mysql_async_factory()
    assert await check.scalar(text("SELECT count(*) FROM users")) == 1
    assert await check.scalar(text("SELECT count(*) FROM orders")) == 0


@pytest.mark.asyncio
async def test_write_after_read_only_join_returns_still_commits(mysql_async_factory):
    """The outer's WRITABLE must come back once a well-behaved read-only join
    returns, so the outer keeps writing and commits both its own writes,
    awaited."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        async def outer(self):
            self.session.add(User(name="before"))
            count = await self.read_count()
            self.session.add(User(name=f"after-{count}"))

        @transactional(read_only=True)
        async def read_count(self):
            return await self.session.scalar(text("SELECT count(*) FROM users"))

    session = mysql_async_factory()
    install_boundary_guard(session)
    await S(session).outer()
    await session.close()

    check = mysql_async_factory()
    result = await check.execute(text("SELECT name FROM users"))
    names = sorted(result.scalars().all())
    assert names == ["after-1", "before"]


@pytest.mark.asyncio
async def test_bulk_insert_mappings_outside_boundary_is_rejected(mysql_async_factory):
    """The fourth write shape, reached the way an AsyncSession reaches it:
    ``bulk_insert_mappings`` has no async form of its own, so callers go
    through ``run_sync``. The 1.0.0 changelog documents that the guard
    follows it there; this is the assertion that it does on a real
    connection, not just against a mocked one."""
    session = mysql_async_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        await session.run_sync(
            lambda sync_session: sync_session.bulk_insert_mappings(
                Order, [{"id": 1, "label": "x"}]
            )
        )
    await session.close()

    check = mysql_async_factory()
    assert await check.scalar(text("SELECT count(*) FROM orders")) == 0


@pytest.mark.asyncio
async def test_independent_transaction_survives_outer_rollback(mysql_async_factory):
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

    session = mysql_async_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError):
        await S(session).work()
    await session.close()

    check = mysql_async_factory()
    assert await check.scalar(text("SELECT count(*) FROM users")) == 0
    assert await check.scalar(text("SELECT count(*) FROM orders")) == 1


@pytest.mark.asyncio
async def test_lock_timeout_warns_because_only_postgresql_honours_it(
    mysql_async_factory,
):
    """lock_timeout is documented as PostgreSQL-only, and passing it elsewhere
    must warn rather than quietly do nothing -- otherwise a caller believes
    they have a bound on lock waits when they do not. This is the async
    counterpart of the assertion that the documented dialect gate actually
    fires on a real MySQL server, not just against the sqlite dialect name.

    ``mysql_async_factory`` is taken but never called: the fixture's
    ``configure(async_session_factory=...)`` side effect is what
    ``@independent_transaction`` needs, the same reason the synchronous test
    takes ``mysql_factory`` without calling it.
    """

    @independent_transaction(lock_timeout="100ms")
    async def bounded(session):
        await session.execute(text("SELECT 1"))

    with pytest.warns(UserWarning, match="has no effect on the 'mysql' dialect"):
        await bounded()


@pytest.mark.asyncio
async def test_a_delegating_outer_rolls_the_inner_back(mysql_async_factory):
    """An outer boundary that writes nothing of its own before calling the
    inner. The async counterpart of the claim _boundary.py makes about every
    dialect but SQLite."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        async def inner(self):
            self.session.add(Order(label="inner"))
            await self.session.flush()

        @transactional
        async def delegate_then_raise(self):
            await self.inner()  # the outer itself has written nothing yet
            raise ValueError("boom")

    session = mysql_async_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError, match="boom"):
        await S(session).delegate_then_raise()
    await session.close()

    check = mysql_async_factory()
    assert await check.scalar(text("SELECT count(*) FROM orders")) == 0
