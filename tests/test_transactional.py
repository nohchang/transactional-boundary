import pytest

from txbound._core import transactional
from txbound._guard import (
    BoundaryError,
    install_boundary_guard,
    mark_read_only_entrypoint,
)

from .conftest import Order, User


class OrderService:
    def __init__(self, session):
        self.session = session

    @transactional
    def create(self, label):
        self.session.add(Order(label=label))
        return label

    @transactional
    def create_then_fail(self, label):
        self.session.add(Order(label=label))
        raise ValueError("boom")

    @transactional(read_only=True)
    def count(self):
        return self.session.query(Order).count()

    @transactional(read_only=True)
    def sneaky_write(self):
        self.session.add(Order(label="sneaky"))

    @transactional
    def create_user_then_order(self, name, label):
        self.session.add(User(name=name))
        return self.create(label)

    @transactional
    def create_user_swallowing_inner(self, name, label):
        self.session.add(User(name=name))
        try:
            self.fail_inner(label)
        except ValueError:
            pass

    @transactional
    def fail_inner(self, label):
        self.session.add(Order(label=label))
        raise ValueError("inner")


@pytest.fixture
def service(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    return OrderService(session)


def test_commits_on_success(service, session_factory):
    service.create("a")
    assert session_factory().query(Order).count() == 1


def test_rolls_back_on_exception(service, session_factory):
    with pytest.raises(ValueError):
        service.create_then_fail("a")
    assert session_factory().query(Order).count() == 0


def test_read_only_does_not_commit(service, session_factory):
    service.create("a")
    assert service.count() == 1


def test_read_only_rejects_writes(service):
    with pytest.raises(BoundaryError, match="read-only transaction"):
        service.sneaky_write()


def test_inner_boundary_joins_outer(service, session_factory):
    """Inner @transactional must not commit on its own."""
    service.create_user_then_order("u", "a")
    other = session_factory()
    assert other.query(User).count() == 1
    assert other.query(Order).count() == 1


def test_joined_failure_rolls_back_whole_unit(service, session_factory):
    class Boom(OrderService):
        @transactional
        def outer(self):
            self.session.add(User(name="u"))
            self.create_then_fail("a")

    with pytest.raises(ValueError):
        Boom(service.session).outer()
    assert session_factory().query(User).count() == 0


def test_outer_swallowing_inner_keeps_only_the_outer_write(service, session_factory):
    """The core claim: swallowing the inner failure must not commit its partial write.

    Without the savepoint in _joined_boundary(), the inner's Order rides out
    on the outer's commit. PostgreSQL carries the authoritative version of
    this check.
    """
    service.create_user_swallowing_inner("kept", "discarded")

    other = session_factory()
    assert other.query(User).count() == 1, "the outer write must survive"
    assert other.query(Order).count() == 0, "the inner partial write must be gone"


def test_write_boundary_forbidden_on_read_only_entrypoint(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    mark_read_only_entrypoint(session)
    with pytest.raises(BoundaryError, match="declared read-only"):
        OrderService(session).create("a")


# --------------------------------------------------------------------------- #
# Minor 16 — the read-only-entrypoint message must not assume HTTP          #
# --------------------------------------------------------------------------- #
def test_read_only_entrypoint_message_does_not_assume_http(session_factory):
    """``mark_read_only_entrypoint`` is documented for HTTP, workers, and
    schedulers alike. A worker or scheduler that calls it must not be told to
    change its HTTP verb — HTTP is one example, not the premise.
    """
    session = session_factory()
    install_boundary_guard(session)
    mark_read_only_entrypoint(session)

    with pytest.raises(BoundaryError) as exc:
        OrderService(session).create("a")

    message = str(exc.value)
    assert "GET/HEAD/OPTIONS" in message, "HTTP may still appear as an example"
    assert "move the endpoint to POST/PATCH/DELETE" not in message, (
        "must not tell a non-HTTP caller (a worker, a scheduler) to change "
        f"its HTTP verb, got: {message}"
    )


def test_write_boundary_forbidden_inside_read_only_boundary(session_factory):
    session = session_factory()
    install_boundary_guard(session)

    class Nested(OrderService):
        @transactional(read_only=True)
        def outer(self):
            return self.create("a")

    with pytest.raises(BoundaryError, match="read-only transaction"):
        Nested(session).outer()


# --------------------------------------------------------------------------- #
# Important 7 — read_only=True is silently ignored when joined              #
# --------------------------------------------------------------------------- #
def test_read_only_join_inside_write_boundary_is_rejected_and_not_committed(
    service, session_factory
):
    """Reproduction: @transactional(read_only=True) called from inside an
    already-open write boundary joins it (is_owner=False). Today ``_joined_boundary``
    only inspects the outer's WRITABLE flag (True, since the outer is a write
    boundary), so the inner's own read_only=True is not enforced at all —
    the write goes through and the outer commits it.
    """

    class Nested(OrderService):
        @transactional
        def outer(self):
            return self.readonly_but_writes()

        @transactional(read_only=True)
        def readonly_but_writes(self):
            self.session.add(Order(label="should-not-persist"))

    with pytest.raises(BoundaryError, match="read-only transaction"):
        Nested(service.session).outer()

    assert session_factory().query(Order).count() == 0


def test_read_only_join_savepoint_isolates_only_the_joined_write(
    service, session_factory
):
    """A write attempted inside a read-only join must not be able to take
    the outer's own legitimate write down with it. Without a savepoint
    around the read-only stretch, dropping WRITABLE alone would still let
    _reject_if_outside_boundary's rollback (or the propagating BoundaryError)
    unwind the whole transaction, including the outer's write."""

    class Nested(OrderService):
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

    Nested(service.session).outer()

    other = session_factory()
    assert other.query(User).count() == 1, "the outer write must survive"
    assert other.query(Order).count() == 0, "the read-only join's write must be gone"


def test_read_only_join_nested_two_deep(service, session_factory):
    """A read-only join inside a read-only join, both inside a write outer.
    The innermost write must still be rejected, and the outer's own write
    must still survive once it swallows the error."""

    class Nested(OrderService):
        @transactional
        def outer(self):
            self.session.add(User(name="kept"))
            try:
                self.middle()
            except BoundaryError:
                pass

        @transactional(read_only=True)
        def middle(self):
            return self.inner()

        @transactional(read_only=True)
        def inner(self):
            self.session.add(Order(label="discarded"))

    Nested(service.session).outer()

    other = session_factory()
    assert other.query(User).count() == 1
    assert other.query(Order).count() == 0


def test_write_after_read_only_join_returns_still_commits(service, session_factory):
    """The outer's WRITABLE must be restored once a *well-behaved* read-only
    join returns, so the outer can keep writing and its commit still saves
    everything — the joined stretch and its bookkeeping must not leak into
    the outer's own state."""

    class Nested(OrderService):
        @transactional
        def outer(self):
            self.session.add(User(name="before"))
            count = self.read_count()
            self.session.add(User(name=f"after-{count}"))

        @transactional(read_only=True)
        def read_count(self):
            return self.session.query(User).count()

    Nested(service.session).outer()

    other = session_factory()
    names = sorted(u.name for u in other.query(User).all())
    assert names == ["after-1", "before"], (
        "both the read-only join's read and the outer's writes before and "
        f"after it must all have gone through, got {names}"
    )


def test_read_only_join_does_not_revert_an_autoflush_change_made_inside_it(
    service, session_factory
):
    """A read-only join's restore must put back only WRITABLE, not autoflush.

    autoflush belongs to whoever owns the boundary -- the outer set it on
    entry, and only the outer's own exit should ever touch it again. If the
    join's restore also reverted autoflush, a change made during the joined
    stretch (deliberately, or as a side effect of something it called) would
    be silently undone the instant the join returns, even though the join
    never owned that flag in the first place.
    """

    class Nested(OrderService):
        @transactional
        def outer(self):
            self.flip_autoflush_off()
            return self.session.autoflush

        @transactional(read_only=True)
        def flip_autoflush_off(self):
            self.session.autoflush = False

    assert Nested(service.session).outer() is False


def test_read_only_leaving_pending_changes_fails_loudly(session_factory):
    session = session_factory()
    install_boundary_guard(session)

    class Pending(OrderService):
        @transactional(read_only=True)
        def outer(self):
            self.session.add(Order(label="x"))  # no flush — guard cannot see it

    with pytest.raises(BoundaryError, match="uncommitted changes"):
        Pending(session).outer()


def test_missing_session_raises_typeerror():
    @transactional
    def orphan(x):
        return x

    with pytest.raises(TypeError, match="Cannot find a session"):
        orphan(42)


# --------------------------------------------------------------------------- #
# Minor 15 — the "cannot find a session" fix must say the session has to be #
# positional                                                                 #
# --------------------------------------------------------------------------- #
def test_keyword_session_fails_with_a_fix_that_says_it_must_come_first():
    """f(session=s, name="kw") dies with "Cannot find a session" today, and
    the fix text never explains why: args only holds positional arguments, so
    a keyword-passed session is invisible to resolve_session. The fix must
    say the session has to be positional.

    The word "positional" must not appear in this test's own name — the
    error message embeds the function's __qualname__, which embeds the
    enclosing test's name, so the assertion below would pass vacuously.
    """

    @transactional
    def f(session, *, name):
        return name

    with pytest.raises(TypeError) as exc:
        f(session=object(), name="kw")

    message = str(exc.value)
    assert "Cannot find a session" in message
    assert "positional" in message, (
        f"the fix must explain the session has to be positional, got: {message}"
    )


def test_repo_session_fails_with_a_fix_that_names_self_session():
    """A service that holds ``self.repo.session`` instead of ``self.session``
    hits the same "Cannot find a session" error, for the same reason
    (resolve_session only looks at ``self.session``). The fix must name
    ``self.session`` so the mismatch is obvious.
    """

    class Repo:
        def __init__(self, session):
            self.session = session

    class Service:
        def __init__(self, session):
            self.repo = Repo(session)

        @transactional
        def create(self):
            return "created"

    with pytest.raises(TypeError) as exc:
        Service(object()).create()

    message = str(exc.value)
    assert "self.session" in message, (
        f"the fix must name self.session as the expected attribute, got: {message}"
    )


def test_decorator_works_on_plain_function(session_factory):
    session = session_factory()
    install_boundary_guard(session)

    @transactional
    def create(session, *, label):
        session.add(Order(label=label))

    create(session, label="a")
    assert session_factory().query(Order).count() == 1


# --------------------------------------------------------------------------- #
# Critical 3 — AsyncSession passes the duck-type check and commits nothing    #
# --------------------------------------------------------------------------- #
def test_async_session_is_rejected():
    """``_owning_boundary``'s commit() calls ``session.commit()`` synchronously. On
    an ``AsyncSession`` that is a coroutine method — calling it without
    ``await`` returns an unawaited coroutine and commits nothing, with no
    error anywhere except a ``RuntimeWarning`` most applications never
    surface. Async is not supported this release, so this must be rejected
    explicitly, before any commit is attempted.
    """
    from sqlalchemy.ext.asyncio import AsyncSession

    service = OrderService(AsyncSession())
    with pytest.raises(NotImplementedError, match="AsyncSession"):
        service.create("a")


def test_async_session_is_rejected_as_the_first_positional_argument():
    from sqlalchemy.ext.asyncio import AsyncSession

    @transactional
    def create(session, *, label):
        session.add(Order(label=label))

    with pytest.raises(NotImplementedError, match="AsyncSession"):
        create(AsyncSession(), label="a")


# --------------------------------------------------------------------------- #
# Critical 4 — a generator function is a complete no-op                      #
# --------------------------------------------------------------------------- #
def test_generator_function_is_rejected_at_decoration_time():
    """Calling a generator function does not run its body -- it only
    returns a generator object. A boundary wrapped around that call commits
    an empty session and returns; the body then runs entirely outside the
    boundary, with no error anywhere. This must fail at decoration time, so
    the author learns when they write the decorator, not on first call.
    """
    with pytest.raises(TypeError, match="does not run its body"):

        @transactional
        def gen(session):
            yield session


def test_async_generator_function_is_rejected_at_decoration_time():
    with pytest.raises(TypeError, match="does not run its body"):

        @transactional
        async def agen(session):
            yield session


def test_async_function_is_rejected_at_decoration_time():
    """A plain ``async def`` fails the same way a generator does, and shipped
    unguarded in 0.1.0.

    ``isgeneratorfunction`` and ``isasyncgenfunction`` both report False for a
    coroutine function, so it fell through the check. Calling it returned a
    coroutine, the boundary committed an empty session and closed, and the
    body -- with its writes -- ran later, outside any boundary. The caller got
    a normal-looking return value and the write was gone, with nothing raised
    anywhere.
    """
    with pytest.raises(TypeError, match="it is an async function"):

        @transactional
        async def work(session):
            session.add(object())


def test_the_async_rejection_says_what_to_do_instead(session_factory):
    """The message has to name the action, not just the diagnosis -- that is
    the whole point of rejecting at decoration time."""
    with pytest.raises(TypeError) as exc:

        @transactional
        async def work(session):
            pass

    message = str(exc.value)
    assert "asyncio.to_thread" in message, message
    assert "txbound.asyncio" in message, message
