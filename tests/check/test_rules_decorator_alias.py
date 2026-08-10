"""Finding 2 -- an aliased import of ``transactional`` / ``independent_transaction``
made the checker treat the decorated function as undecorated.

``txbound`` and ``txbound.asyncio`` export the same two names, so a module
that touches both worlds -- the mixed sync/async migration state 1.0.0 exists
to support -- is forced to alias at least one of them. Before this fix,
``BOUNDARY_DECORATORS`` was matched against a decorator's *written* name, so
the alias never matched: rule 2 told the developer to add a decorator that
was already there (and its advice, ``exempt_roots``, would have switched
every rule off for a whole directory), and rule 3 went silent on a real
``@independent_transaction`` ORM-param hazard sitting behind the same alias.

The negative space, written down before either fix:
  * a plain, unaliased import must keep working exactly as before (already
    covered by tests/check/test_rules_config.py -- not repeated here)
  * an alias of either decorator, from either module, must resolve
  * an alias of ``independent_transaction`` specifically must not go silent
    on rule 3 the way it did before this fix -- that was the worse of the
    two consequences
  * a name collision -- something else entirely renamed onto
    ``transactional``'s spelling -- must NOT be honoured, in either
    direction: it must not silence a real missing-boundary finding
  * the alias resolution must reach every place a decorator name is
    compared, not just rule 2 -- rules 6 and 7 also decide "is this a
    boundary" from the same written name
"""

import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

SCANNED = (
    '[tool.txbound.check]\nscan_roots = ["app"]\n'
    'model_patterns = ["app/models.py"]\n'
)

MODEL = 'class Order:\n    __tablename__ = "orders"\n'


@pytest.fixture
def run(project, write):
    def _run(files, pyproject=SCANNED):
        write("pyproject.toml", pyproject)
        write("app/models.py", MODEL)
        for rel, content in files.items():
            write(rel, content)
        return collect(load_settings(project))

    return _run


def rules_hit(v):
    return {x.rule for x in v}


def test_a_sync_transactional_alias_silences_missing_boundary(run):
    """``from txbound import transactional as sync_tx`` -- the function
    genuinely carries a boundary, so rule 2 must not tell the reader to add
    one that is already there."""
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "from txbound import transactional as sync_tx\n"
                "\n"
                "\n"
                "@sync_tx\n"
                "def work(session: Session) -> None:\n"
                "    session.add(object())\n"
            )
        }
    )
    assert "missing-boundary" not in rules_hit(v)


def test_an_async_transactional_alias_silences_missing_boundary(run):
    """The same alias, imported from ``txbound.asyncio`` instead -- both
    modules export the same name, so both must resolve."""
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.ext.asyncio import AsyncSession\n"
                "from txbound.asyncio import transactional as aio_tx\n"
                "\n"
                "\n"
                "@aio_tx\n"
                "async def work(session: AsyncSession) -> None:\n"
                "    session.add(object())\n"
                "    await session.flush()\n"
            )
        }
    )
    assert "missing-boundary" not in rules_hit(v)


def test_a_sync_independent_transaction_alias_still_flags_orm_param(run):
    """The worse of the two consequences: an aliased
    ``@independent_transaction`` must still be caught by rule 3. Before this
    fix the alias made the function read as undecorated by every rule,
    including this one -- hiding a real hazard instead of a merely annoying
    false positive.
    """
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "from txbound import independent_transaction as sync_it\n"
                "\n"
                "from app.models import Order\n"
                "\n"
                "\n"
                "@sync_it\n"
                "def audit(session: Session, *, order: Order) -> None:\n"
                "    pass\n"
            )
        }
    )
    assert "independent-orm-param" in rules_hit(v)


def test_an_async_independent_transaction_alias_still_flags_orm_param(run):
    """The exact reproduction from the acceptance report: ``from
    txbound.asyncio import independent_transaction as aio_independent``."""
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.ext.asyncio import AsyncSession\n"
                "from txbound.asyncio import independent_transaction as "
                "aio_independent\n"
                "\n"
                "from app.models import Order\n"
                "\n"
                "\n"
                "@aio_independent\n"
                "async def audit(session: AsyncSession, *, order: Order) -> None:\n"
                "    pass\n"
            )
        }
    )
    assert "independent-orm-param" in rules_hit(v)


def test_a_decorator_name_collision_is_not_honoured(run):
    """``from functools import wraps as transactional`` binds this module's
    own spelling of ``transactional`` to something else entirely. The write
    below is genuinely undecorated, and rule 2 must still say so -- honouring
    the collision would silence a real finding because of an unrelated
    import that happens to share a name.
    """
    v = run(
        {
            "app/svc.py": (
                "from functools import wraps as transactional\n"
                "from sqlalchemy.orm import Session\n"
                "\n"
                "\n"
                "@transactional\n"
                "def fake_boundary(session: Session) -> None:\n"
                "    session.add(object())\n"
            )
        }
    )
    assert "missing-boundary" in rules_hit(v)


def test_an_unaliased_reexport_still_matches_by_spelling(run):
    """A plain, unaliased import from a *third* module
    (``from .decorators import transactional``, itself re-exporting the real
    one) is not a rename -- the spelling is not being repurposed, only
    passed through. This must keep matching literally, the same as before
    this feature existed; only an explicit rename onto a name that denotes
    something else counts as a collision.
    """
    v = run(
        {
            "app/decorators.py": ("from txbound import transactional\n"),
            "app/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "\n"
                "from .decorators import transactional\n"
                "\n"
                "\n"
                "@transactional\n"
                "def work(session: Session) -> None:\n"
                "    session.add(object())\n"
            ),
        }
    )
    assert "missing-boundary" not in rules_hit(v)


def test_an_aliased_boundary_still_gets_rule6_swallow_check(run):
    """Rule 6 decides "is this function a write boundary" from the same
    written decorator name rule 2 does (``_is_write_boundary``). An aliased
    boundary must not go invisible to rule 6 either.
    """
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "from txbound import transactional as sync_tx\n"
                "\n"
                "\n"
                "@sync_tx\n"
                "def work(session: Session) -> None:\n"
                "    try:\n"
                "        session.flush()\n"
                "    except Exception:\n"
                "        pass\n"
            )
        }
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_an_aliased_boundary_still_gets_rule7_check(run):
    """Rule 7 only looks inside a function it can first show carries a
    boundary decorator (``BOUNDARY_DECORATORS & _decorator_names(...)``).
    An aliased boundary awaiting a genuinely external call must still be
    checked, not skipped outright because the alias hid the boundary from
    this gate.
    """
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.ext.asyncio import AsyncSession\n"
                "from txbound.asyncio import transactional as aio_tx\n"
                "\n"
                "\n"
                "@aio_tx\n"
                "async def work(session: AsyncSession) -> None:\n"
                "    session.add(object())\n"
                "    await session.flush()\n"
                "    import httpx\n"
                "\n"
                "    await httpx.post('https://example.test')\n"
            )
        }
    )
    assert "external-await-in-boundary" in rules_hit(v)


def test_an_aliased_boundary_still_exempts_its_own_same_module_helper(run):
    """Rule 2's "reachable from a boundary" exemption
    (``_qualnames_called_within_boundaries``) seeds its frontier from every
    function that carries a boundary decorator, including an aliased one.
    A helper an aliased boundary calls must still be exempt -- not reported
    as needing its own boundary just because the alias hid its caller's
    boundary from the frontier seed.
    """
    v = run(
        {
            "app/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "from txbound import transactional as sync_tx\n"
                "\n"
                "\n"
                "@sync_tx\n"
                "def work(session: Session) -> None:\n"
                "    _persist(session)\n"
                "\n"
                "\n"
                "def _persist(session: Session) -> None:\n"
                "    session.add(object())\n"
            )
        }
    )
    assert "missing-boundary" not in rules_hit(v)
