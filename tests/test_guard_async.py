"""The guard, on an AsyncSession.

The logic does not change -- the attach point does. Every ORM event fires on
the plain Session an AsyncSession drives (``.sync_session``), and ``.info`` is
the same dict on both, so the boundary state the events read is already shared.
"""

from __future__ import annotations

import pytest
from sqlalchemy import insert, text

from txbound._guard import (
    DEPTH,
    GUARDED,
    WRITABLE,
    BoundaryError,
    install_boundary_guard,
    is_read_only_entrypoint,
    mark_read_only_entrypoint,
)

from .conftest import Order

pytestmark = pytest.mark.asyncio


@pytest.fixture
def guarded(async_session_factory):
    def _open():
        session = async_session_factory()
        install_boundary_guard(session)
        return session

    return _open


async def test_state_is_shared_with_the_session_the_events_live_on(guarded):
    session = guarded()
    assert session.info is session.sync_session.info
    assert session.sync_session.info[GUARDED] is True


async def test_an_orm_flush_outside_a_boundary_raises(guarded):
    session = guarded()
    session.add(Order(label="x"))
    with pytest.raises(BoundaryError, match="ORM write"):
        await session.flush()


async def test_core_dml_outside_a_boundary_raises(guarded):
    session = guarded()
    with pytest.raises(BoundaryError, match="core DML"):
        await session.execute(insert(Order).values(label="x"))


async def test_text_dml_outside_a_boundary_raises(guarded):
    session = guarded()
    with pytest.raises(BoundaryError, match="text DML"):
        await session.execute(text("UPDATE orders SET label = 'x'"))


async def test_a_bulk_write_reached_through_run_sync_raises(guarded):
    """AsyncSession has no bulk_* methods, but run_sync hands out the very
    Session the connection listener is attached to, so the fourth write shape
    is still reachable -- and still caught."""
    session = guarded()
    with pytest.raises(BoundaryError, match="bulk write"):
        await session.run_sync(
            lambda s: s.bulk_insert_mappings(Order, [{"label": "x"}])
        )


async def test_a_select_needs_no_boundary(guarded):
    session = guarded()
    assert (await session.execute(text("select count(*) from orders"))).scalar() == 0


async def test_a_write_inside_a_boundary_passes(guarded):
    session = guarded()
    session.info[DEPTH] = 1
    session.info[WRITABLE] = True
    session.add(Order(label="x"))
    await session.flush()
    await session.rollback()


async def test_the_message_names_the_function_that_made_the_write(guarded):
    """The blame walk has to cross the greenlet SQLAlchemy spawns to run the
    flush: a greenlet's frame chain ends at its own entry, so the application
    frame lives on the parent greenlet's stack and ``f_back`` never reaches it.
    Without the fallback every async message says "the function at the location
    above" with nothing above it."""
    session = guarded()

    async def place_the_order():
        session.add(Order(label="x"))
        await session.flush()

    with pytest.raises(BoundaryError) as exc:
        await place_the_order()
    assert "place_the_order" in str(exc.value)
    assert "where:" in str(exc.value)


async def test_installing_twice_is_a_no_op(guarded):
    session = guarded()
    install_boundary_guard(session)
    session.add(Order(label="x"))
    with pytest.raises(BoundaryError):
        await session.flush()


async def test_a_read_only_entrypoint_mark_is_visible_on_both_objects(
    async_session_factory,
):
    session = async_session_factory()
    mark_read_only_entrypoint(session)
    assert is_read_only_entrypoint(session) is True
    assert is_read_only_entrypoint(session.sync_session) is True


async def test_add_then_commit_outside_a_boundary_still_raises_boundary_error(guarded):
    """The async half of the same defect — identical, because the flush runs on
    the sync Session underneath either way. See tests/test_guard.py for the
    reasoning."""
    session = guarded()
    session.add(Order(label="commit-leak"))
    with pytest.raises(BoundaryError, match="outside a transaction boundary") as exc:
        await session.commit()
    assert "where: " in str(exc.value)


async def test_the_rejected_async_write_does_not_survive(
    guarded, async_session_factory
):
    session = guarded()
    session.add(Order(label="rejected"))
    with pytest.raises(BoundaryError):
        await session.commit()
    assert list(session.sync_session.new) == []

    probe = async_session_factory()
    assert (await probe.execute(text("select count(*) from orders"))).scalar() == 0
