"""The decision core, tested directly.

These functions are exercised end to end by every decorator test in the suite.
They are also tested here, on their own, because they are about to acquire a
second caller -- the async decorators -- and a defect in one of them would
otherwise only ever be visible through whichever shell happened to be wrong.
"""

from __future__ import annotations

import pytest

from txbound._boundary import (
    Saved,
    enter_owning,
    enter_read_only_join,
    leave_owning,
    lock_timeout_statement,
    outer_is_writable,
    reject_deferred_body_function,
    reject_leaked_state,
    reject_read_only_pending,
    resolve_ownership,
    restore,
    restore_writable,
    validate_lock_timeout,
)
from txbound._core import transactional
from txbound._guard import (
    DEPTH,
    WRITABLE,
    BoundaryError,
    declaration_site,
    mark_read_only_entrypoint,
)

from .conftest import Order


def target() -> None:  # a stand-in for the decorated function, for ``where:``
    pass


def test_depth_zero_makes_the_caller_the_owner(session_factory):
    session = session_factory()
    assert resolve_ownership(session, target, read_only=False) is True


def test_an_open_boundary_makes_the_caller_a_joiner(session_factory):
    session = session_factory()
    session.info[DEPTH] = 1
    session.info[WRITABLE] = True
    assert resolve_ownership(session, target, read_only=False) is False


def test_a_write_boundary_on_a_read_only_entrypoint_is_refused(session_factory):
    session = session_factory()
    mark_read_only_entrypoint(session)
    with pytest.raises(BoundaryError, match="entrypoint declared read-only"):
        resolve_ownership(session, target, read_only=False)


def test_a_write_boundary_inside_a_read_only_boundary_is_refused(session_factory):
    session = session_factory()
    session.info[DEPTH] = 1
    session.info[WRITABLE] = False
    with pytest.raises(BoundaryError, match="inside a read-only transaction"):
        resolve_ownership(session, target, read_only=False)


def test_entering_and_leaving_restores_every_flag_it_touched(session_factory):
    session = session_factory()
    session.autoflush = False
    saved = enter_owning(session, read_only=False)
    assert session.info[DEPTH] == 1
    assert session.info[WRITABLE] is True
    assert session.autoflush is True
    leave_owning(session, saved)
    assert session.info[DEPTH] == 0
    assert session.info[WRITABLE] is False
    assert session.autoflush is False


def test_a_read_only_join_drops_writable_and_puts_it_back(session_factory):
    session = session_factory()
    session.info[WRITABLE] = True
    saved = enter_read_only_join(session)
    assert session.info[WRITABLE] is False
    restore(session, saved)
    assert session.info[WRITABLE] is True


def test_restore_writable_leaves_autoflush_exactly_as_it_found_it(session_factory):
    # A join never touches autoflush -- the owning boundary further out did --
    # so putting a saved autoflush back here would revert a change that
    # belongs to whatever ran inside the joined stretch, not to this restore.
    session = session_factory()
    session.info[WRITABLE] = True
    session.autoflush = True
    saved = enter_read_only_join(session)
    session.autoflush = False  # something inside the joined stretch changed it
    restore_writable(session, saved)
    assert session.info[WRITABLE] is True
    assert session.autoflush is False


def test_state_leaked_in_from_outside_refuses_the_boundary(session_factory):
    session = session_factory()
    session.add(Order(label="leaked"))
    with pytest.raises(BoundaryError, match="already has uncommitted changes"):
        reject_leaked_state(session, target)


def test_a_clean_session_opens_a_boundary(session_factory):
    assert reject_leaked_state(session_factory(), target) is None


def test_a_read_only_boundary_holding_changes_names_them(session_factory):
    with pytest.raises(BoundaryError, match=r"left uncommitted changes: Order×1"):
        reject_read_only_pending(
            "Order×1", subject="transaction", decorator="@transactional(read_only=True)"
        )


def test_nothing_pending_is_not_a_rejection():
    assert (
        reject_read_only_pending(
            None, subject="transaction", decorator="@transactional(read_only=True)"
        )
        is None
    )


def test_a_generator_function_cannot_carry_a_boundary():
    def gen():
        yield 1

    with pytest.raises(TypeError, match="generator function"):
        reject_deferred_body_function(gen, decorator="@transactional")


def test_a_coroutine_function_is_refused_by_default_and_allowed_on_request():
    async def work():
        pass

    with pytest.raises(TypeError, match="it is an async function"):
        reject_deferred_body_function(work, decorator="@transactional")
    # The async decorators pass allow_coroutine=True: for them a coroutine
    # function is the *only* accepted shape, but a generator still is not.
    assert (
        reject_deferred_body_function(
            work, decorator="@transactional", allow_coroutine=True
        )
        is None
    )


def test_lock_timeout_format_is_checked_only_when_explicit():
    assert validate_lock_timeout("500ms", explicit=True) == "500ms"
    assert validate_lock_timeout(None, explicit=True) is None
    with pytest.raises(ValueError, match="is not a duration"):
        validate_lock_timeout("soon", explicit=True)


def test_a_non_postgres_dialect_yields_no_statement_and_warns_when_explicit(
    session_factory,
):
    session = session_factory()
    with pytest.warns(UserWarning, match="has no effect on the 'sqlite' dialect"):
        assert lock_timeout_statement(session, "3s", explicit=True) is None
    assert lock_timeout_statement(session, "3s", explicit=False) is None


def test_outer_writability_is_read_from_the_session_state(session_factory):
    session = session_factory()
    assert outer_is_writable(session) is False
    session.info[WRITABLE] = True
    assert outer_is_writable(session) is True


def test_saved_carries_both_flags():
    assert Saved(autoflush=True, writable=False).writable is False


# --------------------------------------------------------------------------- #
# Finding 7 — a decorator-time refusal names a location, and says which one   #
# --------------------------------------------------------------------------- #
def test_a_declaration_site_is_a_path_a_line_and_a_name():
    """Every guard-event message carries ``path:line (function)``. These
    refusals used to carry a qualified name alone, so the same package answered
    "where?" in two formats and the shorter one read as degraded."""
    where = declaration_site(target)
    path, _, rest = where.partition(":")
    line, _, tail = rest.partition(" ")
    assert path.endswith("test_boundary.py")
    assert int(line) == target.__code__.co_firstlineno
    assert tail.startswith("(target)")


def test_the_location_says_what_it_is_a_location_of():
    """A decorator cannot know the caller's line. Saying so in the message is
    what stops the reader treating the declaration as the call site."""
    assert "not the call site" in declaration_site(target)


def test_a_callable_without_code_falls_back_to_its_name():
    """A mock, a callable object or a functools.partial has no ``__code__``.
    A refusal must not turn into an AttributeError on one."""
    from functools import partial

    where = declaration_site(partial(target))
    assert "functools.partial" in where or "partial" in where
    assert ":" not in where.split(" — ")[0]


def test_the_read_only_entrypoint_refusal_carries_the_location(session_factory):
    session = session_factory()
    mark_read_only_entrypoint(session)
    with pytest.raises(BoundaryError) as exc:
        resolve_ownership(session, target, read_only=False)
    assert f"test_boundary.py:{target.__code__.co_firstlineno} (target)" in str(
        exc.value
    )


def test_the_leaked_state_refusal_carries_a_location_at_all(session_factory):
    """This one had no ``where:`` line whatsoever."""
    session = session_factory()
    session.add(Order(label="leaked"))
    with pytest.raises(BoundaryError) as exc:
        reject_leaked_state(session, target)
    assert "  where: " in str(exc.value)
    assert "test_boundary.py" in str(exc.value)


def test_a_wrong_world_decorator_refusal_carries_the_location():
    with pytest.raises(TypeError) as exc:

        @transactional
        async def wrong_world(session):
            pass

    assert "test_boundary.py:" in str(exc.value)
    assert "not the call site" in str(exc.value)
