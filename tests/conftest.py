import pytest
from sqlalchemy import Column, Integer, String, create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker


class Base(DeclarativeBase):
    pass


class Order(Base):
    __tablename__ = "orders"
    id = Column(Integer, primary_key=True)
    label = Column(String, nullable=False)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    name = Column(String, nullable=False)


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
    return sessionmaker(bind=engine, autocommit=False, autoflush=False)
