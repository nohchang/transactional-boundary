import importlib
import sys

import pytest
from sqlalchemy import text

from txbound._core import transactional
from txbound._guard import (
    WRITABLE,
    BoundaryError,
    boundary_depth,
    install_boundary_guard,
    is_read_only_entrypoint,
    mark_read_only_entrypoint,
    pending_write_summary,
)

from .conftest import Order, User


def test_orm_write_outside_boundary_is_rejected(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    session.add(Order(label="x"))
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.flush()


def test_orm_write_inside_boundary_is_allowed(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    session.info[WRITABLE] = True
    session.add(Order(label="x"))
    session.flush()  # must not raise
    assert session.query(Order).count() == 1


def test_text_dml_outside_boundary_is_rejected(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="text DML"):
        session.execute(text("UPDATE orders SET label = 'y'"))


def test_select_passes_without_boundary(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    assert session.execute(text("SELECT 1")).scalar() == 1


def test_set_statement_passes_without_boundary(session_factory):
    """SET must not be treated as a write — lock_timeout depends on it."""
    session = session_factory()
    install_boundary_guard(session)
    session.execute(text("SELECT 1"))  # sqlite has no SET; guard must not fire first
    from txbound._guard import is_text_write

    assert is_text_write(text("SET LOCAL lock_timeout = '3s'")) is False
    assert is_text_write(text("RESET lock_timeout")) is False


def test_unknown_statement_is_treated_as_write():
    """Unknown leading keywords fail toward requiring a boundary."""
    from txbound._guard import is_text_write

    assert is_text_write(text("CALL do_something()")) is True
    assert is_text_write(text("VACUUM")) is True
    assert is_text_write(text("REFRESH MATERIALIZED VIEW mv")) is True


def test_data_modifying_cte_is_a_write():
    from txbound._guard import is_text_write

    assert is_text_write(text("WITH x AS (SELECT 1) SELECT * FROM x")) is False
    assert (
        is_text_write(
            text("WITH d AS (DELETE FROM orders RETURNING id) SELECT * FROM d")
        )
        is True
    )


def test_leading_comments_are_stripped_before_classification():
    from txbound._guard import is_text_write

    assert is_text_write(text("-- note\nSELECT 1")) is False
    assert is_text_write(text("/* note */ UPDATE orders SET label='y'")) is True


def test_guard_installs_only_once(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    install_boundary_guard(session)
    session.add(Order(label="x"))
    with pytest.raises(BoundaryError) as exc:
        session.flush()
    # A doubly-installed guard would still raise, so assert the message appears once.
    assert str(exc.value).count("outside a transaction boundary") == 1


def test_pending_write_summary_counts_by_class(session_factory):
    session = session_factory()
    session.add(Order(label="a"))
    session.add(Order(label="b"))
    assert pending_write_summary(session) == "Order×2"


def test_pending_write_summary_is_none_when_clean(session_factory):
    assert pending_write_summary(session_factory()) is None


def test_boundary_depth_defaults_to_zero(session_factory):
    assert boundary_depth(session_factory()) == 0


def test_read_only_entrypoint_flag(session_factory):
    session = session_factory()
    assert is_read_only_entrypoint(session) is False
    mark_read_only_entrypoint(session)
    assert is_read_only_entrypoint(session) is True


def test_looks_like_session_accepts_a_session(session_factory):
    from txbound._guard import looks_like_session

    assert looks_like_session(session_factory()) is True


def test_looks_like_session_accepts_a_session_shaped_stand_in():
    """Unit tests put a mock in the session slot; it must be accepted."""
    from unittest.mock import Mock

    from txbound._guard import looks_like_session

    assert looks_like_session(Mock(spec=["info", "commit", "rollback"])) is True


def test_looks_like_session_rejects_unrelated_objects():
    from txbound._guard import looks_like_session

    assert looks_like_session(object()) is False
    assert looks_like_session(None) is False


# --------------------------------------------------------------------------- #
# Critical 1 — a rejected write must not survive a later, legitimate boundary #
# --------------------------------------------------------------------------- #
class _Service:
    """Minimal service shape shared by both reproductions below."""

    def __init__(self, session):
        self.session = session

    @transactional
    def real_work(self):
        self.session.add(User(name="real"))


def test_rejected_write_does_not_survive_a_caught_boundary_error(
    session_factory,
):
    """(a) The guard fires on an ORM write outside any boundary. The
    entrypoint catches BoundaryError and carries on (a worker loop, a
    per-item retry, a request-scoped session that gets reused) — the next
    @transactional on that *same* session must not resurrect and commit the
    row the guard just refused.
    """
    session = session_factory()
    install_boundary_guard(session)

    session.add(User(name="ghost"))
    with pytest.raises(BoundaryError, match="Nothing will be saved"):
        session.flush()  # the guard rejects this — no boundary is open

    # entrypoint logged the BoundaryError and carried on
    _Service(session).real_work()

    names = sorted(u.name for u in session_factory().query(User).all())
    assert names == ["real"], (
        "the row the guard refused must not be committed by a later "
        f"boundary, got {names}"
    )


# --------------------------------------------------------------------------- #
# Important 6 — the bulk_* family walks straight through the guard          #
# --------------------------------------------------------------------------- #
def test_bulk_insert_mappings_outside_boundary_is_rejected(session_factory):
    """Reproduction: with no boundary open at all, bulk_insert_mappings must
    not be able to write. Today it escapes the guard entirely."""
    session = session_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.bulk_insert_mappings(Order, [{"id": 1, "label": "x"}])
    assert session_factory().query(Order).count() == 0


def test_bulk_insert_mappings_inside_boundary_is_allowed(session_factory):
    """The new connection-level check must not overreach: a legitimate
    bulk_insert_mappings inside an open write boundary must still work."""
    session = session_factory()
    install_boundary_guard(session)
    session.info[WRITABLE] = True
    session.bulk_insert_mappings(Order, [{"id": 1, "label": "x"}])
    assert session.query(Order).count() == 1


def test_bulk_save_objects_outside_boundary_is_rejected(session_factory):
    session = session_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.bulk_save_objects([Order(id=1, label="y")])
    assert session_factory().query(Order).count() == 0


def test_bulk_write_still_rejected_after_a_committed_boundary(session_factory):
    """The bulk guard must not disarm itself after the first transaction.

    ``connection.info`` lives on the *pooled connection record* and survives
    checkin; the ``before_execute`` listener lives on the per-checkout
    ``Connection`` wrapper and does not. Deduping on ``connection.info``
    alone meant that once any boundary committed (returning the connection
    to the pool), the flag stayed set forever while the listener was gone —
    every later ``bulk_*`` call on that pooled connection escaped the guard
    entirely, on the very session that was correctly guarded a moment
    before.
    """
    session = session_factory()
    install_boundary_guard(session)

    @transactional
    def legit(session):
        session.add(Order(id=1, label="legit"))

    legit(session)  # commits; the connection goes back to the pool

    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.bulk_insert_mappings(Order, [{"id": 99, "label": "ghost"}])
    session.rollback()

    labels = sorted(o.label for o in session_factory().query(Order).all())
    assert labels == ["legit"], f"the ghost bulk row must not exist, got {labels}"


def test_bulk_write_rejected_on_a_second_session_sharing_the_pool(session_factory):
    """Same disarm bug, cross-session shape: session 1 trips the guard and
    closes; session 2 checks the same pooled connection out again. The stale
    ``connection.info`` flag must not leave session 2 unguarded."""
    first = session_factory()
    install_boundary_guard(first)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        first.bulk_insert_mappings(Order, [{"id": 1, "label": "x"}])
    first.rollback()
    first.close()

    second = session_factory()
    install_boundary_guard(second)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        second.bulk_insert_mappings(Order, [{"id": 2, "label": "y"}])
    second.rollback()

    assert session_factory().query(Order).count() == 0


def test_bulk_update_mappings_outside_boundary_is_rejected(session_factory, engine):
    # Seed a row directly on the engine, bypassing the guarded session
    # entirely, so bulk_update_mappings has a matching row to update.
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("INSERT INTO orders (id, label) VALUES (1, 'seed')"))

    session = session_factory()
    install_boundary_guard(session)
    with pytest.raises(BoundaryError, match="outside a transaction boundary"):
        session.bulk_update_mappings(Order, [{"id": 1, "label": "z"}])
    session.rollback()
    with engine.connect() as conn:
        label = conn.execute(text("SELECT label FROM orders WHERE id = 1")).scalar()
    assert label == "seed", "the bulk update must not have gone through"


# --------------------------------------------------------------------------- #
# Important 8 — the blame location must name the deployed app, not its      #
# caller                                                                     #
# --------------------------------------------------------------------------- #
def test_blame_location_names_the_deployed_function_not_its_caller(
    session_factory, tmp_path
):
    """A normal ``pip install .`` deployment puts the *application* under
    ``site-packages`` too, right next to txbound and SQLAlchemy. The old
    filter ("the first frame that is not in site-packages") skipped straight
    past the deployed app's own frame and blamed whatever called it instead —
    the one function that actually needs ``@transactional`` was never named.

    This reproduces that layout for real: a module living under a directory
    literally named ``site-packages`` on ``sys.path``, so the walk has to
    cross a genuine site-packages frame (the app's) to find the right one.
    """
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    (site_packages / "deployed_app.py").write_text(
        "class Deployed:\n"
        "    def __init__(self, session):\n"
        "        self.session = session\n"
        "\n"
        "    def write_without_boundary(self, obj):\n"
        "        self.session.add(obj)\n"
        "        self.session.flush()\n"
    )
    sys.path.insert(0, str(site_packages))
    importlib.invalidate_caches()
    try:
        deployed_app = importlib.import_module("deployed_app")
        session = session_factory()
        install_boundary_guard(session)
        with pytest.raises(BoundaryError) as exc:
            deployed_app.Deployed(session).write_without_boundary(Order(label="x"))
    finally:
        sys.path.remove(str(site_packages))
        sys.modules.pop("deployed_app", None)

    message = str(exc.value)
    assert "write_without_boundary" in message, (
        "the deployed app's own function must be named in the error, got: "
        f"{message}"
    )
    assert "deployed_app.py" in message, (
        f"the deployed app's own file must be named in the error, got: {message}"
    )


def test_boundary_refuses_to_open_over_pending_state_from_outside(
    session_factory,
):
    """(b) An unguarded session.add() that is never flushed never reaches
    the guard's before_flush event, so the guard cannot see it. A later,
    unrelated @transactional boundary on the same session must not silently
    commit that orphaned state along with its own legitimate write.
    """
    session = session_factory()
    install_boundary_guard(session)

    session.add(User(name="orphan"))  # no flush — the guard never fires

    with pytest.raises(BoundaryError):
        _Service(session).real_work()

    names = sorted(u.name for u in session_factory().query(User).all())
    assert names == [], (
        f"neither the orphan nor the legitimate write should be committed, got {names}"
    )


# --------------------------------------------------------------------------- #
# add() then commit() — the guard's own disposal must not raise first          #
# --------------------------------------------------------------------------- #
def test_add_then_commit_outside_a_boundary_still_reaches_boundary_error(
    session_factory,
):
    """``session.add(...)`` followed by ``session.commit()`` is the first thing
    anyone tries after installing this package.

    That flush happens inside ``SessionTransaction._prepare_impl()``, where
    ``session.rollback()`` is illegal. The rollback used to raise
    ``IllegalStateChangeError`` before the ``BoundaryError`` was constructed,
    so the caller got a SQLAlchemy state-machine error with ``txbound`` in the
    traceback instead of the message on the front page of the README.
    """
    session = session_factory()
    install_boundary_guard(session)
    session.add(Order(label="commit-leak"))
    with pytest.raises(BoundaryError, match="outside a transaction boundary") as exc:
        session.commit()
    assert "where: " in str(exc.value)
    assert "Add @transactional" in str(exc.value)


def test_the_rejected_write_does_not_survive_the_commit_that_triggered_it(
    session_factory,
):
    """The disposal is the other half of the fix, and the half that was also
    lost: a failed ``_prepare_impl`` leaves ``session.new`` exactly as it was,
    so before this the rejected row sat on the session and rode out on whatever
    committed next — the caught-and-continued worker loop the disposal comment
    describes.
    """
    session = session_factory()
    install_boundary_guard(session)
    session.add(Order(label="rejected"))
    with pytest.raises(BoundaryError):
        session.commit()

    assert list(session.new) == []
    assert pending_write_summary(session) is None

    @transactional
    def legitimate(session):
        session.add(Order(label="kept"))

    legitimate(session)
    session.close()
    assert [o.label for o in session_factory().query(Order).all()] == ["kept"]


def test_a_flush_rejection_still_rolls_back_rather_than_expunging(session_factory):
    """The fallback must stay a fallback. Where ``rollback()`` is legal it is
    still what disposes, so a rejection outside any commit leaves no
    transaction hanging open on the connection."""
    session = session_factory()
    install_boundary_guard(session)
    session.add(Order(label="x"))
    with pytest.raises(BoundaryError):
        session.flush()
    assert list(session.new) == []
    assert session.in_transaction() is False
