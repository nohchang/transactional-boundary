"""@transactional on an AsyncSession.

Mirrors tests/test_transactional.py's write-boundary and read-only-owning
cases one for one. It also ports three of that file's five read-only-*join*
cases (lines 163-296 there) — the ones that each pin a distinct invariant of
``_joined_boundary``'s ``read_only=True`` arm:

- ``test_read_only_join_savepoint_isolates_only_the_joined_write`` (:188) —
  the savepoint, and the caught rejection inside it.
- ``test_read_only_join_inside_write_boundary_is_rejected_and_not_committed``
  (:163) — the same rejection, left to propagate.
- ``test_read_only_join_does_not_revert_an_autoflush_change_made_inside_it``
  (:273) — ``restore_writable`` versus ``restore``; this is a Task 1 review
  finding's regression test, ported because the async arm shares the exact
  same defect shape.

The other two sync cases — nested two deep, and a write after a well-behaved
read-only join returns — exercise the same restore/commit path the three
above already pin; they add repetition, not a new invariant, so they are not
duplicated here.

``test_a_read_only_join_inside_a_read_only_outer_opens_no_savepoint`` has no
sync counterpart: it covers the branch *before* the ``read_only`` check —
where the outer itself is not writable, so no savepoint is opened at all.

Kept as a separate module rather than parametrised over a sync/async flag:
the shapes differ enough (no bulk_* methods, different rejections) that a
shared file would put a conditional in every test.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from txbound._guard import (
    DEPTH,
    WRITABLE,
    BoundaryError,
    install_boundary_guard,
    mark_read_only_entrypoint,
)
from txbound.asyncio import transactional

from .conftest import Order

# Not a module-wide ``pytestmark``: this file, unlike the other async test
# modules, also has two synchronous tests (the sync-decorator redirect and the
# public-surface check below). A blanket ``pytestmark`` would tag those too,
# and pytest-asyncio warns — promoted to a failure by ``filterwarnings =
# ["error"]`` — on a non-async test carrying the asyncio marker. So the
# marker goes on each async test individually instead.
asyncio_test = pytest.mark.asyncio


class Svc:
    def __init__(self, session):
        self.session = session

    @transactional
    async def place(self, label):
        self.session.add(Order(label=label))
        return label

    @transactional(read_only=True)
    async def count(self):
        return (
            await self.session.execute(text("select count(*) from orders"))
        ).scalar()

    @transactional(read_only=True)
    async def stray_write(self):
        self.session.add(Order(label="stray"))

    @transactional(read_only=True)
    async def readonly_but_writes(self):
        """Same shape as ``stray_write`` — a write with no intervening
        flush — but used from inside an outer boundary, so it joins rather
        than owns. That distinction is the whole point of the tests that use
        this: ``stray_write`` exercises ``_owning_boundary``'s pending-write
        check, this one exercises ``_joined_boundary``'s.
        """
        self.session.add(Order(label="discarded"))

    @transactional
    async def place_then_fail(self, label):
        self.session.add(Order(label=label))
        await self.session.flush()
        raise RuntimeError("boom")

    @transactional(read_only=True)
    async def flip_autoflush_off(self):
        self.session.autoflush = False


@pytest.fixture
def svc(async_session_factory):
    def _open(read_only_entrypoint=False):
        session = async_session_factory()
        install_boundary_guard(session)
        if read_only_entrypoint:
            mark_read_only_entrypoint(session)
        return Svc(session)

    return _open


async def _rows(factory):
    session = factory()
    return (await session.execute(text("select count(*) from orders"))).scalar()


@asyncio_test
async def test_the_owner_commits(svc, async_session_factory):
    assert await svc().place("a") == "a"
    assert await _rows(async_session_factory) == 1


@asyncio_test
async def test_a_failure_rolls_the_whole_boundary_back(svc, async_session_factory):
    with pytest.raises(RuntimeError):
        await svc().place_then_fail("a")
    assert await _rows(async_session_factory) == 0


@asyncio_test
async def test_the_boundary_state_is_gone_afterwards(svc):
    service = svc()
    await service.place("a")
    assert service.session.info[DEPTH] == 0
    assert service.session.info[WRITABLE] is False


@asyncio_test
async def test_an_inner_boundary_joins_and_does_not_commit_on_its_own(
    svc, async_session_factory
):
    service = svc()

    class Outer:
        def __init__(self, session, inner):
            self.session = session
            self.inner = inner

        @transactional
        async def run(self):
            await self.inner.place("inner")
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await Outer(service.session, service).run()
    assert await _rows(async_session_factory) == 0


@asyncio_test
async def test_a_savepoint_isolates_a_swallowed_inner_failure(
    svc, async_session_factory
):
    """The flagship guarantee: the outer swallows the inner's failure, and only
    the inner's write disappears."""
    service = svc()

    class Outer:
        def __init__(self, session, inner):
            self.session = session
            self.inner = inner

        @transactional
        async def run(self):
            self.session.add(Order(label="outer"))
            try:
                await self.inner.place_then_fail("inner")
            except RuntimeError:
                pass

    await Outer(service.session, service).run()
    session = async_session_factory()
    labels = (await session.execute(text("select label from orders"))).scalars().all()
    assert labels == ["outer"]


@asyncio_test
async def test_read_only_commits_nothing(svc, async_session_factory):
    service = svc()
    await service.place("a")
    assert await service.count() == 1


@asyncio_test
async def test_a_write_inside_a_read_only_boundary_raises(svc):
    with pytest.raises(BoundaryError, match="left uncommitted changes"):
        await svc().stray_write()


@asyncio_test
async def test_a_write_boundary_on_a_read_only_entrypoint_raises(svc):
    with pytest.raises(BoundaryError, match="entrypoint declared read-only"):
        await svc(read_only_entrypoint=True).place("a")


@asyncio_test
async def test_state_leaked_in_from_outside_refuses_the_boundary(svc):
    service = svc()
    service.session.add(Order(label="leaked"))
    with pytest.raises(BoundaryError, match="already has uncommitted changes"):
        await service.place("a")


# --------------------------------------------------------------------------- #
# A read-only join — _joined_boundary's read_only=True arm                    #
# --------------------------------------------------------------------------- #
# Mirrors tests/test_transactional.py:163-296. Only the cases that pin a
# distinct invariant are ported — see this module's docstring for which
# ones, and why the other two sync cases (nested two deep, write-after-join-
# returns) are not repeated here.
@asyncio_test
async def test_read_only_join_savepoint_isolates_only_the_joined_write(
    svc, async_session_factory
):
    """A write attempted inside a read-only join must not be able to take
    the outer's own legitimate write down with it. Without a savepoint
    around the read-only stretch, dropping WRITABLE alone would still let
    the guard's rejection (or the BoundaryError it raises) unwind the whole
    transaction, including the outer's write.
    """
    service = svc()

    class Outer:
        def __init__(self, session, inner):
            self.session = session
            self.inner = inner

        @transactional
        async def run(self):
            self.session.add(Order(label="kept"))
            try:
                await self.inner.readonly_but_writes()
            except BoundaryError:
                pass

    await Outer(service.session, service).run()

    session = async_session_factory()
    labels = (await session.execute(text("select label from orders"))).scalars().all()
    assert labels == ["kept"]


@asyncio_test
async def test_read_only_join_inside_write_boundary_is_rejected_and_not_committed(
    svc, async_session_factory
):
    """The joined form of the read-only pending-changes rejection: an inner
    ``@transactional(read_only=True)`` that joins a write boundary and
    leaves a ``session.add()`` unflushed must raise, the same as it would if
    it owned the boundary outright (see ``test_a_write_inside_a_read_only_
    boundary_raises``). Left unchecked, ``session.add()`` alone never
    reaches the guard's ``before_flush`` event, so this would otherwise
    vanish — silently — on the outer's eventual commit.
    """
    service = svc()

    class Outer:
        def __init__(self, session, inner):
            self.session = session
            self.inner = inner

        @transactional
        async def run(self):
            return await self.inner.readonly_but_writes()

    with pytest.raises(BoundaryError, match="left uncommitted changes"):
        await Outer(service.session, service).run()

    assert await _rows(async_session_factory) == 0


@asyncio_test
async def test_read_only_join_does_not_revert_an_autoflush_change_made_inside_it(
    svc,
):
    """A read-only join's restore must put back only WRITABLE, not autoflush.

    autoflush belongs to whoever owns the boundary — the outer set it on
    entry, and only the outer's own exit should ever touch it again. If the
    join's restore also reverted autoflush (``restore`` instead of
    ``restore_writable``), a change made during the joined stretch —
    deliberately, or as a side effect of something it called — would be
    silently undone the instant the join returns, even though the join
    never owned that flag in the first place.
    """
    service = svc()

    class Outer:
        def __init__(self, session, inner):
            self.session = session
            self.inner = inner

        @transactional
        async def run(self):
            await self.inner.flip_autoflush_off()
            return self.session.autoflush

    assert await Outer(service.session, service).run() is False


@asyncio_test
async def test_a_read_only_join_inside_a_read_only_outer_opens_no_savepoint(svc):
    """No sync counterpart: when the outer boundary is itself read-only,
    there is nothing to isolate — ``outer_is_writable`` is False, so the
    join runs as a plain passthrough with no savepoint opened at all (the
    branch at ``_core.py``'s ``_joined_boundary``, before the ``read_only``
    check).
    """
    service = svc()
    await service.place("a")

    class Outer:
        def __init__(self, session, inner):
            self.session = session
            self.inner = inner

        @transactional(read_only=True)
        async def run(self):
            return await self.inner.count()

    assert await Outer(service.session, service).run() == 1


@asyncio_test
async def test_a_plain_session_is_refused_with_a_redirect(session_factory):
    """Without this the failure is an unrelated TypeError about awaiting None,
    from inside the wrapper, naming neither the mistake nor the fix."""

    class SyncSvc:
        def __init__(self, session):
            self.session = session

        @transactional
        async def place(self):
            pass

    with pytest.raises(TypeError, match="synchronous Session"):
        await SyncSvc(session_factory()).place()


@asyncio_test
async def test_a_plain_def_is_refused_at_decoration_time():
    with pytest.raises(TypeError, match="not an async function"):

        @transactional
        def work(session):
            pass


@asyncio_test
async def test_an_async_generator_is_still_refused():
    """The deferred-body defect does not go away in the async world: calling an
    async generator function runs none of its body."""
    with pytest.raises(TypeError, match="async generator function"):

        @transactional
        async def work(session):
            yield 1


def test_the_sync_decorator_now_points_at_this_module():
    """0.1.1 rejected a boundary on an ``async def`` saying async was
    unsupported. It still rejects it — the write really would be lost — but
    the advice is now a redirect, not a dead end."""
    from txbound import transactional as sync_transactional

    with pytest.raises(TypeError, match="txbound.asyncio"):

        @sync_transactional
        async def work(session):
            pass


def test_the_public_surface_is_two_names():
    import txbound.asyncio

    assert sorted(txbound.asyncio.__all__) == [
        "independent_transaction",
        "transactional",
    ]
