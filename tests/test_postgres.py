import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from txbound._config import configure, reset
from txbound._core import independent_transaction, transactional
from txbound._guard import BoundaryError, install_boundary_guard

from .conftest import Base, Order, User

POSTGRES_URL = os.environ.get("TXBOUND_POSTGRES_URL")

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="TXBOUND_POSTGRES_URL not set — savepoint semantics need a real engine",
)


@pytest.fixture
def pg_factory():
    engine = create_engine(POSTGRES_URL)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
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
    configure(session_factory=factory)
    yield factory
    reset()
    for session in handed_out:
        session.close()
    # Every session a test opens must be closed. One left "idle in transaction"
    # holds ACCESS SHARE on these tables and DROP TABLE waits behind it — on
    # PostgreSQL that hangs the suite with no message. sqlite never showed this
    # because it does not take those locks. Bound the wait so a leak names
    # itself instead of stalling.
    with engine.connect() as conn:
        conn.execute(text("SET lock_timeout = '5s'"))
        Base.metadata.drop_all(conn)
        conn.commit()
    engine.dispose()


def test_savepoint_isolates_inner_partial_write(pg_factory):
    """The whole point: outer swallows inner's failure, inner's write vanishes."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        def inner(self, label):
            self.session.add(Order(label=label))
            raise ValueError("inner fails")

        @transactional
        def outer(self, name, label):
            self.session.add(User(name=name))
            try:
                self.inner(label)
            except ValueError:
                pass

    session = pg_factory()
    install_boundary_guard(session)
    S(session).outer("kept", "discarded")
    session.close()

    with pg_factory() as check:
        assert check.query(User).count() == 1, "outer write must survive"
        assert check.query(Order).count() == 0, "inner partial write must be gone"


def test_three_level_nesting(pg_factory):
    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        def level3(self):
            self.session.add(Order(label="l3"))
            raise ValueError("deepest fails")

        @transactional
        def level2(self):
            self.session.add(Order(label="l2"))
            try:
                self.level3()
            except ValueError:
                pass

        @transactional
        def level1(self):
            self.session.add(User(name="l1"))
            self.level2()

    session = pg_factory()
    install_boundary_guard(session)
    S(session).level1()
    session.close()

    with pg_factory() as check:
        assert check.query(User).count() == 1
        labels = {o.label for o in check.query(Order).all()}
        assert labels == {"l2"}, "level3 rolled back, level2 kept"


def test_read_only_join_savepoint_isolates_write_on_real_engine(pg_factory):
    """Important 7, authoritative version: a write attempted inside a
    read_only=True join must vanish via the savepoint, and the outer's own
    write (committed after the joined stretch swallows the error) must
    survive. sqlite proved the Python-level bookkeeping; this proves the
    actual ROLLBACK TO SAVEPOINT against a real transaction."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        def outer(self):
            self.session.add(User(name="kept"))
            try:
                self.readonly_but_writes()
            except BoundaryError:
                pass

        @transactional(read_only=True)
        def readonly_but_writes(self):
            self.session.add(Order(label="discarded"))

    session = pg_factory()
    install_boundary_guard(session)
    S(session).outer()
    session.close()

    with pg_factory() as check:
        assert check.query(User).count() == 1, "the outer write must survive"
        assert check.query(Order).count() == 0, (
            "the read-only join's write must be gone"
        )


def test_write_after_read_only_join_returns_still_commits_on_real_engine(pg_factory):
    """The outer's WRITABLE must come back once a well-behaved read-only join
    returns, on a real transaction, so the outer keeps writing and commits
    both its own writes."""

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        def outer(self):
            self.session.add(User(name="before"))
            count = self.read_count()
            self.session.add(User(name=f"after-{count}"))

        @transactional(read_only=True)
        def read_count(self):
            return self.session.query(User).count()

    session = pg_factory()
    install_boundary_guard(session)
    S(session).outer()
    session.close()

    with pg_factory() as check:
        names = sorted(u.name for u in check.query(User).all())
        assert names == ["after-1", "before"]


def test_bulk_insert_mappings_outside_boundary_is_rejected_on_real_engine(pg_factory):
    """Important 6, authoritative version: the fourth write shape is caught
    on a real Connection, not just sqlite's in-process one."""
    session = pg_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.bulk_insert_mappings(Order, [{"id": 1, "label": "x"}])
    session.close()

    with pg_factory() as check:
        assert check.query(Order).count() == 0


def test_independent_transaction_survives_outer_rollback(pg_factory):
    class S:
        def __init__(self, session):
            self.session = session

        @independent_transaction
        def audit(self, session, *, label):
            session.add(Order(label=label))

        @transactional
        def work(self):
            self.session.add(User(name="doomed"))
            self.audit(label="kept")
            raise ValueError("outer fails")

    session = pg_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError):
        S(session).work()
    session.close()

    with pg_factory() as check:
        assert check.query(User).count() == 0
        assert check.query(Order).count() == 1


def test_lock_timeout_applies_to_advisory_lock(pg_factory):
    """PostgreSQL applies lock_timeout to advisory lock waits, so a held lock
    fails fast rather than hanging until the connection pool gives up."""

    @independent_transaction(lock_timeout="100ms")
    def impatient(session):
        session.execute(text("SELECT pg_advisory_xact_lock(4242)"))

    # The holder needs its own engine. pg_factory's sessions share one pool, and
    # Session.commit() returns the connection to it -- so impatient() was handed
    # the very backend that already held the lock. Advisory locks are re-entrant
    # within a backend, so the two sides never contended and the test passed for
    # the wrong reason. A separate engine makes them genuinely different clients.
    #
    # A raw Connection rather than a Session: Connection.commit() keeps the
    # connection checked out, and a session-level advisory lock lives on the
    # backend, so the lock survives the commit exactly as intended.
    holder_engine = create_engine(POSTGRES_URL)
    holder = holder_engine.connect()
    try:
        holder.execute(text("SELECT pg_advisory_lock(4242)"))
        holder.commit()

        with pytest.raises(OperationalError):
            impatient()
    finally:
        # Must run even if the assertion above fails, or the lock outlives the
        # test and the fixture's DROP TABLE queues behind it.
        holder.execute(text("SELECT pg_advisory_unlock_all()"))
        holder.commit()
        holder.close()
        holder_engine.dispose()


def test_a_delegating_outer_rolls_the_inner_back(pg_factory):
    """The shape that silently committed on an unconfigured SQLite engine: an
    outer boundary that writes nothing of its own before calling the inner.

    PostgreSQL opens the transaction before the first statement, so the
    savepoint always lands inside one and the guarantee holds without any
    engine-level help. This is the assertion that says the SQLite refusal is
    SQLite's alone — see tests/test_sqlite_savepoint.py.
    """

    class S:
        def __init__(self, session):
            self.session = session

        @transactional
        def inner(self):
            self.session.add(Order(label="inner"))
            self.session.flush()

        @transactional
        def delegate_then_raise(self):
            self.inner()  # the outer itself has written nothing yet
            raise ValueError("boom")

    session = pg_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError, match="boom"):
        S(session).delegate_then_raise()
    session.close()

    with pg_factory() as check:
        assert check.query(Order).count() == 0
