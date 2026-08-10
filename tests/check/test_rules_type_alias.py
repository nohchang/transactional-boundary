"""Module-level type aliases (``AsyncDbSession = Annotated[AsyncSession,
Depends(...)]``), resolved wherever an annotation's root name is not
otherwise recognised.

The README teaches exactly this shape for FastAPI: the alias is defined once
in a dependencies module and used everywhere a route takes a session. Before
this, the checker did not follow it -- on the README's own layout, rules 1
and 5 degraded to ``unresolved-receiver``, rules 2 and 8 went silent, and
rule 7 turned a correct, awaited ``db.execute(...)`` inside a boundary into a
false positive. Every test here writes a throwaway project across one or two
files and asserts a specific rule id, the same discipline the other rule
test files use.
"""

import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

SCANNED = '[tool.txbound.check]\nscan_roots = ["app"]\n'


@pytest.fixture
def run(project, write):
    """Write a throwaway project across one or more files and collect its
    violations."""

    def _run(files, pyproject=SCANNED):
        write("pyproject.toml", pyproject)
        for rel, content in files.items():
            write(rel, content)
        return collect(load_settings(project))

    return _run


def rules_hit(violations):
    return {v.rule for v in violations}


ASYNC_DEPS = """
from typing import Annotated

from sqlalchemy.ext.asyncio import AsyncSession


def get_async_db_session() -> AsyncSession: ...
def Depends(x): ...


AsyncDbSession = Annotated[AsyncSession, Depends(get_async_db_session)]
"""


def test_a_same_module_alias_carries_both_session_and_async_evidence(run):
    """The alias defined and used in one file, with no cross-module merge
    involved at all -- isolates the pre-pass (``_module_level_type_aliases``)
    and the async-evidence fallback in ``_is_async_session_annotation`` from
    the cross-module merge tested below."""
    violations = run(
        {
            "app/svc.py": ASYNC_DEPS
            + (
                "from txbound.asyncio import transactional\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def place(db: AsyncDbSession) -> None:\n"
                "    db.execute('x')\n"
            )
        }
    )
    assert "unawaited-session-call" in rules_hit(violations)


def test_the_readme_layout_with_correct_code_is_silent(run):
    """The README's own two-file layout -- the alias in ``deps.py``, a route
    in ``routes.py`` -- with every call correctly awaited inside a boundary.
    This is the shape the review ran and found turning red for no reason;
    it must report nothing at all."""
    violations = run(
        {
            "app/deps.py": ASYNC_DEPS,
            "app/routes.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "from .deps import AsyncDbSession\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def place_order(db: AsyncDbSession, order) -> None:\n"
                "    await db.execute(order)\n"
                "    await db.flush()\n"
            ),
        }
    )
    assert violations == []


def test_the_readme_layout_fires_rule8_when_await_is_omitted(run):
    """Same two-file layout as above, ``await`` dropped from ``execute()``.
    The alias must resolve in ``routes.py``, which never defines it itself
    -- only ``deps.py`` does -- so this specifically exercises the
    cross-module merge in ``collect()``, not just the pre-pass."""
    violations = run(
        {
            "app/deps.py": ASYNC_DEPS,
            "app/routes.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "from .deps import AsyncDbSession\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def place_order(db: AsyncDbSession, order) -> None:\n"
                "    db.execute(order)\n"
            ),
        }
    )
    assert "unawaited-session-call" in rules_hit(violations)


def test_the_readme_layout_fires_rule2_when_write_has_no_boundary(run):
    """Same cross-module alias, a write with no ``@transactional`` at all.
    Before this fix, rule 2 went silent on exactly this shape because
    ``db``'s kind never resolved past ``unresolved-receiver``."""
    violations = run(
        {
            "app/deps.py": ASYNC_DEPS,
            "app/routes.py": (
                "from .deps import AsyncDbSession\n"
                "\n"
                "\n"
                "async def place_order(db: AsyncDbSession, order) -> None:\n"
                "    db.add(order)\n"
            ),
        }
    )
    assert "missing-boundary" in rules_hit(violations)


def test_the_readme_layout_rule7_flags_only_the_genuinely_external_await(run):
    """The review's sharpest finding: with the alias unresolved, rule 7 saw
    *three* awaits inside the boundary as external -- the boundary's own
    ``db.execute()`` and ``db.flush()`` alongside the one genuinely external
    ``httpx.post()`` -- turning two correct lines red. Only the httpx call
    must be reported once the alias resolves.
    """
    violations = run(
        {
            "app/deps.py": ASYNC_DEPS,
            "app/routes.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "from .deps import AsyncDbSession\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def place_order(db: AsyncDbSession, order) -> None:\n"
                "    await db.execute(order)\n"
                "    await db.flush()\n"
                "    import httpx\n"
                "\n"
                "    await httpx.post('https://example.test')\n"
            ),
        }
    )
    findings = [v for v in violations if v.rule == "external-await-in-boundary"]
    assert len(findings) == 1
    assert findings[0].line == 12


def test_a_sync_session_alias_inside_an_async_def_does_not_fire_rule8(run):
    """``DbSession = Annotated[Session, Depends(...)]`` -- the synchronous
    dependency alias, used inside an ``async def``. The alias must not lose
    the sync/AsyncSession distinction rule 8 depends on: ``db.flush()``
    returning ``None`` unawaited is the normal way to write that line, not a
    forgotten await.
    """
    violations = run(
        {
            "app/deps.py": (
                "from typing import Annotated\n"
                "\n"
                "from sqlalchemy.orm import Session\n"
                "\n"
                "\n"
                "def get_db_session() -> Session: ...\n"
                "def Depends(x): ...\n"
                "\n"
                "\n"
                "DbSession = Annotated[Session, Depends(get_db_session)]\n"
            ),
            "app/routes.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "from .deps import DbSession\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def do_thing(db: DbSession) -> None:\n"
                "    db.flush()\n"
            ),
        }
    )
    assert "unawaited-session-call" not in rules_hit(violations)


def test_a_non_session_alias_does_not_resolve_as_a_session(run):
    """``X = Annotated[int, "meta"]`` must resolve to ``"int"`` and nothing
    further -- never to a session. A branch that indexed into ``Annotated``'s
    first element indiscriminately, without checking the wrapped value's
    shape first, was the exact regression fixed two rounds before this one;
    this is that same failure mode's alias-table equivalent.
    """
    violations = run(
        {
            "app/deps.py": (
                "from typing import Annotated\n\n\nX = Annotated[int, 'meta']\n"
            ),
            "app/routes.py": (
                "from .deps import X\n"
                "\n"
                "\n"
                "async def do_thing(x: X) -> None:\n"
                "    x.execute(1)\n"
            ),
        }
    )
    assert violations == []


def test_a_call_is_never_an_alias(run):
    """``NotAType = SessionLocal()`` is a session *instance*, not a type --
    a call must never enter the alias table. Used as an annotation anyway
    (a user error the checker cannot prevent), it must resolve exactly like
    any other unrecognised name: no finding, not a session.
    """
    violations = run(
        {
            "app/deps.py": (
                "def SessionLocal(): ...\n" "\n" "\n" "NotAType = SessionLocal()\n"
            ),
            "app/routes.py": (
                "from .deps import NotAType\n"
                "\n"
                "\n"
                "async def place(x: NotAType) -> None:\n"
                "    x.execute('x')\n"
            ),
        }
    )
    assert violations == []


def test_a_bare_reexport_alias_is_recognised(run):
    """``X = AsyncSession``, with no ``Annotated[...]`` wrapper at all, is
    still an alias -- the simplest possible re-export."""
    violations = run(
        {
            "app/deps.py": (
                "from sqlalchemy.ext.asyncio import AsyncSession\n\n\n"
                "X = AsyncSession\n"
            ),
            "app/routes.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "from .deps import X\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def place(db: X) -> None:\n"
                "    db.execute('x')\n"
            ),
        }
    )
    assert "unawaited-session-call" in rules_hit(violations)


def test_an_alias_defined_outside_the_scanned_roots_goes_silent(run):
    """The alias lives in ``vendor/deps.py``, outside ``scan_roots =
    ["app"]`` -- this run never parses that file, so it never enters the
    type-alias table. ``db.execute(...)`` unawaited is a real defect here,
    and this rule goes quiet on it anyway: an alias this checker cannot read
    is the documented boundary (see ``_module_level_type_aliases``), not a
    case worth guessing at.
    """
    write_files = {
        "vendor/deps.py": ASYNC_DEPS,
        "app/routes.py": (
            "from txbound.asyncio import transactional\n"
            "\n"
            "from vendor.deps import AsyncDbSession\n"
            "\n"
            "\n"
            "@transactional\n"
            "async def place_order(db: AsyncDbSession, order) -> None:\n"
            "    db.execute(order)\n"
        ),
    }
    violations = run(write_files)
    assert violations == []


# --------------------------------------------------------------------------- #
# Fix round 1 -- two new false positives on correct code, found by review    #
# before this checker's own dogfooding caught them.                         #
#                                                                             #
# The negative space, written down before either fix: what must NOT resolve  #
# through an alias --                                                       #
#   1. a name this module binds itself (class/def/assignment), colliding    #
#      with an unrelated alias of the same name in a module it never        #
#      imports from (Finding 1)                                             #
#   2. a qualified non-DB type wrapped in Annotated (Finding 2, shape 1)     #
#   3. the same qualified non-DB type re-exported bare, no Annotated at all  #
#      (Finding 2, shape 2)                                                 #
#   4. a plain generic container with no Annotated wrapper at all -- already #
#      covered by the shape-check in _module_level_type_aliases, pinned     #
#      here so a future change to that check cannot silently widen it       #
# --------------------------------------------------------------------------- #


def test_a_cross_module_name_collision_does_not_resolve(run):
    """``Ledger`` is a database-session alias in one file and an unrelated,
    ordinary class in another that never imports it. The second file's
    ``led: Ledger`` means its own class -- an unrelated module's alias of
    the same name must not reach it. The honest answer is
    ``unresolved-receiver`` on ``led.commit()`` (rule 1's own strict-method
    list), the same as the base tree before aliases existed at all; upgrading
    that to a firm ``unawaited-session-call``/``manual-session-control`` is
    exactly the missing local-wins precedence this rule's ``is_async`` fix
    needed two rounds before this one, one layer earlier.
    """
    violations = run(
        {
            "app/n_collide_alias.py": ASYNC_DEPS.replace(
                "AsyncDbSession", "Ledger"
            ),
            "app/n_collide_class.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "\n"
                "class Ledger:\n"
                "    def execute(self, q): ...\n"
                "    def commit(self): ...\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def work(led: Ledger) -> None:\n"
                "    led.execute('q')\n"
                "    led.commit()\n"
            ),
        }
    )
    assert rules_hit(violations) == {"unresolved-receiver"}


def test_an_annotated_qualified_non_db_alias_does_not_resolve(run):
    """``HttpSession = Annotated[requests.Session, Depends(...)]`` -- the
    wrapped type is ``requests.Session``, not SQLAlchemy's, and a directly
    written ``http: requests.Session`` parameter is already correctly
    ignored. The alias must not be worse than the annotation it stands for:
    ``http.close()`` must not become ``manual-session-control``.
    """
    violations = run(
        {
            "app/deps.py": (
                "from typing import Annotated\n"
                "\n"
                "import requests\n"
                "\n"
                "\n"
                "def get_http() -> requests.Session: ...\n"
                "def Depends(x): ...\n"
                "\n"
                "\n"
                "HttpSession = Annotated[requests.Session, Depends(get_http)]\n"
            ),
            "app/routes.py": (
                "from .deps import HttpSession\n"
                "\n"
                "\n"
                "def use_annotated(http: HttpSession) -> None:\n"
                "    http.close()\n"
            ),
        }
    )
    assert violations == []


def test_a_bare_qualified_non_db_alias_does_not_resolve(run):
    """``BareHttp = requests.Session``, no ``Annotated[...]`` wrapper at all
    -- the simplest possible re-export of a qualified non-DB type. Same
    requirement as the ``Annotated``-wrapped case above, exercising the
    qualifier check on a bare ``Attribute`` value instead of a ``Subscript``.
    """
    violations = run(
        {
            "app/deps.py": ("import requests\n\n\nBareHttp = requests.Session\n"),
            "app/routes.py": (
                "from .deps import BareHttp\n"
                "\n"
                "\n"
                "def use_bare(http: BareHttp) -> None:\n"
                "    http.close()\n"
            ),
        }
    )
    assert violations == []


def test_a_plain_generic_container_alias_does_not_resolve_as_a_session(run):
    """``X = list[int]`` -- a generic container with no ``Annotated``
    wrapper. Already excluded by the value-shape check in
    ``_module_level_type_aliases`` (a bare ``Subscript`` is accepted, but
    its root name is ``"int"``, not a session name); pinned as its own test
    so a future change to that check cannot silently widen what counts as
    a session alias.
    """
    violations = run(
        {
            "app/deps.py": "X = list[int]\n",
            "app/routes.py": (
                "from .deps import X\n"
                "\n"
                "\n"
                "def use_it(x: X) -> None:\n"
                "    x.execute(1)\n"
            ),
        }
    )
    assert violations == []


# --------------------------------------------------------------------------- #
# Fix round 2 -- per-module scoping cut a chain crossing three modules one   #
# hop short. Scoping only pulls in the value an imported name maps to       #
# ONE level; a module that never imported the intermediate name must still  #
# see the fully-resolved final type, without that intermediate name ever    #
# becoming visible to it -- exactly what _resolve_alias_root_name's own     #
# cycle-guarded walk, applied to the merged table instead of the scoped     #
# one, is for.                                                              #
# --------------------------------------------------------------------------- #


def test_a_chain_across_three_modules_resolves_in_full(run):
    """``ChainOne`` is defined in ``chain_a.py``; ``chain_b.py`` imports only
    ``ChainOne`` and re-aliases it as ``ChainTwo``; ``routes.py`` imports only
    ``ChainTwo`` -- never ``ChainOne``, which must stay invisible to it. The
    scoped table handed to ``routes.py`` before this fix contained
    ``{"ChainTwo": "ChainOne"}`` and stopped there, one hop short of
    ``AsyncSession``, because ``ChainOne`` was never itself a name
    ``routes.py`` imported.
    """
    violations = run(
        {
            "app/chain_a.py": ASYNC_DEPS.replace("AsyncDbSession", "ChainOne"),
            "app/chain_b.py": "from .chain_a import ChainOne\n\nChainTwo = ChainOne\n",
            "app/routes.py": (
                "from txbound.asyncio import transactional\n"
                "\n"
                "from .chain_b import ChainTwo\n"
                "\n"
                "\n"
                "@transactional\n"
                "async def place(db: ChainTwo) -> None:\n"
                "    db.execute('x')\n"
            ),
        }
    )
    assert "unawaited-session-call" in rules_hit(violations)
