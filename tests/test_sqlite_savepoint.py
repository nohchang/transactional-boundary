"""The savepoint refusal on a SQLite engine that has not taken BEGIN control.

The rest of the suite runs on the ``engine``/``async_engine`` fixtures, which
issue an explicit ``BEGIN`` (see tests/conftest.py). That is the *fixed*
configuration, and it is exactly why a green suite there proved nothing about
this: pysqlite and aiosqlite do not emit ``BEGIN`` until they see DML, so on a
plain SQLite engine a joined boundary's ``SAVEPOINT`` lands outside any
transaction and its ``RELEASE`` commits outright. A delegating outer — one that
only orchestrates and writes nothing itself, which is the shape the README's
*Composing services* section teaches — is the case that reaches it.

So these tests build their own engines, both configurations, and assert on both
directions: the refusal fires where the guarantee cannot hold, and does not fire
anywhere else.
"""

from __future__ import annotations

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

import txbound
import txbound.asyncio as tba
from txbound._config import ConfigurationError

from .conftest import Base, Order, User


def _take_begin_control(sync_engine) -> None:
    """SQLAlchemy's documented fix, and the one the refusal's message hands the
    reader to paste."""

    @event.listens_for(sync_engine, "connect")
    def _disable_driver_begin(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(sync_engine, "begin")
    def _emit_begin(conn):
        conn.exec_driver_sql("BEGIN")


@pytest.fixture(params=[False, True], ids=["driver-begin", "explicit-begin"])
def plain_engine(request, tmp_path):
    """A file-backed SQLite engine, with and without BEGIN control."""
    engine = create_engine(f"sqlite:///{tmp_path}/plain.db")
    if request.param:
        _take_begin_control(engine)
    Base.metadata.create_all(engine)
    yield engine, request.param
    engine.dispose()


@pytest.fixture
def uncontrolled_engine(tmp_path):
    """A file-backed SQLite engine that has *not* taken BEGIN control.

    Deliberately not parametrised. A test that reads the refusal's own text has
    nothing to assert on an engine where the refusal cannot fire, and skipping
    that half would leave the suite with a permanent skip -- which the release
    workflow refuses outright, on the grounds that a publishing run must not
    carry coverage that quietly did not happen.
    """
    engine = create_engine(f"sqlite:///{tmp_path}/uncontrolled.db")
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest_asyncio.fixture(params=[False, True], ids=["driver-begin", "explicit-begin"])
async def plain_async_engine(request, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/plain_async.db")
    if request.param:
        _take_begin_control(engine.sync_engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine, request.param
    await engine.dispose()


class Composed:
    """The README's *Composing services* shape: the outer only delegates."""

    def __init__(self, session):
        self.session = session

    @txbound.transactional
    def inner(self):
        self.session.add(Order(label="inner"))
        self.session.flush()

    @txbound.transactional
    def delegate_then_raise(self):
        self.inner()  # the outer itself has written nothing yet
        raise RuntimeError("boom")

    @txbound.transactional
    def write_then_delegate_then_raise(self):
        self.session.add(Order(label="outer"))
        self.session.flush()  # the driver has begun a real transaction now
        self.inner()
        raise RuntimeError("boom")

    @txbound.transactional
    def add_only_then_delegate_then_raise(self):
        # No explicit flush. ``begin_nested()`` flushes this before it emits
        # SAVEPOINT, so the savepoint still lands inside a real transaction —
        # which is why this shape must not be refused.
        self.session.add(Order(label="outer"))
        self.inner()
        raise RuntimeError("boom")

    @txbound.transactional
    def add_only_then_swallow_the_inner(self):
        """The README's *Composing services* narrative, verbatim in shape: the
        outer adds, the inner fails, the outer swallows and commits."""
        self.session.add(User(name="signup"))
        try:
            self.inner_that_fails()
        except ValueError:
            pass

    @txbound.transactional
    def inner_that_fails(self):
        self.session.add(Order(label="gift"))
        self.session.flush()
        raise ValueError("gift failed")

    @txbound.transactional(read_only=True)
    def inner_read(self):
        return self.session.execute(select(Order.label)).scalars().all()

    @txbound.transactional
    def read_then_write(self):
        # A write outer that reads before it writes — the ordinary
        # orchestrator, and the only shape a read-only-arm check would hit.
        self.inner_read()
        self.session.add(Order(label="after-read"))

    @txbound.transactional(read_only=True)
    def read_only_outer_and_inner(self):
        return self.inner_read()

    @txbound.transactional
    def query_then_delegate_then_raise(self):
        # Not "only delegated" — a real SELECT ran first. pysqlite still opens
        # no transaction for it, so the refusal is right and its wording has to
        # describe this reader too.
        self.session.execute(select(Order.label)).scalars().all()
        self.inner()
        raise RuntimeError("boom")

    @txbound.transactional
    def core_dml_then_delegate_then_raise(self):
        # Core DML goes straight to the database, so the transaction is open
        # and there is nothing pending. No explicit flush, deliberately.
        self.session.execute(insert(Order).values(label="outer"))
        self.inner()
        raise RuntimeError("boom")


class AsyncComposed:
    def __init__(self, session):
        self.session = session

    @tba.transactional
    async def inner(self):
        self.session.add(Order(label="inner"))
        await self.session.flush()

    @tba.transactional
    async def delegate_then_raise(self):
        await self.inner()
        raise RuntimeError("boom")

    @tba.transactional
    async def write_then_delegate_then_raise(self):
        self.session.add(Order(label="outer"))
        await self.session.flush()
        await self.inner()
        raise RuntimeError("boom")

    @tba.transactional
    async def add_only_then_delegate_then_raise(self):
        self.session.add(Order(label="outer"))
        await self.inner()
        raise RuntimeError("boom")

    @tba.transactional(read_only=True)
    async def inner_read(self):
        return (await self.session.execute(select(Order.label))).scalars().all()

    @tba.transactional
    async def read_then_write(self):
        await self.inner_read()
        self.session.add(Order(label="after-read"))

    @tba.transactional
    async def core_dml_then_delegate_then_raise(self):
        await self.session.execute(insert(Order).values(label="outer"))
        await self.inner()
        raise RuntimeError("boom")


def _labels(maker):
    session = maker()
    try:
        return sorted(session.execute(select(Order.label)).scalars())
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# The blocker itself                                                          #
# --------------------------------------------------------------------------- #
def test_a_delegating_outer_is_refused_until_begin_control_is_taken(plain_engine):
    """Without the refusal this commits ``inner`` through the outer's rollback,
    silently. With it, either the engine is configured and the rollback works,
    or the boundary refuses to open — never a partial commit."""
    engine, has_begin_control = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()

    if has_begin_control:
        with pytest.raises(RuntimeError, match="boom"):
            Composed(session).delegate_then_raise()
    else:
        with pytest.raises(ConfigurationError, match="SAVEPOINT"):
            Composed(session).delegate_then_raise()
        session.rollback()

    session.close()
    assert _labels(maker) == []


@pytest.mark.asyncio
async def test_a_delegating_async_outer_is_refused_the_same_way(plain_async_engine):
    engine, has_begin_control = plain_async_engine
    maker = async_sessionmaker(bind=engine, autoflush=False)
    session = maker()

    if has_begin_control:
        with pytest.raises(RuntimeError, match="boom"):
            await AsyncComposed(session).delegate_then_raise()
    else:
        with pytest.raises(ConfigurationError, match="SAVEPOINT"):
            await AsyncComposed(session).delegate_then_raise()
        await session.rollback()

    await session.close()
    probe = maker()
    assert sorted((await probe.execute(select(Order.label))).scalars()) == []
    await probe.close()


def test_the_refusal_carries_the_two_listeners_to_paste(uncontrolled_engine):
    """A ConfigurationError the reader cannot act on is no better than the
    silent commit it replaced, so the remedy is in the message verbatim."""
    engine = uncontrolled_engine
    session = sessionmaker(bind=engine, autocommit=False, autoflush=False)()
    with pytest.raises(ConfigurationError) as exc:
        Composed(session).delegate_then_raise()
    message = str(exc.value)
    session.rollback()
    session.close()

    assert 'event.listens_for(engine, "connect")' in message
    assert "dbapi_connection.isolation_level = None" in message
    assert 'event.listens_for(engine, "begin")' in message
    assert 'conn.exec_driver_sql("BEGIN")' in message
    assert "engine.sync_engine" in message  # the AsyncEngine variant
    assert "test_sqlite_savepoint.py" in message  # finding 7's location


def test_an_outer_that_queried_first_is_still_refused_and_told_why(plain_engine):
    """A SELECT starts no transaction on pysqlite, so an outer that read before
    delegating is still in autocommit and still loses the inner's write.

    The refusal is right there — but it used to say the outer "has only
    delegated so far", which that reader recognises as untrue of themselves and
    concludes the check has misdiagnosed them. Naming the SELECT in the message
    is what keeps them from hunting for a bug instead of pasting the remedy.
    """
    engine, has_begin_control = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()

    if has_begin_control:
        with pytest.raises(RuntimeError, match="boom"):
            Composed(session).query_then_delegate_then_raise()
        session.close()
        assert _labels(maker) == []
        return

    with pytest.raises(ConfigurationError) as exc:
        Composed(session).query_then_delegate_then_raise()
    message = str(exc.value)
    session.rollback()
    session.close()
    assert _labels(maker) == []

    assert "SELECT" in message
    assert "no write of its own" in message
    assert "only delegated" not in message


# --------------------------------------------------------------------------- #
# Where it must not fire                                                      #
# --------------------------------------------------------------------------- #
def test_an_outer_that_wrote_first_is_not_refused(plain_engine):
    """The driver begins a real transaction on the outer's own flush, so the
    savepoint lands inside one and the guarantee holds — on both
    configurations. Refusing here would break a shape that works."""
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()
    with pytest.raises(RuntimeError, match="boom"):
        Composed(session).write_then_delegate_then_raise()
    session.close()
    assert _labels(maker) == []


@pytest.mark.asyncio
async def test_an_async_outer_that_wrote_first_is_not_refused(plain_async_engine):
    engine, _ = plain_async_engine
    maker = async_sessionmaker(bind=engine, autoflush=False)
    session = maker()
    with pytest.raises(RuntimeError, match="boom"):
        await AsyncComposed(session).write_then_delegate_then_raise()
    await session.close()
    probe = maker()
    assert sorted((await probe.execute(select(Order.label))).scalars()) == []
    await probe.close()


def test_an_outer_that_only_added_is_not_refused(plain_engine):
    """The gap the explicit-flush test above cannot see.

    ``begin_nested()`` flushes the outer's pending ORM state *before* it emits
    ``SAVEPOINT``, and that flush is what starts the driver's transaction. So
    an outer that called ``session.add(...)`` and no ``flush()`` is safe — the
    savepoint lands inside a real transaction — and reading ``in_transaction``
    before that flush called it broken. Measuring after the flush the next line
    is about to do anyway is what makes the answer the true one.
    """
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()
    with pytest.raises(RuntimeError, match="boom"):
        Composed(session).add_only_then_delegate_then_raise()
    session.close()
    assert _labels(maker) == []


@pytest.mark.asyncio
async def test_an_async_outer_that_only_added_is_not_refused(plain_async_engine):
    engine, _ = plain_async_engine
    maker = async_sessionmaker(bind=engine, autoflush=False)
    session = maker()
    with pytest.raises(RuntimeError, match="boom"):
        await AsyncComposed(session).add_only_then_delegate_then_raise()
    await session.close()
    probe = maker()
    assert sorted((await probe.execute(select(Order.label))).scalars()) == []
    await probe.close()


def test_the_readme_composing_narrative_runs(plain_engine):
    """The section this refusal exists to protect must still work: the outer
    adds without flushing, the inner fails, the outer swallows, and only the
    inner's write disappears."""
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()
    Composed(session).add_only_then_swallow_the_inner()
    session.close()
    check = maker()
    assert [u.name for u in check.query(User).all()] == ["signup"]
    assert _labels(maker) == []
    check.close()


def test_a_read_only_join_is_never_checked(plain_engine):
    """The check is on the write arm only.

    A read-only join writes nothing, so its own RELEASE loses nothing — and the
    shape a read-only-arm check actually hits is not "an app that only reads"
    (``outer_is_writable`` turns a read-only inner under a read-only outer away
    first) but a write outer that reads before it writes. Refusing that told a
    correct orchestrator a data-loss story about a SELECT.
    """
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()
    Composed(session).read_then_write()
    session.close()
    assert _labels(maker) == ["after-read"]


@pytest.mark.asyncio
async def test_an_async_read_only_join_is_never_checked(plain_async_engine):
    engine, _ = plain_async_engine
    maker = async_sessionmaker(bind=engine, autoflush=False)
    session = maker()
    await AsyncComposed(session).read_then_write()
    await session.close()
    probe = maker()
    assert sorted((await probe.execute(select(Order.label))).scalars()) == [
        "after-read"
    ]
    await probe.close()


def test_an_outer_that_wrote_core_dml_is_not_refused(plain_engine):
    """The row that makes flushing strictly better than reading pending state.

    ``session.execute(insert(...))`` goes straight to the database: the driver's
    transaction is open and ``pending_write_summary`` is ``None``. So a check
    "simplified" to ``if pending_write_summary(session) is None: refuse`` would
    pass every other test in this file while refusing the commonest
    query-builder write. This is the cell that catches that.
    """
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()
    with pytest.raises(RuntimeError, match="boom"):
        Composed(session).core_dml_then_delegate_then_raise()
    session.close()
    assert _labels(maker) == []


@pytest.mark.asyncio
async def test_an_async_outer_that_wrote_core_dml_is_not_refused(plain_async_engine):
    engine, _ = plain_async_engine
    maker = async_sessionmaker(bind=engine, autoflush=False)
    session = maker()
    with pytest.raises(RuntimeError, match="boom"):
        await AsyncComposed(session).core_dml_then_delegate_then_raise()
    await session.close()
    probe = maker()
    assert sorted((await probe.execute(select(Order.label))).scalars()) == []
    await probe.close()


def test_the_flush_is_unreachable_from_a_read_only_outer(plain_engine):
    """The check now flushes before it measures, so it matters that it can
    never run while the guard would reject the flush.

    It cannot: the write arm is reached only under a writable outer, and a
    read-only outer either turns a read-only join away at ``outer_is_writable``
    or refuses a write join outright at ``resolve_ownership``. This pins that,
    on the engine where the check is live at all.
    """
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()
    assert Composed(session).read_only_outer_and_inner() == []
    session.close()


def test_a_boundary_that_joins_nothing_is_never_checked(plain_engine):
    """Only a *joined* boundary opens a savepoint. An owning boundary on the
    same unconfigured engine commits normally."""
    engine, _ = plain_engine
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = maker()

    class Solo:
        def __init__(self, session):
            self.session = session

        @txbound.transactional
        def write(self):
            self.session.add(Order(label="owning"))

    Solo(session).write()
    session.close()
    assert _labels(maker) == ["owning"]


def test_the_configured_fixture_engine_never_trips_it(session_factory):
    """The suite's own engine takes BEGIN control, so nothing here changes for
    it — this is the assertion that says so out loud rather than leaving it to
    be inferred from the other 500 tests still passing."""
    session = session_factory()
    with pytest.raises(RuntimeError, match="boom"):
        Composed(session).delegate_then_raise()
    assert session_factory().query(Order).count() == 0


def test_a_mock_session_is_not_dragged_through_a_connection(session_factory):
    """Unit tests substitute a mock for the session. It never reaches the
    check — ``outer_is_writable`` turns it away first — and must not start
    raising ``AttributeError`` from inside a boundary."""
    from unittest.mock import MagicMock

    mock = MagicMock()
    mock.info = {}

    class S:
        def __init__(self, session):
            self.session = session

        @txbound.transactional
        def inner(self):
            return "ran"

    service = S(mock)
    mock.info["tx_depth"] = 1
    mock.info["tx_writable"] = True
    assert service.inner() == "ran"
