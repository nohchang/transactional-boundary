"""Rule 7 (re-aimed) and rule 8, over async boundary code.

This module also carries the await-shape axis the async design lists as a
matrix axis: session / helper / external / omitted. Three of its four cells are
only decidable statically -- an omitted await emits no SQL and fires no event,
which is the whole reason the rule exists -- so they are enumerated here rather
than in tests/test_matrix_async.py.
"""

from __future__ import annotations

import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

BOUNDARY = """
from sqlalchemy.ext.asyncio import AsyncSession
from txbound.asyncio import transactional


class Svc:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @transactional
    async def place(self) -> None:
        {body}

    async def _persist(self) -> None:
        await self.session.flush()
"""

AWAIT_SHAPES = {
    # shape -> (body, expected rule id or None)
    "session": ("await self.session.flush()", None),
    "helper": ("await self._persist()", None),
    "external": (
        "await httpx.post('https://example.test')",
        "external-await-in-boundary",
    ),
    # An unresolvable receiver lands in the same bucket, and deliberately so:
    # ``httpx.post`` and ``other.call`` are the same shape to an AST, and the
    # only thing that distinguishes them is a human knowing what httpx is.
    "unresolved": ("await other.call()", "external-await-in-boundary"),
    "omitted": ("self.session.execute(stmt)", "unawaited-session-call"),
}


@pytest.fixture
def configured(project, write):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')

    def _run(body):
        write("app/svc.py", BOUNDARY.format(body=body))
        return collect(load_settings(project))

    return _run


@pytest.mark.parametrize("shape", sorted(AWAIT_SHAPES))
def test_every_await_shape_inside_an_async_boundary(shape, configured):
    body, expected = AWAIT_SHAPES[shape]
    rules = {v.rule for v in configured(body)}
    if expected is None:
        assert rules == set()
    else:
        assert expected in rules


def test_an_awaited_call_is_not_reported(configured):
    assert configured("await self.session.execute(stmt)") == []


def test_an_assigned_coroutine_is_not_reported(configured):
    """``coro = session.execute(...)`` then awaiting it later is deliberate.
    Only a discarded result is the mistake this rule describes."""
    violations = configured("coro = self.session.execute(stmt)")
    assert "unawaited-session-call" not in {v.rule for v in violations}


def test_a_non_coroutine_session_method_is_not_reported(configured):
    """``add`` is not a coroutine on AsyncSession -- calling it without await
    is correct, and flagging it would make the rule noise."""
    violations = configured("self.session.add(order)")
    assert "unawaited-session-call" not in {v.rule for v in violations}


def test_an_unresolved_receiver_is_not_reported(configured):
    """``other.execute(stmt)`` with ``other`` unannotated and never assigned
    from a session/engine source is a receiver the index cannot resolve.
    Rule 8 fails toward silence on that, unlike rules 1 and 5 -- flagging
    every discarded call the checker cannot identify would be noise, not a
    check anyone would keep switched on (see the rule's docstring)."""
    violations = configured("other.execute(stmt)")
    assert "unawaited-session-call" not in {v.rule for v in violations}


def test_a_settle_method_is_left_to_rule_1(configured):
    """``session.commit()`` unawaited is both a lost commit and manual session
    control. One rule owns one line, and rule 1 owned it first."""
    rules = {v.rule for v in configured("self.session.commit()")}
    assert rules == {"manual-session-control"}


def test_a_synchronous_function_is_not_this_rule_s_business(project, write):
    """In a ``def``, ``session.execute(...)`` is a plain call that runs. The
    rule is about a coroutine nobody awaited, so it only looks inside async
    functions."""
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        "from sqlalchemy.orm import Session\n"
        "from txbound import transactional\n"
        "@transactional\n"
        "def place(session: Session) -> None:\n"
        "    session.execute(stmt)\n",
    )
    assert [v.rule for v in collect(load_settings(project))] == []


def test_it_fires_outside_a_boundary_too(project, write):
    """The rule is about a coroutine that never ran, which is just as lost in a
    function carrying no boundary at all."""
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "async def place(session: AsyncSession) -> None:\n"
        "    session.execute(stmt)\n",
    )
    assert "unawaited-session-call" in {
        v.rule for v in collect(load_settings(project))
    }


def test_a_synchronous_session_inside_an_async_def_is_not_reported(project, write):
    """The canonical FastAPI shape: a synchronous ``Session`` dependency used,
    unawaited, inside an ``async def`` route. ``delete``/``execute``/``flush``/
    ``refresh`` on a synchronous ``Session`` return ``None`` (or a already-
    materialised ``Result``) and have already run by the time the line ends --
    that is the normal way to write those lines, not a forgotten await.

    ``SESSION_ANNOTATIONS`` deliberately treats ``Session`` and
    ``AsyncSession`` as the same thing for every other rule, so this is the
    one place that conflation would misfire: without narrowing to
    specifically ``AsyncSession``, this whole function would be reported four
    times over, with a fix ('add await') that produces a ``TypeError`` if
    followed."""
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        "from typing import Annotated\n"
        "from sqlalchemy import update\n"
        "from sqlalchemy.orm import Session\n"
        "\n"
        "\n"
        "def get_db() -> Session: ...\n"
        "def Depends(x): ...\n"
        "\n"
        "\n"
        "async def handler(db: Annotated[Session, Depends(get_db)], item) -> None:\n"
        "    db.delete(item)\n"
        "    db.execute(update(item))\n"
        "    db.flush()\n"
        "    db.refresh(item)\n",
    )
    violations = collect(load_settings(project))
    assert "unawaited-session-call" not in {v.rule for v in violations}


# --------------------------------------------------------------------------- #
# Fix round 2 -- ``is_async`` fell through past a local sync answer to the   #
# flat, tree-wide async sets, so one class's synchronous self.session could  #
# be mistaken for async because an unrelated class elsewhere shares the      #
# attribute or parameter name. ``is_async`` now mirrors ``kind_of``'s        #
# precedence: a name/attribute the local scope has *any* answer for (sync or #
# async) is never overridden by module- or tree-wide evidence.               #
# --------------------------------------------------------------------------- #

ASYNC_REPO = """
from sqlalchemy.ext.asyncio import AsyncSession
from txbound.asyncio import transactional


class AsyncRepo:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @transactional
    async def go(self, item):
        await self.session.execute(item)
"""

SYNC_REPO = """
from sqlalchemy.orm import Session
from txbound.asyncio import transactional


class SyncRepo:
    def __init__(self, session: Session) -> None:
        self.session = session

    @transactional
    async def place(self, item):
        self.session.execute(item)
"""


def test_a_local_sync_self_attr_is_not_shadowed_by_an_unrelated_async_class(
    project, write
):
    """Two unrelated classes that both happen to name their attribute
    ``session`` -- one holding an ``AsyncSession``, the other a plain
    ``Session``. ``SyncRepo.place`` must not be judged by ``AsyncRepo``'s
    attribute just because ``attr_async_kinds`` is keyed by attribute name
    across the whole scanned tree; ``SyncRepo`` itself already answers
    (locally, as sync) for its own ``self.session``.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write("app/a.py", ASYNC_REPO)
    write("app/b.py", SYNC_REPO)
    violations = collect(load_settings(project))
    assert "unawaited-session-call" not in {v.rule for v in violations}
    # And the genuinely async class must still be held to the rule -- this
    # is not a case of the rule going globally quiet.
    write(
        "app/a.py",
        ASYNC_REPO.replace(
            "await self.session.execute(item)", "self.session.execute(item)"
        ),
    )
    violations = collect(load_settings(project))
    assert "unawaited-session-call" in {v.rule for v in violations}


def test_a_local_sync_parameter_is_not_shadowed_by_a_module_level_async_name(
    project, write
):
    """A module-level ``session: AsyncSession`` and a same-named, differently
    -typed parameter in an unrelated ``async def`` in the same file.
    ``h``'s own parameter answers (locally, as sync) for the name ``session``
    inside ``h`` -- the module-level async binding must not reach through it.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from sqlalchemy.orm import Session\n"
        "\n"
        "\n"
        "def make() -> AsyncSession: ...\n"
        "\n"
        "\n"
        "session: AsyncSession = make()\n"
        "\n"
        "\n"
        "async def h(session: Session, item) -> None:\n"
        "    session.execute(item)\n",
    )
    violations = collect(load_settings(project))
    assert "unawaited-session-call" not in {v.rule for v in violations}


def test_it_fires_through_a_base_class_defined_in_another_module(project, write):
    """A base class in one module assigns ``self.session`` from an
    ``AsyncSession``-annotated parameter; a subclass method in a *different*
    module uses it unawaited. This is the ``inherited_async_attrs`` merge in
    :func:`collect` -- without it, this case would go silent for a reason
    that has nothing to do with the receiver being unresolvable.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/base.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "\n"
        "\n"
        "class BaseRepo:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n",
    )
    write(
        "app/orders.py",
        "from txbound.asyncio import transactional\n"
        "\n"
        "from .base import BaseRepo\n"
        "\n"
        "\n"
        "class OrderRepo(BaseRepo):\n"
        "    @transactional\n"
        "    async def place(self, order):\n"
        "        self.session.execute(order)\n",
    )
    violations = collect(load_settings(project))
    assert "unawaited-session-call" in {v.rule for v in violations}


def test_it_fires_through_a_class_body_annotation(project, write):
    """``session: AsyncSession`` declared in the class body (no ``__init__``
    assignment at all) is ``_fill_class_attr``'s own path into
    ``attr_async_kinds`` -- distinct from the ``self.session = session``
    assignment path every other test here exercises.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class Svc:\n"
        "    session: AsyncSession\n"
        "\n"
        "    @transactional\n"
        "    async def place(self, item):\n"
        "        self.session.execute(item)\n",
    )
    violations = collect(load_settings(project))
    assert "unawaited-session-call" in {v.rule for v in violations}


def test_it_fires_through_a_module_level_name(project, write):
    """A module-level ``session: AsyncSession`` used, unawaited, by a
    module-level function that takes no ``session`` parameter of its own --
    ``_fill_module_level``'s path into ``module_async_names``, with no
    per-function shadowing to complicate it.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "\n"
        "\n"
        "def make() -> AsyncSession: ...\n"
        "\n"
        "\n"
        "session: AsyncSession = make()\n"
        "\n"
        "\n"
        "async def place(item) -> None:\n"
        "    session.execute(item)\n",
    )
    violations = collect(load_settings(project))
    assert "unawaited-session-call" in {v.rule for v in violations}


def test_a_synchronous_boundary_is_not_this_rule_s_business(configured):
    """The rule is about holding a connection across an await. A synchronous
    boundary has no awaits in it at all, and rule 6 covers what it does have."""
    violations = configured("self.session.flush()")
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_an_async_boundary_is_no_longer_a_violation_by_itself(configured):
    """This is the loosening: until 1.0.0 the decorator on an ``async def``
    was the violation. Now the awaits inside it are judged instead."""
    assert configured("await self.session.flush()") == []


def test_a_suppression_comment_still_works_on_the_new_rule(configured):
    violations = configured(
        "await httpx.post('https://example.test')  "
        "# txbound: ignore[external-await-in-boundary]"
    )
    assert violations == []


def test_the_old_rule_id_is_reported_as_unknown(configured):
    """A project carrying ``ignore[async-boundary]`` from 0.2.x must be told the
    id is gone, not left with a comment that silently does nothing."""
    violations = configured(
        "await self.session.flush()  # txbound: ignore[async-boundary]"
    )
    assert [v.rule for v in violations] == ["unused-ignore"]
    assert "no rule named 'async-boundary'" in violations[0].problem


# --------------------------------------------------------------------------- #
# Fix round 1 -- two false positives on ordinary correct code, found by      #
# review over throwaway projects.                                           #
# --------------------------------------------------------------------------- #

ANNOTATED_BOUNDARY = """
from typing import Annotated
from sqlalchemy.ext.asyncio import AsyncSession
from txbound.asyncio import transactional


def get_session() -> AsyncSession: ...
def Depends(x): ...


@transactional
async def place(session: Annotated[AsyncSession, Depends(get_session)]) -> None:
    await session.flush()
"""


def test_annotated_session_parameter_is_recognised(project, write):
    """FastAPI's canonical async-session shape, ``Annotated[AsyncSession,
    Depends(...)]``, must resolve to a session -- not to the bare name
    ``Annotated``, which ``_annotation_root_name`` used to fall back to
    because ``Annotated[X, Y]``'s slice is a tuple, a shape it did not
    handle. Before the fix this had no escape: the receiver was already
    annotated, and unresolved_allowlist is deliberately not consulted by
    this rule -- a per-line ignore on every session call would have been
    the only way out.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write("app/svc.py", ANNOTATED_BOUNDARY)
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


NESTED_HELPER_BOUNDARY = """
from sqlalchemy.ext.asyncio import AsyncSession
from txbound.asyncio import transactional


class Svc:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @transactional
    async def place(self) -> None:
        async def _inner() -> None:
            await self.session.flush()
        await _inner()
"""


def test_a_nested_async_helper_awaited_in_the_boundary_is_not_external(
    project, write
):
    """An inline ``async def`` helper defined inside the boundary itself is
    just as much "the boundary's own work" as a same-class method helper --
    ``_same_module_helper`` must resolve it by its caller-nested qualname,
    not only a module-level or ``self.<attr>`` one.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write("app/svc.py", NESTED_HELPER_BOUNDARY)
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


# --------------------------------------------------------------------------- #
# Fix round 2 -- the Annotated fix's Tuple-slice branch was not scoped to    #
# Annotated itself, so any Subscript-of-a-Tuple (e.g. tuple[X, Y]) took its  #
# first element too.                                                        #
# --------------------------------------------------------------------------- #

TUPLE_SLICE_SVC = """
from sqlalchemy.ext.asyncio import AsyncSession


def do_something(pair: tuple[AsyncSession, int]) -> None:
    pair.close()
"""


def test_an_ordinary_tuple_annotation_is_not_mistaken_for_annotated(project, write):
    """``tuple[AsyncSession, int]`` is a plain 2-tuple, not
    ``Annotated[AsyncSession, ...]`` -- both are a Subscript over a Tuple
    slice, but only ``Annotated`` privileges its first element as the
    subject. ``pair.close()`` must not resolve as a session method just
    because ``AsyncSession`` happens to sit first in the tuple.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write("app/svc.py", TUPLE_SLICE_SVC)
    violations = collect(load_settings(project))
    assert violations == []


# --------------------------------------------------------------------------- #
# Finding 5 -- rule 7 fired on both of the README's flagship composition     #
# examples: a joined inner call on an injected service (self.orders.place),  #
# and an @independent_transaction @staticmethod audit writer reached by      #
# class name (AuditLog.record_failure). Neither receiver's type is knowable  #
# to this checker; the exemption below is matched by bare callee name        #
# against every boundary-carrying function in the scanned tree instead.     #
#                                                                             #
# The negative space, written down before the fix:                          #
#   * a composed-service call through an attribute this checker cannot type  #
#     must go silent (the false positive)                                   #
#   * a @staticmethod boundary reached by class name must go silent (the     #
#     other false positive)                                                 #
#   * a genuinely external call, and an unresolved receiver naming nothing   #
#     declared anywhere as a boundary, must both still fire -- covered by    #
#     the "external"/"unresolved" cells of AWAIT_SHAPES above, which this    #
#     fix must not change                                                   #
# --------------------------------------------------------------------------- #


def test_a_composed_service_call_through_an_unresolvable_attribute_is_not_external(
    project, write
):
    """``self.orders`` is never annotated -- its type comes from whatever
    constructed ``SignupService``, which this checker does not trace. Before
    this fix, an unresolvable attribute receiver was always one finding;
    now a callee name that matches a boundary-carrying function anywhere in
    the scanned tree (``OrderService.place``, in a different module) is
    exempted instead.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/orders.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class OrderService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def place(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await self.session.flush()\n",
    )
    write(
        "app/users.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession, orders) -> None:\n"
        "        self.session = session\n"
        "        self.orders = orders\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await self.orders.place(label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_a_staticmethod_independent_transaction_reached_by_class_name_is_not_external(
    project, write
):
    """``AuditLog.record_failure`` is a ``@staticmethod`` carrying
    ``@independent_transaction`` in a different module -- the README's own
    audit-writer shape. ``AuditLog`` is a bare class name this rule has no
    annotation or factory call to resolve, the way it does for a session;
    the exemption must still reach it by callee name.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/audit.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import independent_transaction\n"
        "\n"
        "\n"
        "class AuditLog:\n"
        "    @staticmethod\n"
        "    @independent_transaction\n"
        "    async def record_failure(session: AsyncSession, *, label: str) -> None:\n"
        "        session.add(label)\n"
        "        await session.flush()\n",
    )
    write(
        "app/users.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "from .audit import AuditLog\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await AuditLog.record_failure(label='signup-note')\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_a_name_matching_no_declared_boundary_is_still_external(project, write):
    """The other half of the negative space: an unresolvable receiver whose
    method name matches *nothing* declared as a boundary anywhere in the
    scanned tree must still be one finding -- the exemption above must not
    widen into "any unresolved attribute call is fine now".
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/orders.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class OrderService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def place(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await self.session.flush()\n",
    )
    write(
        "app/users.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession, mailer) -> None:\n"
        "        self.session = session\n"
        "        self.mailer = mailer\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await self.mailer.send(label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" in {v.rule for v in violations}


# --------------------------------------------------------------------------- #
# Round 2, Finding 1 -- the third exemption's bare-Name branch matched any    #
# name anywhere in the scanned tree, including a name provably imported from #
# outside the project (`from ext_lib import send`). Unlike an attribute      #
# receiver, a bare name's origin *is* knowable via the import that bound it, #
# so this checker has no excuse to guess there.                             #
#                                                                             #
# The negative space:                                                       #
#   * an absolute import from a package this run never scanned must not be  #
#     exempted, even when its spelling collides with a real boundary        #
#     elsewhere in the tree (the false negative this round closes)          #
#   * a relative import, and an absolute import under a package this run    #
#     DID scan, are legitimate cross-module composed calls and must stay    #
#     exempt -- the fix must not also break the shape it is meant to keep   #
#   * a read-only boundary must no longer widen the tree-wide harvest, so a #
#     genuinely external call sharing its name (`client.get(...)` next to a #
#     read-only `get` accessor) is still reported                          #
# --------------------------------------------------------------------------- #


def test_a_name_imported_from_outside_the_scanned_tree_is_not_exempted(project, write):
    """`send` is imported from `ext_lib`, a package nothing in this run's
    `scan_roots` lives under. An unrelated `Outbox.send` boundary existing
    elsewhere in the tree must not exempt this genuinely external call --
    this checker can tell `send` came from outside the project, so it must
    not guess in the collision's favour the way it does for an attribute
    receiver.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/outbox.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class Outbox:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def send(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await self.session.flush()\n",
    )
    write(
        "app/mail.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from ext_lib import send\n"
        "\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class Mailer:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def notify(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await send(label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" in {v.rule for v in violations}


def test_a_relative_import_of_a_real_boundary_stays_exempt(project, write):
    """`from .audit import record_failure` is a relative import -- it can
    only resolve inside this project's own package, so it is never treated
    as external, and the composed call must stay exempt.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/audit.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import independent_transaction\n"
        "\n"
        "\n"
        "@independent_transaction\n"
        "async def record_failure(session: AsyncSession, *, label: str) -> None:\n"
        "    session.add(label)\n"
        "    await session.flush()\n",
    )
    write(
        "app/signup.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "from .audit import record_failure\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await record_failure(label=label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_an_absolute_import_under_a_scanned_package_stays_exempt(project, write):
    """`from app.audit import record_failure` is absolute, but `app` is one
    of the packages this run actually scanned -- the same legitimate
    cross-module composed call as the relative-import case, spelled the
    other way FastAPI-style projects often write it.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/audit.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import independent_transaction\n"
        "\n"
        "\n"
        "@independent_transaction\n"
        "async def record_failure(session: AsyncSession, *, label: str) -> None:\n"
        "    session.add(label)\n"
        "    await session.flush()\n",
    )
    write(
        "app/signup.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "from app.audit import record_failure\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await record_failure(label=label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


# --------------------------------------------------------------------------- #
# Round 3, Finding 1 -- project_packages took only each scanned file's       #
# FIRST path segment, so a src-layout ("src/app/services/x.py", package     #
# "app") or a monorepo root ("backend/app/services/x.py") had every         #
# intra-project absolute import judged external by mistake -- the flagship  #
# composed-call shape, false-positive, on a layout this repository itself   #
# uses. Fixed by collecting every directory segment, not just the first.    #
# --------------------------------------------------------------------------- #


def test_an_absolute_import_under_a_src_layout_package_stays_exempt(project, write):
    """`src/app/services/x.py` scans under `src`, but the import
    `from app.services.audit import record_failure` names `app`, one
    directory level down -- not the scanned root's own leading segment.
    """
    write(
        "pyproject.toml",
        '[tool.txbound.check]\nscan_roots = ["src/app/services"]\n',
    )
    write(
        "src/app/services/audit.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import independent_transaction\n"
        "\n"
        "\n"
        "@independent_transaction\n"
        "async def record_failure(session: AsyncSession, *, label: str) -> None:\n"
        "    session.add(label)\n"
        "    await session.flush()\n",
    )
    write(
        "src/app/services/signup.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "from app.services.audit import record_failure\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await record_failure(label=label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_an_absolute_import_under_a_monorepo_root_stays_exempt(project, write):
    """The same shape, spelled the other way a monorepo often is --
    `backend/app/services/x.py` scanning under `backend`, importing from
    `app.services`, one level down again.
    """
    write(
        "pyproject.toml",
        '[tool.txbound.check]\nscan_roots = ["backend/app/services"]\n',
    )
    write(
        "backend/app/services/audit.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import independent_transaction\n"
        "\n"
        "\n"
        "@independent_transaction\n"
        "async def record_failure(session: AsyncSession, *, label: str) -> None:\n"
        "    session.add(label)\n"
        "    await session.flush()\n",
    )
    write(
        "backend/app/services/signup.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "from app.services.audit import record_failure\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await record_failure(label=label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_a_read_only_boundary_does_not_widen_the_tree_wide_exemption(project, write):
    """`ReadRepo.get` is `@transactional(read_only=True)` -- the shape most
    likely, in an ordinary codebase, to share a spelling with a genuinely
    external call. It must not be harvested into the tree-wide exemption,
    so `Fetcher.fetch`'s real external round trip, `client.get(...)`, must
    still be reported.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/repo.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class ReadRepo:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional(read_only=True)\n"
        "    async def get(self, item_id: int):\n"
        "        return await self.session.get(object, item_id)\n",
    )
    write(
        "app/fetcher.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "\n"
        "class Fetcher:\n"
        "    def __init__(self, session: AsyncSession, client) -> None:\n"
        "        self.session = session\n"
        "        self.client = client\n"
        "\n"
        "    @transactional\n"
        "    async def fetch(self, url: str) -> None:\n"
        "        self.session.add(url)\n"
        "        await self.client.get(url)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" in {v.rule for v in violations}


def test_a_write_boundary_still_widens_the_tree_wide_exemption(project, write):
    """The write-only gate must not remove coverage for the two README
    shapes themselves -- pinned here directly against a write
    `@independent_transaction`, mirroring `AuditLog.record_failure`.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/audit.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import independent_transaction\n"
        "\n"
        "\n"
        "class AuditLog:\n"
        "    @staticmethod\n"
        "    @independent_transaction\n"
        "    async def record_failure(session: AsyncSession, *, label: str) -> None:\n"
        "        session.add(label)\n"
        "        await session.flush()\n",
    )
    write(
        "app/users.py",
        "from sqlalchemy.ext.asyncio import AsyncSession\n"
        "from txbound.asyncio import transactional\n"
        "\n"
        "from .audit import AuditLog\n"
        "\n"
        "\n"
        "class SignupService:\n"
        "    def __init__(self, session: AsyncSession) -> None:\n"
        "        self.session = session\n"
        "\n"
        "    @transactional\n"
        "    async def register(self, label: str) -> None:\n"
        "        self.session.add(label)\n"
        "        await AuditLog.record_failure(label=label)\n",
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


# --------------------------------------------------------------------------- #
# Round 2, Finding 5 (acceptance finding 10) -- rule 8's message says "the   #
# write is lost" for every discarded AsyncSession coroutine, which is wrong  #
# specifically for flush(): measured empirically in the acceptance run, an  #
# unawaited flush() inside a boundary still lets the write through, because #
# session.add()/session.delete() already queued it synchronously and the   #
# boundary's own commit flushes whatever is still pending regardless. What  #
# actually breaks is flush()'s own job (a generated PK not being back yet,  #
# a flush-time error surfacing at commit instead of here), not the row.    #
#                                                                             #
# Negative space: execute() (and every other coroutine method) is the ONLY  #
# path to what it does, so "the write is lost" stays exactly right there    #
# and must not be softened by this fix.                                     #
# --------------------------------------------------------------------------- #


def test_rule8_flush_message_does_not_claim_the_write_is_lost(configured):
    """An unawaited flush() must not tell the reader to go hunting for a
    row that is actually in the table -- see check_unawaited_session_call's
    docstring and the acceptance run's own measurement (HTTP 200 {'id':
    -1}, row present) for why the old wording was actively misleading here.
    """
    violations = configured("self.session.flush()")
    hits = [v for v in violations if v.rule == "unawaited-session-call"]
    assert len(hits) == 1
    assert "the write is lost" not in hits[0].problem
    assert "boundary's own commit" in hits[0].problem


def test_rule8_execute_message_still_says_the_write_is_lost(configured):
    """execute() is unaffected by the flush()-specific fix -- it is still
    the only path to whatever it does, so the original wording stays
    exactly right for it.
    """
    violations = configured("self.session.execute(stmt)")
    hits = [v for v in violations if v.rule == "unawaited-session-call"]
    assert len(hits) == 1
    assert "the write is lost" in hits[0].problem


# --------------------------------------------------------------------------- #
# Whole-branch review, Critical 1 -- rule 7 reported SQLAlchemy's canonical  #
# async streaming idiom. Until 1.0.0 rule 7 flagged any boundary on an      #
# async def, so nobody could reach this; this branch made async boundaries  #
# usable and then reported the standard way to read a large result set     #
# inside one, with no annotation able to silence it (the receiver, an       #
# AsyncResult, is never the session to begin with).                        #
#                                                                            #
# Negative space:                                                          #
#   * all four measured spellings must go silent (plain, annotated,        #
#     chained, and the raw-connection escape rule 5 already owns)          #
#   * a genuinely external call, an unresolvable receiver naming nothing   #
#     declared, and asyncio.sleep must all still fire, unaffected          #
#   * a local assigned from something that is NOT the session's stream     #
#     must not become exempt -- the taint is by origin, not by the local's #
#     own name or a coincidental method name                               #
# --------------------------------------------------------------------------- #

STREAM_SVC = """
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from txbound.asyncio import transactional


class Order:
    pass


class Svc:
    def __init__(self, session: AsyncSession, client) -> None:
        self.session = session
        self.client = client

    @transactional(read_only=True)
    async def place(self) -> list:
        {body}
"""


def test_rule7_stream_then_await_all_is_not_external(project, write):
    """result = await self.session.stream(...); return await result.all() --
    the receiver of the second await is an AsyncResult, not the session,
    but it is the session's own database work all the same.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(
            body=(
                "result = await self.session.stream(select(Order))\n"
                "        return await result.all()"
            )
        ),
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_rule7_stream_with_an_explicit_annotation_is_not_external(project, write):
    """The exact escape a reader would try first -- annotating the local --
    must not be a dead end: `AsyncResult` was never going to resolve as a
    session through the ordinary annotation path, so the taint must not
    depend on whether the local is annotated at all.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(
            body=(
                "from sqlalchemy.ext.asyncio.result import AsyncResult\n"
                "        result: AsyncResult = await self.session.stream(\n"
                "            select(Order)\n"
                "        )\n"
                "        return await result.all()"
            )
        ),
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_rule7_stream_scalars_chained_inline_is_not_external(project, write):
    """No intermediate variable at all -- the chained spelling."""
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(
            body=(
                "return await (\n"
                "            await self.session.stream_scalars(select(Order))\n"
                "        ).all()"
            )
        ),
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" not in {v.rule for v in violations}


def test_rule7_connection_execute_is_not_reported_by_rule7(project, write):
    """conn = await self.session.connection(); await conn.execute(...) --
    a real hazard, but rule 5 (raw-connection) already names it correctly;
    rule 7 must not add a second, wrongly-worded finding on the same
    receiver.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(
            body=(
                "conn = await self.session.connection()\n"
                "        await conn.execute(select(Order))\n"
                "        return []"
            )
        ),
    )
    violations = collect(load_settings(project))
    rules_hit = {v.rule for v in violations}
    assert "external-await-in-boundary" not in rules_hit
    assert "raw-connection" in rules_hit


def test_rule7_a_local_from_something_other_than_the_session_is_still_external(
    project, write
):
    """The taint is by origin: a local named `result`, assigned from
    `self.client.stream_scalars(...)` -- a resolvable receiver, but not the
    session -- must not become exempt just because the shape (assign, then
    await a method on the local) matches.

    Both awaits here are external on their own terms (`self.client` never
    resolves to the session), so this must report exactly two findings --
    counted, not just checked for membership, precisely so a mutation that
    starts exempting `result.all()` by method-name alone (ignoring which
    receiver `stream_scalars` was actually called on) cannot hide behind
    the first await still firing on its own.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(
            body=(
                "result = await self.client.stream_scalars(select(Order))\n"
                "        return await result.all()"
            )
        ),
    )
    violations = collect(load_settings(project))
    hits = [v for v in violations if v.rule == "external-await-in-boundary"]
    assert len(hits) == 2


def test_rule7_external_get_still_fires_alongside_the_new_exemption(project, write):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(body="await self.client.get('https://example.test')\n"),
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" in {v.rule for v in violations}


def test_rule7_asyncio_sleep_still_fires_alongside_the_new_exemption(project, write):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write(
        "app/svc.py",
        STREAM_SVC.format(
            body="import asyncio\n        await asyncio.sleep(1)\n"
        ),
    )
    violations = collect(load_settings(project))
    assert "external-await-in-boundary" in {v.rule for v in violations}
