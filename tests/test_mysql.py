"""The savepoint and REQUIRES_NEW contracts on MySQL and MariaDB.

One file, two servers. The suite is pointed at MariaDB by setting
TXBOUND_MYSQL_URL at it -- the wire protocol and the driver are the same, and
the contract asserted here is the same, so a second file would only give the
two servers room to drift apart.

The claim under test is one this package makes in _boundary.py and has never
checked: "PostgreSQL and every other dialect need none of this; their drivers
open the transaction before the first statement." SQLite is the one dialect
txbound knows defers BEGIN. If MySQL defers it too, that message is wrong and
_DEFERRED_BEGIN_DIALECT is incomplete -- test_a_delegating_outer_rolls_the_
inner_back below is the assertion that would say so.
"""

import os
import threading
from typing import Any

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from txbound._config import configure, reset
from txbound._core import independent_transaction, transactional
from txbound._guard import BoundaryError, install_boundary_guard

from .conftest import Base, Order, User

MYSQL_URL = os.environ.get("TXBOUND_MYSQL_URL")

pytestmark = pytest.mark.skipif(
    not MYSQL_URL,
    reason="TXBOUND_MYSQL_URL not set — savepoint semantics need a real engine",
)


@pytest.fixture
def mysql_factory():
    engine = create_engine(MYSQL_URL)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    maker = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    # Hands out tracked sessions and closes them all afterwards, for the same
    # reason tests/conftest.py does -- see the note there. Here it matters
    # twice over: an unclosed session holding row locks also blocks the
    # DROP TABLE below, which waits on a metadata lock.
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
    # DROP TABLE waits on a metadata lock, and an open session holds one. On
    # PostgreSQL the equivalent knob is lock_timeout; MySQL splits it, and the
    # one that governs metadata locks is lock_wait_timeout, in whole seconds.
    # Bound it so a leaked session names itself instead of stalling the suite.
    with engine.connect() as conn:
        conn.execute(text("SET SESSION lock_wait_timeout = 5"))
        Base.metadata.drop_all(conn)
        conn.commit()
    engine.dispose()


def test_savepoint_isolates_inner_partial_write(mysql_factory):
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

    session = mysql_factory()
    install_boundary_guard(session)
    S(session).outer("kept", "discarded")
    session.close()

    with mysql_factory() as check:
        assert check.query(User).count() == 1, "outer write must survive"
        assert check.query(Order).count() == 0, "inner partial write must be gone"


def test_three_level_nesting(mysql_factory):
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

    session = mysql_factory()
    install_boundary_guard(session)
    S(session).level1()
    session.close()

    with mysql_factory() as check:
        assert check.query(User).count() == 1
        labels = {o.label for o in check.query(Order).all()}
        assert labels == {"l2"}, "level3 rolled back, level2 kept"


def test_read_only_join_savepoint_isolates_write(mysql_factory):
    """A write attempted inside a read_only=True join must vanish via the
    savepoint, and the outer's own write must survive."""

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

    session = mysql_factory()
    install_boundary_guard(session)
    S(session).outer()
    session.close()

    with mysql_factory() as check:
        assert check.query(User).count() == 1, "the outer write must survive"
        assert check.query(Order).count() == 0, (
            "the read-only join's write must be gone"
        )


def test_write_after_read_only_join_returns_still_commits(mysql_factory):
    """The outer's WRITABLE must come back once a well-behaved read-only join
    returns, so the outer keeps writing and commits both its own writes."""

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

    session = mysql_factory()
    install_boundary_guard(session)
    S(session).outer()
    session.close()

    with mysql_factory() as check:
        names = sorted(u.name for u in check.query(User).all())
        assert names == ["after-1", "before"]


def test_bulk_insert_mappings_outside_boundary_is_rejected(mysql_factory):
    """The fourth write shape is caught on a real Connection here too."""
    session = mysql_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.bulk_insert_mappings(Order, [{"id": 1, "label": "x"}])
    session.close()

    with mysql_factory() as check:
        assert check.query(Order).count() == 0


def test_independent_transaction_survives_outer_rollback(mysql_factory):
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

    session = mysql_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError):
        S(session).work()
    session.close()

    with mysql_factory() as check:
        assert check.query(User).count() == 0
        assert check.query(Order).count() == 1


def test_lock_timeout_warns_because_only_postgresql_honours_it(mysql_factory):
    """lock_timeout is documented as PostgreSQL-only, and passing it elsewhere
    must warn rather than quietly do nothing -- otherwise a caller believes
    they have a bound on lock waits when they do not. This is the assertion
    that the documented dialect gate actually fires on a real MySQL server,
    not just against the sqlite dialect name."""

    @independent_transaction(lock_timeout="100ms")
    def bounded(session):
        session.execute(text("SELECT 1"))

    with pytest.warns(UserWarning, match="has no effect on the 'mysql' dialect"):
        bounded()


def test_a_delegating_outer_rolls_the_inner_back(mysql_factory):
    """The shape that silently committed on an unconfigured SQLite engine: an
    outer boundary that writes nothing of its own before calling the inner.

    _boundary.py claims every dialect but SQLite opens its transaction before
    the first statement, so the savepoint always lands inside one. This is the
    assertion that says so for MySQL. If it fails, _DEFERRED_BEGIN_DIALECT is
    incomplete and that is a library bug, not a MySQL limitation.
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

    session = mysql_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError, match="boom"):
        S(session).delegate_then_raise()
    session.close()

    with mysql_factory() as check:
        assert check.query(Order).count() == 0


def test_a_deadlock_in_a_joined_boundary_hollows_the_outer_commit(mysql_factory):
    """What actually happens when a deadlock reaches a joined @transactional,
    demonstrated against this package rather than against bare InnoDB.

    The rig: a guarded session runs an outer @transactional that writes row 1,
    then calls a joined inner @transactional (the shape whose failure the
    package promises to isolate in a SAVEPOINT) which tries to lock row 2. A
    competing plain connection locks row 2 first, modifies five other rows to
    make itself the more expensive transaction to roll back, then crosses to
    row 1 -- closing the cycle. InnoDB's deadlock detector generally picks the
    transaction that has done the least work as its victim, so the txbound
    side (one modified row) loses to the competitor (six).

    What was expected going in: the inner's locking statement would fail with
    error 1213 and that error would be what the outer's `except` catches. That
    is not what happens. The inner's SAVEPOINT is destroyed along with the
    rest of the transaction before txbound ever sees an error, so when the
    joined call's own exception handling tries to undo the savepoint (`session
    .begin_nested()`'s exit issuing `ROLLBACK TO SAVEPOINT`), *that* statement
    is what fails -- with error 1305, "SAVEPOINT ... does not exist". The 1213
    the driver originally raised is superseded before the outer ever sees it.

    Worse than a wrong error: the outer's own `commit()` then raises nothing
    at all. There is no open transaction left for it to commit, so the call
    succeeds and reports nothing wrong -- but the outer's own write (to row 1)
    is gone too, exactly as if it had never run. A caller that swallows the
    inner's failure, the documented and supported thing to do, walks away
    believing its own write is safely committed. This test's real assertion
    is a query against row 1 after everything finishes.

    If this ever asserts something different -- the original 1213 surfaces
    directly, or the outer's commit raises, or the outer's row does survive --
    that is not a reason to loosen this test. It means either InnoDB's
    behaviour changed (the README's claim needs rewriting) or the rig stopped
    reproducing a genuine deadlock with the txbound side as its victim (this
    test would then be pinning the wrong thing).

    The barriers make the interleaving deterministic rather than timed.
    """
    setup = mysql_factory()
    setup.execute(
        text(
            "INSERT INTO orders (id, label) VALUES "
            "(1, 'a'), (2, 'b'), (3, 'c'), (4, 'd'), (5, 'e'), (6, 'f'), "
            "(7, 'g')"
        )
    )
    setup.commit()
    setup.close()

    ready = threading.Barrier(2, timeout=30)
    crossed = threading.Barrier(2, timeout=30)
    results: dict[str, Any] = {}

    class S:
        def __init__(self, session):
            self.session = session
            self.inner_error: BaseException | None = None

        @transactional
        def inner(self):
            self.session.execute(
                text("UPDATE orders SET label = 'txb-inner' WHERE id = 2")
            )

        @transactional
        def outer(self):
            self.session.execute(
                text("UPDATE orders SET label = 'txb-outer' WHERE id = 1")
            )
            ready.wait()
            try:
                self.inner()
            except Exception as exc:
                # Broad on purpose: whatever surfaces here -- 1213, 1305, or
                # something else entirely -- is exactly what this test
                # measures. Narrowing the catch would mean guessing the
                # answer before running the rig, which is the mistake this
                # fix round exists to correct.
                self.inner_error = exc
            finally:
                crossed.wait()

    def run_boundary_side():
        session = None
        try:
            session = mysql_factory()
            # Same 20s lock-wait timeout as the competitor below, set before
            # the guard goes on and before any boundary opens -- without it
            # this side keeps the server default (50s), and on a
            # pathological no-deadlock path the `crossed` barrier below
            # (30s) would time out first, misreporting a timing bug as a
            # broken assertion about the outer's commit() instead.
            session.execute(text("SET SESSION innodb_lock_wait_timeout = 20"))
            install_boundary_guard(session)
            service = S(session)
            try:
                service.outer()
                results["outer_committed"] = True
            except Exception as exc:
                results["outer_exception"] = exc
            results["inner_error"] = service.inner_error
        except Exception as exc:
            # A thread that raises past this point becomes an unhandled
            # thread exception, which pytest turns into a warning and
            # filterwarnings=["error"] then turns into a failure with no
            # useful message. Capturing it here instead gives the assertions
            # below a real value to report.
            results["boundary_thread_crashed"] = exc
        finally:
            if session is not None:
                session.close()

    def run_competitor():
        engine = None
        conn = None
        try:
            engine = create_engine(MYSQL_URL)
            conn = engine.connect()
            conn.execute(text("SET SESSION innodb_lock_wait_timeout = 20"))
            conn.execute(text("UPDATE orders SET label = 'comp' WHERE id = 2"))
            # Six modified rows against the txbound side's one: InnoDB's
            # deadlock detector prefers to roll back whichever transaction
            # has done less work, so this is what makes the txbound side the
            # victim rather than a coin flip between the two.
            conn.execute(
                text("UPDATE orders SET label = 'comp' WHERE id IN (3,4,5,6,7)")
            )
            ready.wait()
            try:
                conn.execute(text("UPDATE orders SET label = 'comp' WHERE id = 1"))
            except Exception as exc:
                results["competitor_error"] = exc
            finally:
                crossed.wait()
            conn.rollback()
        except Exception as exc:
            results["competitor_thread_crashed"] = exc
        finally:
            if conn is not None:
                conn.close()
            if engine is not None:
                engine.dispose()

    threads = [
        threading.Thread(target=run_boundary_side),
        threading.Thread(target=run_competitor),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "the deadlock rig hung instead of deadlocking"

    assert "boundary_thread_crashed" not in results, (
        "the txbound side of the rig crashed instead of losing the deadlock: "
        f"{results.get('boundary_thread_crashed')!r}"
    )
    assert "competitor_thread_crashed" not in results, (
        "the competing connection crashed instead of winning the deadlock: "
        f"{results.get('competitor_thread_crashed')!r}"
    )

    inner_error = results.get("inner_error")
    competitor_error = results.get("competitor_error")
    assert (inner_error is None) != (competitor_error is None), (
        "exactly one side must be the deadlock's victim, got "
        f"inner_error={inner_error!r} competitor_error={competitor_error!r}"
    )
    assert inner_error is not None, (
        "the competing connection was chosen as the deadlock victim instead "
        "of the txbound side, which this rig biases against with six "
        f"modified rows to the txbound side's one; got {competitor_error!r}"
    )

    assert isinstance(inner_error, OperationalError), (
        f"expected an OperationalError from the joined inner call, got "
        f"{type(inner_error)!r}: {inner_error!r}"
    )
    code = inner_error.orig.args[0]
    assert code == 1305, (
        "expected MySQL error 1305 (SAVEPOINT ... does not exist) -- the "
        "joined call's own rollback-to-savepoint failing because InnoDB "
        f"already destroyed it -- got {code}: {inner_error.orig!r}"
    )

    assert results.get("outer_committed") is True, (
        "expected the outer boundary to finish and call commit() without "
        f"raising, got exception {results.get('outer_exception')!r} -- if "
        "that is a threading.BrokenBarrierError, the `crossed` barrier timed "
        "out before the deadlock happened rather than the outer boundary "
        "itself failing; check innodb_lock_wait_timeout on both sides"
    )

    with mysql_factory() as check:
        row1 = check.execute(
            text("SELECT label FROM orders WHERE id = 1")
        ).scalar_one()
        row2 = check.execute(
            text("SELECT label FROM orders WHERE id = 2")
        ).scalar_one()
    assert (row1, row2) == ("a", "b"), (
        "expected the outer's own write to have vanished too, silently -- "
        "InnoDB had already rolled back the whole transaction before the "
        "outer's commit() ran, so there was nothing left for it to commit "
        f"-- got row1={row1!r} row2={row2!r}"
    )
