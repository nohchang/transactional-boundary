import pytest
import pytest_asyncio
from sqlalchemy import Column, Integer, String, create_engine, event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"
    id = Column(Integer, primary_key=True)
    # A length, because MySQL and MariaDB refuse to build a VARCHAR without
    # one. SQLite and PostgreSQL are indifferent, so this costs the existing
    # suites nothing and lets tests/test_mysql.py share these models rather
    # than declaring a second, drifting pair.
    label = Column(String(255), nullable=False)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    name = Column(String(255), nullable=False)


@pytest.fixture
def engine(tmp_path):
    # File-backed, not ``sqlite://``. An in-memory SQLite URL uses
    # SingletonThreadPool, which hands the same connection to every checkout —
    # so @independent_transaction would land on the caller's own connection and
    # its commit would commit the caller's uncommitted work. txbound rejects
    # that pool outright (see _guard.shared_connection_pool_name); a file gives
    # the default pool and one connection per session, which is what the
    # REQUIRES_NEW tests need in order to prove anything.
    #
    # pysqlite does not emit BEGIN before SAVEPOINT, which would open savepoints
    # outside any transaction and make their RELEASE behave as a commit. Taking
    # BEGIN control away from the driver is SQLAlchemy's documented fix; without
    # it, savepoint assertions here would pass for the wrong reason.
    engine = create_engine(f"sqlite:///{tmp_path}/test.db")

    @event.listens_for(engine, "connect")
    def _disable_driver_begin(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def _emit_begin(conn):
        conn.exec_driver_sql("BEGIN")

    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session_factory(engine):
    """A factory that closes every session it hands out.

    Tests assert against a throwaway session all over the place --
    ``session_factory().query(Order).count()`` -- and never close it. Against
    the old in-memory engine that was harmless: one shared connection for the
    whole suite. On a file-backed engine each of those holds its own
    connection until the garbage collector reaches it, and sqlite3 emits a
    ResourceWarning when it does. ``filterwarnings = ["error"]`` turns that
    into a failure, and because it surfaces from ``gc.collect()`` it is
    attributed to whichever test happened to be running at the time -- almost
    never the one that leaked, and only on interpreters whose GC timing
    exposes it (3.13 did; 3.11 and 3.12 did not).

    Closing them here keeps the terse assertions and removes the leak, rather
    than making every call site manage a session it only needs for one query.
    """
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    handed_out = []

    def factory():
        session = maker()
        handed_out.append(session)
        return session

    yield factory
    for session in handed_out:
        session.close()


@pytest_asyncio.fixture
async def async_engine(tmp_path):
    """File-backed, for the reason the synchronous ``engine`` fixture is, plus
    one more: ``sqlite+aiosqlite://`` (in memory) defaults to StaticPool, which
    txbound rejects outright -- so an in-memory async engine cannot run the
    @independent_transaction tests at all.

    The BEGIN control below is wired to ``engine.sync_engine``: Core events
    live on the synchronous engine underneath, and an AsyncEngine has none of
    its own. Without it, pysqlite opens savepoints outside any transaction and
    their RELEASE behaves as a commit -- see tests/test_async_rig.py, which
    fails if this is removed.
    """
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/test.db")

    @event.listens_for(engine.sync_engine, "connect")
    def _disable_driver_begin(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _emit_begin(conn):
        conn.exec_driver_sql("BEGIN")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def async_session_factory(async_engine):
    """A factory that closes every session it hands out -- the same reason the
    synchronous one does, and with the same consequence if it does not: an
    unclosed session holds its connection until the garbage collector reaches
    it, and ``filterwarnings = ["error"]`` turns the resulting ResourceWarning
    into a failure attributed to whichever test was running at the time.
    """
    maker = async_sessionmaker(bind=async_engine, autoflush=False)
    handed_out = []

    def factory():
        session = maker()
        handed_out.append(session)
        return session

    yield factory
    for session in handed_out:
        await session.close()
