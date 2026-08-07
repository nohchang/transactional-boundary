import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import scoped_session, sessionmaker
from sqlalchemy.pool import StaticPool

from txbound._config import ConfigurationError, configure, reset
from txbound._core import independent_transaction, transactional
from txbound._guard import WRITABLE, BoundaryError, install_boundary_guard

from .conftest import Base, Order


@pytest.fixture(autouse=True)
def _configured(session_factory):
    reset()
    configure(session_factory=session_factory)
    yield
    reset()


def test_signature_must_start_with_session():
    with pytest.raises(TypeError, match="must be 'session'"):

        @independent_transaction
        def bad(label):
            pass


def test_parameters_after_session_must_be_keyword_only():
    with pytest.raises(TypeError, match="keyword-only"):

        @independent_transaction
        def bad(session, label):
            pass


def test_var_keyword_is_allowed():
    @independent_transaction
    def ok(session, **kwargs):
        return kwargs

    assert ok(alpha=1) == {"alpha": 1}


def test_method_signature_is_self_session_then_keyword_only():
    class S:
        @independent_transaction
        def record(self, session, *, label):
            session.add(Order(label=label))

    S().record(label="a")


def test_positional_arguments_are_rejected():
    @independent_transaction
    def fn(session, *, label):
        pass

    with pytest.raises(TypeError, match="cannot take positional arguments"):
        fn("a")


def test_commits_independently_of_outer_rollback(session_factory):
    class S:
        def __init__(self, session):
            self.session = session

        @independent_transaction
        def audit(self, session, *, label):
            session.add(Order(label=label))

        @transactional
        def work(self):
            self.audit(label="kept")
            raise ValueError("outer fails")

    session = session_factory()
    install_boundary_guard(session)
    with pytest.raises(ValueError):
        S(session).work()

    assert session_factory().query(Order).count() == 1


# --------------------------------------------------------------------------- #
# Critical 2 — a scoped_session factory must not defeat REQUIRES_NEW          #
# --------------------------------------------------------------------------- #
def test_scoped_session_factory_is_rejected_before_any_damage(session_factory):
    """A ``scoped_session`` (Flask-SQLAlchemy's ``db.session``, for instance)
    hands back the *same* session on every call. If ``configure()`` is given
    one, ``@independent_transaction`` would receive the caller's own session
    instead of a fresh one — REQUIRES_NEW silently degrading to nothing.

    This must be rejected the moment ``_separate_session_boundary`` sees it, before it
    commits anything, closes anything, or touches ``DEPTH``/``WRITABLE``.
    """
    scoped = scoped_session(session_factory)
    reset()
    configure(session_factory=scoped)

    class S:
        def __init__(self, session):
            self.session = session

        @independent_transaction
        def audit(self, session, *, label):
            session.add(Order(label=label))

        @transactional
        def work(self):
            self.session.add(Order(label="outer-write"))
            self.audit(label="should-never-run")
            raise ValueError("outer fails -> everything should roll back")

    outer_session = scoped()
    install_boundary_guard(outer_session)

    with pytest.raises(ConfigurationError, match="scoped_session"):
        S(outer_session).work()

    # Regardless of the ConfigurationError, @transactional's own rollback
    # must still undo the outer's write -- nothing survives.
    assert session_factory().query(Order).count() == 0
    scoped.remove()


def test_memoized_factory_with_a_live_transaction_is_rejected(session_factory):
    """The mistake is not "must be named scoped_session" — any factory that
    hands back a session already mid-transaction defeats REQUIRES_NEW the
    same way, even with no guard installed and no @transactional involved.
    """
    from sqlalchemy import text

    shared = session_factory()
    shared.execute(text("SELECT 1"))  # session.in_transaction() is now True
    reset()
    configure(session_factory=lambda: shared)

    @independent_transaction
    def fn(session):
        pass

    with pytest.raises(ConfigurationError, match="already in use"):
        fn()


# --------------------------------------------------------------------------- #
# Critical 3 — a pool that shares one connection must not defeat REQUIRES_NEW #
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "engine_kwargs, expected",
    [
        ({}, "SingletonThreadPool"),  # the default for an in-memory URL
        ({"poolclass": StaticPool}, "StaticPool"),
    ],
)
def test_shared_connection_pool_is_rejected(engine_kwargs, expected):
    """A fresh session is not enough — it must also get its own connection.

    ``SingletonThreadPool`` (the default for ``sqlite://``) and ``StaticPool``
    hand the same DBAPI connection to every checkout, so the "separate"
    session lands on the caller's own transaction: its commit commits the
    caller's uncommitted work too, and the caller's later rollback finds
    nothing left to undo. That is silent, so it is rejected outright rather
    than left to produce a wrong answer no error ever points at.
    """
    shared_engine = create_engine("sqlite://", **engine_kwargs)
    try:
        reset()
        configure(session_factory=sessionmaker(bind=shared_engine))

        @independent_transaction
        def fn(session):
            pass

        with pytest.raises(ConfigurationError) as exc:
            fn()
        message = str(exc.value)
        assert expected in message
        # The message has to name a way out, not just the diagnosis.
        assert "file-backed" in message
    finally:
        # Left open, the driver connection is closed by the garbage collector
        # instead, and sqlite3's ResourceWarning then fails an unrelated test
        # under filterwarnings = ["error"].
        shared_engine.dispose()


def test_a_pool_that_gives_its_own_connection_is_accepted(tmp_path):
    """The mirror of the test above: the rejection must be about connection
    sharing specifically, not about SQLite."""
    file_engine = create_engine(f"sqlite:///{tmp_path}/ok.db")
    try:
        Base.metadata.create_all(file_engine)
        reset()
        configure(session_factory=sessionmaker(bind=file_engine))

        @independent_transaction
        def fn(session):
            session.add(Order(label="fine"))

        fn()
        with sessionmaker(bind=file_engine)() as check:
            assert check.query(Order).count() == 1
    finally:
        file_engine.dispose()


def test_configuration_error_names_scoped_session_and_the_fix():
    """The message must point at the likely cause and the concrete fix, not
    just say "something is wrong" — this is meant to be understood at the
    moment it fires, without reading _core.py."""
    from txbound._guard import GUARDED

    class _AlreadyGuarded:
        def __init__(self):
            self.info = {GUARDED: True}

    reset()
    configure(session_factory=_AlreadyGuarded)

    @independent_transaction
    def fn(session):
        pass

    with pytest.raises(ConfigurationError) as exc:
        fn()
    message = str(exc.value)
    assert "scoped_session" in message
    assert "sessionmaker" in message


def test_lock_timeout_that_is_not_a_duration_is_rejected_at_decoration():
    """The value lands inside SET LOCAL by string interpolation (the
    statement takes no bind parameters), so only a plain duration may pass
    -- and a typo should fail at import, not on the first contended lock."""
    with pytest.raises(ValueError, match="not a duration"):

        @independent_transaction(lock_timeout="3s'; DROP TABLE orders; --")
        def fn(session):
            pass

    with pytest.raises(ValueError, match="not a duration"):

        @independent_transaction(lock_timeout="3 seconds")
        def fn2(session):
            pass


def test_read_only_rejects_writes():
    @independent_transaction(read_only=True)
    def fn(session):
        session.add(Order(label="x"))

    with pytest.raises(BoundaryError, match="read-only"):
        fn()


def test_read_only_returns_values(session_factory):
    seed = session_factory()
    install_boundary_guard(seed)
    seed.info[WRITABLE] = True
    seed.add(Order(label="a"))
    seed.commit()

    @independent_transaction(read_only=True)
    def count(session):
        return session.query(Order).count()

    assert count() == 1


def test_unconfigured_factory_raises():
    reset()

    @independent_transaction
    def fn(session):
        pass

    with pytest.raises(ConfigurationError, match="txbound.configure"):
        fn()


def test_lock_timeout_is_ignored_on_non_postgres():
    """sqlite has no lock_timeout; the decorator must not fail — it warns."""

    @independent_transaction(lock_timeout="1s")
    def fn(session):
        session.add(Order(label="a"))

    with pytest.warns(UserWarning, match="has no effect on the 'sqlite' dialect"):
        fn()


def test_explicit_lock_timeout_warns_on_unsupported_dialect():
    """Silently doing nothing is the failure mode this package exists to remove."""

    @independent_transaction(lock_timeout="5s")
    def fn(session):
        session.add(Order(label="a"))

    with pytest.warns(UserWarning, match="has no effect on the 'sqlite' dialect"):
        fn()


def test_default_lock_timeout_does_not_warn(recwarn):
    """The default was never chosen by the user, so it must stay quiet."""

    @independent_transaction
    def fn(session):
        session.add(Order(label="a"))

    fn()
    assert [w for w in recwarn if issubclass(w.category, UserWarning)] == []


def test_explicit_none_does_not_warn(recwarn):
    """None means "no bound", which is honest on every dialect."""

    @independent_transaction(lock_timeout=None)
    def fn(session):
        session.add(Order(label="a"))

    fn()
    assert [w for w in recwarn if issubclass(w.category, UserWarning)] == []


# --------------------------------------------------------------------------- #
# Critical 3 & 4, mirrored for @independent_transaction                      #
# --------------------------------------------------------------------------- #
def test_async_session_factory_is_rejected():
    """A ``session_factory`` that hands back an ``AsyncSession`` must be
    rejected with our own clear message before ``_separate_session_boundary`` stamps any
    boundary state onto it or calls ``commit()`` on it.

    Unlike ``@transactional`` (Critical 3), this path was not silent before
    the fix: ``_separate_session_boundary`` already calls
    ``install_boundary_guard(session)``
    unconditionally, and SQLAlchemy's own event system already raises
    ``NotImplementedError("asynchronous events are not implemented...")``
    for an ``AsyncSession`` -- so this already failed loudly. But that raw
    message never says what txbound supports, that a following release will,
    or what to do now, so the match below pins the *replacement* message,
    not merely "some NotImplementedError happened".
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    reset()
    configure(session_factory=AsyncSession)

    @independent_transaction
    def fn(session):
        session.add(Order(label="a"))

    with pytest.raises(NotImplementedError, match="following release"):
        fn()
    reset()


def test_generator_function_is_rejected_at_decoration_time():
    with pytest.raises(TypeError, match="does not run its body"):

        @independent_transaction
        def gen(session):
            yield session


def test_async_generator_function_is_rejected_at_decoration_time():
    with pytest.raises(TypeError, match="does not run its body"):

        @independent_transaction
        async def agen(session):
            yield session


def test_async_function_is_rejected_at_decoration_time():
    """Same 0.1.0 gap as on @transactional, and worse here: the separate
    session was opened, committed empty and *closed* before the body ran, so
    the awaited body wrote through a closed session and still reported
    success."""
    with pytest.raises(TypeError, match="it is an async function"):

        @independent_transaction
        async def work(session, *, tag):
            session.add(object())
