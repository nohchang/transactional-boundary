"""Exhaustive combination matrices, generated rather than hand-listed.

Hand-picked cases cover the combinations someone thought of. Every defect
found in the run-up to first publication lived in a combination nobody had
thought of -- ``@independent_transaction(read_only=True)`` on a method, and
``@transactional`` on a ``classmethod``, both of which are ordinary usage. So
these three matrices enumerate their axes with ``itertools.product`` and let
pytest report one cell at a time:

A  every way to *apply* the decorators (decorator x call form x target shape)
B  every outer/inner *nesting*, judged by invariants
C  every *write shape* x every session state

A and C are judged against the documented answer for the cell. B is judged
against invariants instead -- properties that must hold whatever the right
answer for that cell is -- because encoding a per-cell expectation there would
only restate the implementation.
"""

from __future__ import annotations

import itertools

import pytest
from sqlalchemy import delete, insert, text, update

from txbound._config import configure, reset
from txbound._core import independent_transaction, transactional
from txbound._guard import (
    DEPTH,
    WRITABLE,
    BoundaryError,
    install_boundary_guard,
    mark_read_only_entrypoint,
)

from .conftest import Order


@pytest.fixture(autouse=True)
def _configured(session_factory):
    reset()
    configure(session_factory=session_factory)
    yield
    reset()


@pytest.fixture
def guarded(session_factory):
    """A session with the guard installed, closed for us afterwards."""
    opened = []

    def _open(read_only_entrypoint=False):
        session = session_factory()
        install_boundary_guard(session)
        if read_only_entrypoint:
            mark_read_only_entrypoint(session)
        opened.append(session)
        return session

    yield _open
    for session in opened:
        try:
            session.rollback()
        finally:
            session.close()


# --------------------------------------------------------------------------- #
# Matrix A -- every way to apply the decorators                               #
# --------------------------------------------------------------------------- #
# Built as source and exec'd, because the combination being tested is partly
# *syntactic*: whether @staticmethod/@classmethod sits above or below the
# boundary decorator cannot be expressed by calling the decorator as a
# function, and that stacking order is exactly where a decorator breaks.
FORMS_T = [
    "@transactional",
    "@transactional()",
    "@transactional(read_only=False)",
    "@transactional(read_only=True)",
]
FORMS_I = [
    "@independent_transaction",
    "@independent_transaction()",
    "@independent_transaction(read_only=False)",
    "@independent_transaction(read_only=True)",
    "@independent_transaction(lock_timeout=None)",
    "@independent_transaction(read_only=True, lock_timeout=None)",
]
SHAPES = ["module_function", "instance_method", "staticmethod", "classmethod"]

_BODY_T = {
    "module_function": (
        "{d}\ndef target(session, tag):\n    session.add(Order(label=tag))\n"
    ),
    "instance_method": (
        "class C:\n"
        "    def __init__(self, session):\n"
        "        self.session = session\n"
        "    {d}\n"
        "    def run(self, tag):\n"
        "        self.session.add(Order(label=tag))\n"
    ),
    "staticmethod": (
        "class C:\n"
        "    @staticmethod\n"
        "    {d}\n"
        "    def run(session, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
    "classmethod": (
        "class C:\n"
        "    @classmethod\n"
        "    {d}\n"
        "    def run(cls, session, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
}
_BODY_I = {
    "module_function": (
        "{d}\ndef target(session, *, tag):\n    session.add(Order(label=tag))\n"
    ),
    "instance_method": (
        "class C:\n"
        "    {d}\n"
        "    def run(self, session, *, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
    "staticmethod": (
        "class C:\n"
        "    @staticmethod\n"
        "    {d}\n"
        "    def run(session, *, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
    "classmethod": (
        "class C:\n"
        "    @classmethod\n"
        "    {d}\n"
        "    def run(cls, session, *, tag):\n"
        "        session.add(Order(label=tag))\n"
    ),
}


def test_the_matrices_did_not_shrink():
    """A parametrize over an empty list generates zero tests and still reports
    green. These matrices are the safety net, so their size is asserted rather
    than assumed -- an axis emptied by accident has to fail loudly, not
    quietly stop covering anything.
    """
    assert len(FORMS_T) * len(SHAPES) == 16
    assert len(FORMS_I) * len(SHAPES) == 24
    assert len(OUTER) * len(INNER) * 2 == 24
    assert len(WRITE_SHAPES) * len(STATES) == 64
    assert sum(1 for s in WRITE_SHAPES if s[2]) == 12, "write shapes"
    assert sum(1 for s in WRITE_SHAPES if not s[2]) == 4, "read shapes"
    # One body kind runs when called; the other three defer and must be
    # rejected. Asserted so a kind cannot quietly go missing again.
    assert len(BODY_KINDS) == 4
    assert sum(1 for b in BODY_KINDS if b[2]) == 3, "deferred body kinds"


def _build(template: str, decorator: str) -> dict:
    namespace = {
        "transactional": transactional,
        "independent_transaction": independent_transaction,
        "Order": Order,
    }
    exec(compile(template.format(d=decorator), "<matrix>", "exec"), namespace)
    return namespace


@pytest.mark.parametrize(
    "decorator, shape", list(itertools.product(FORMS_T, SHAPES))
)
def test_every_transactional_application(
    decorator, shape, guarded, session_factory
):
    """Applying @transactional any documented way must work, and the write
    must land unless the boundary is read-only."""
    namespace = _build(_BODY_T[shape], decorator)
    tag = f"T|{decorator}|{shape}"
    session = guarded()
    read_only = "read_only=True" in decorator

    def call():
        if shape == "module_function":
            namespace["target"](session, tag)
        elif shape == "instance_method":
            namespace["C"](session).run(tag)
        else:
            namespace["C"].run(session, tag)

    if read_only:
        # An unflushed add inside a read-only boundary is caught at the end of
        # the boundary rather than vanishing on the rollback.
        with pytest.raises(BoundaryError):
            call()
        return

    call()
    assert session_factory().query(Order).filter_by(label=tag).count() == 1


@pytest.mark.parametrize(
    "decorator, shape", list(itertools.product(FORMS_I, SHAPES))
)
def test_every_independent_application(decorator, shape, session_factory):
    """Same for @independent_transaction, including on a classmethod -- the
    decorator has to see past a leading ``cls`` to find the session slot."""
    namespace = _build(_BODY_I[shape], decorator)
    tag = f"I|{decorator}|{shape}"
    read_only = "read_only=True" in decorator

    def call():
        if shape == "module_function":
            namespace["target"](tag=tag)
        elif shape == "instance_method":
            namespace["C"]().run(tag=tag)
        else:
            namespace["C"].run(tag=tag)

    if read_only:
        with pytest.raises(BoundaryError):
            call()
        return

    call()
    assert session_factory().query(Order).filter_by(label=tag).count() == 1


def test_transactional_finds_the_session_past_a_leading_cls(guarded):
    """The classmethod case called out explicitly, because it is the one that
    shipped broken: ``resolve_session`` stopped at ``args[0]``, which for a
    classmethod is ``cls``, so the session at ``args[1]`` was never found."""

    class Service:
        @classmethod
        @transactional
        def run(cls, session, label):
            session.add(Order(label=label))

    session = guarded()
    Service.run(session, "via-classmethod")  # must not raise


# --------------------------------------------------------------------------- #
# Matrix A2 -- every kind of function body, on every decorator and form       #
# --------------------------------------------------------------------------- #
# The axis Matrix A did not have. A boundary is only meaningful if the body
# actually runs while it is open, and three kinds of function break that: a
# generator, an async generator, and a plain ``async def`` all return an object
# instead of executing. 0.1.0 rejected the first two and let the third through,
# which is the shape of defect an axis-per-property matrix exists to prevent --
# nobody had written the one combination that mattered.
BODY_KINDS = [
    ("plain", "def {name}({params}):\n    pass\n", False),
    ("generator", "def {name}({params}):\n    yield 1\n", True),
    ("async", "async def {name}({params}):\n    pass\n", True),
    ("async_generator", "async def {name}({params}):\n    yield 1\n", True),
]


@pytest.mark.parametrize(
    "decorator, body",
    [
        pytest.param(d, b, id=f"{d.split('(')[0].lstrip('@')}-{b[0]}")
        for d, b in itertools.product(
            ["@transactional", "@transactional(read_only=True)"], BODY_KINDS
        )
    ],
)
def test_transactional_rejects_every_deferred_body(decorator, body):
    """Only a body that runs when called may carry a boundary."""
    _, template, must_reject = body
    source = decorator + "\n" + template.format(name="target", params="session")
    if must_reject:
        with pytest.raises(TypeError):
            _build(source, decorator="")
    else:
        _build(source, decorator="")


@pytest.mark.parametrize(
    "decorator, body",
    [
        pytest.param(d, b, id=f"indep-{b[0]}")
        for d, b in itertools.product(
            ["@independent_transaction", "@independent_transaction(read_only=True)"],
            BODY_KINDS,
        )
    ],
)
def test_independent_rejects_every_deferred_body(decorator, body):
    """Same axis on the separate-session decorator, where a deferred body is
    worse still: the session is opened, committed empty and closed before the
    body ever touches it."""
    _, template, must_reject = body
    source = decorator + "\n" + template.format(name="target", params="session, *, tag")
    if must_reject:
        with pytest.raises(TypeError):
            _build(source, decorator="")
    else:
        _build(source, decorator="")


# --------------------------------------------------------------------------- #
# Matrix B -- every nesting, judged by invariants                             #
# --------------------------------------------------------------------------- #
OUTER = ["none", "tx", "tx_ro"]
INNER = ["tx", "tx_ro", "indep", "indep_ro"]


def _inner_callable(kind: str, tag: str, writes: bool):
    def work(session):
        if writes:
            session.add(Order(label=tag))
            session.flush()

    if kind == "tx":
        return transactional(work)
    if kind == "tx_ro":
        return transactional(read_only=True)(work)
    if kind == "indep":
        wrapped = independent_transaction(work)
        return lambda _session: wrapped()
    wrapped = independent_transaction(read_only=True)(work)
    return lambda _session: wrapped()


@pytest.mark.parametrize(
    "outer, inner, writes",
    list(itertools.product(OUTER, INNER, [False, True])),
)
def test_nesting_holds_its_invariants(outer, inner, writes, guarded):
    """Whatever the right answer is for a given nesting, these must hold:

    * nothing but ``BoundaryError`` escapes,
    * the session's boundary state is exactly what it was before the call --
      a boundary that leaks depth/writable/autoflush corrupts every later
      boundary on that session,
    * the session is still usable afterwards.
    """
    tag = f"{outer}|{inner}|{writes}"
    call_inner = _inner_callable(inner, tag, writes)
    session = guarded()

    def body(s):
        call_inner(s)

    outer_call = {
        "none": body,
        "tx": transactional(body),
        "tx_ro": transactional(read_only=True)(body),
    }[outer]

    before = (
        session.info.get(DEPTH, 0),
        session.info.get(WRITABLE, False),
        session.autoflush,
    )
    try:
        outer_call(session)
    except BoundaryError:
        pass  # a rejection is a legitimate outcome for many cells

    after = (
        session.info.get(DEPTH, 0),
        session.info.get(WRITABLE, False),
        session.autoflush,
    )
    assert after == before, f"boundary state leaked: {before} -> {after}"

    session.rollback()
    session.query(Order).count()  # must not raise PendingRollbackError


# --------------------------------------------------------------------------- #
# Matrix C -- every write shape x every session state                         #
# --------------------------------------------------------------------------- #
# (name, callable, is_write). ``is_write`` is what decides the expected
# outcome, so a new shape only has to be classified, not hand-asserted.
#
# core_delete/text_delete target the seed row's own id (1) rather than a
# nonexistent 999: a delete aimed at nothing would still pass "did not raise"
# under write_boundary without proving anything actually landed, which is
# exactly the gap _WRITE_VERIFY below exists to close.
WRITE_SHAPES = [
    ("orm_add_flush", lambda s: (s.add(Order(label="x")), s.flush()), True),
    ("orm_delete_flush",
     lambda s: (s.delete(s.query(Order).first()), s.flush()), True),
    ("core_insert", lambda s: s.execute(insert(Order).values(label="x")), True),
    ("core_update", lambda s: s.execute(update(Order).values(label="y")), True),
    ("core_delete", lambda s: s.execute(delete(Order).where(Order.id == 1)), True),
    ("text_insert",
     lambda s: s.execute(text("INSERT INTO orders (label) VALUES ('x')")), True),
    ("text_update", lambda s: s.execute(text("UPDATE orders SET label='y'")), True),
    ("text_delete",
     lambda s: s.execute(text("DELETE FROM orders WHERE id=1")), True),
    ("text_cte_write",
     lambda s: s.execute(
         text("WITH t AS (SELECT 1) INSERT INTO orders (label) VALUES ('x')")
     ), True),
    ("text_ddl",
     lambda s: s.execute(text("CREATE TABLE IF NOT EXISTS tmp_t (id int)")), True),
    ("bulk_insert_mappings",
     lambda s: s.bulk_insert_mappings(Order, [{"label": "x"}]), True),
    ("bulk_save_objects", lambda s: s.bulk_save_objects([Order(label="x")]), True),
    ("orm_query", lambda s: s.query(Order).count(), False),
    ("text_select", lambda s: s.execute(text("SELECT 1")).all(), False),
    ("text_select_comment", lambda s: s.execute(text("-- c\nSELECT 1")).all(), False),
    ("text_cte_read",
     lambda s: s.execute(text("WITH t AS (SELECT 1) SELECT * FROM t")).all(), False),
]
STATES = ["no_boundary", "write_boundary", "read_only_boundary", "read_only_entrypoint"]


def _order_labels(session) -> set[str]:
    return {o.label for o in session.query(Order).all()}


# What each write shape must actually have done to the table once its
# boundary has committed -- checked from a fresh session, after the boundary
# has closed, so "no exception" is never mistaken for "the write landed".
# The seed row (label="seed", id=1) is what core_update/text_update relabel
# and what orm_delete_flush/core_delete/text_delete remove; the insert shapes
# add a second row alongside it; text_ddl touches no Order row at all, so it
# is verified by checking the table it actually created.
_WRITE_VERIFY = {
    "orm_add_flush": lambda s: _order_labels(s) == {"seed", "x"},
    "orm_delete_flush": lambda s: _order_labels(s) == set(),
    "core_insert": lambda s: _order_labels(s) == {"seed", "x"},
    "core_update": lambda s: _order_labels(s) == {"y"},
    "core_delete": lambda s: _order_labels(s) == set(),
    "text_insert": lambda s: _order_labels(s) == {"seed", "x"},
    "text_update": lambda s: _order_labels(s) == {"y"},
    "text_delete": lambda s: _order_labels(s) == set(),
    "text_cte_write": lambda s: _order_labels(s) == {"seed", "x"},
    "text_ddl": lambda s: s.execute(
        text("SELECT name FROM sqlite_master WHERE type='table' AND name='tmp_t'")
    ).first()
    is not None,
    "bulk_insert_mappings": lambda s: _order_labels(s) == {"seed", "x"},
    "bulk_save_objects": lambda s: _order_labels(s) == {"seed", "x"},
}


@pytest.mark.parametrize(
    "shape, state",
    [
        pytest.param(shape, state, id=f"{shape[0]}-{state}")
        for shape, state in itertools.product(WRITE_SHAPES, STATES)
    ],
)
def test_guard_covers_every_write_shape(shape, state, guarded, session_factory):
    """A write must raise unless a write boundary is open; a read never does.
    When a write is admitted, it must actually be there afterwards -- not just
    absent an exception."""
    name, action, is_write = shape
    session = guarded(read_only_entrypoint=state == "read_only_entrypoint")
    with session_factory() as seed:  # something for update/delete to touch
        seed.add(Order(id=1, label="seed"))
        seed.commit()

    def body(s):
        action(s)

    call = {
        "no_boundary": body,
        "write_boundary": transactional(body),
        "read_only_boundary": transactional(read_only=True)(body),
        "read_only_entrypoint": body,
    }[state]

    if is_write and state != "write_boundary":
        with pytest.raises(BoundaryError):
            call(session)
        return

    call(session)
    if is_write:
        check = session_factory()
        assert _WRITE_VERIFY[name](check), f"{name} did not land as expected"
