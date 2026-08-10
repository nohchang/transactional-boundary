"""The async fixtures, tested before anything is built on them.

Two defects found in this project came from a fixture, not from the code under
test: a savepoint assertion that passed with ``begin_nested()`` deleted, and an
advisory-lock test with no contention in it. An async fixture can go wrong in
both of those ways at once -- an in-memory URL silently shares one connection,
and pysqlite does not emit BEGIN before SAVEPOINT -- so the rig asserts its own
properties here rather than trusting them.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from txbound._guard import shared_connection_pool_name

from .conftest import Order

pytestmark = pytest.mark.asyncio


async def test_the_fixture_engine_gives_every_session_its_own_connection(
    async_session_factory,
):
    """A shared-connection pool would make @independent_transaction meaningless
    -- its 'separate' session would sit on the caller's own transaction."""
    session = async_session_factory()
    assert shared_connection_pool_name(session.sync_session) is None


async def test_an_in_memory_async_url_is_the_pool_txbound_rejects():
    """Why the fixture is file-backed. ``sqlite+aiosqlite://`` defaults to
    StaticPool, which hands the same connection to every checkout -- the same
    trap the synchronous fixture documents, reached by a different default."""
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        session = async_sessionmaker(bind=engine)()
        assert shared_connection_pool_name(session.sync_session) == "StaticPool"
        await session.close()
    finally:
        await engine.dispose()


async def test_a_rolled_back_savepoint_actually_disappears(async_session_factory):
    """Proves the BEGIN control in the fixture works.

    Without it pysqlite opens savepoints outside any transaction and RELEASE
    behaves as a commit -- every savepoint-isolation assertion in the async
    suite would then pass for the wrong reason.
    """
    session = async_session_factory()
    async with session.begin_nested():
        session.add(Order(label="inside-savepoint"))
        await session.flush()
    await session.rollback()
    count = (await session.execute(text("select count(*) from orders"))).scalar()
    assert count == 0
