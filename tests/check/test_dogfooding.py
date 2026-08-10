"""Regressions found by running the checker against a real FastAPI app that
follows the README to the letter, right before first publication.

Three traps surfaced. (1) Rule 1 flagged ``session.close()`` in the README's
own documented entrypoint glue -- the checker contradicted the docs. (2) A
``scan_roots`` entry pointing at a file (or at nothing) silently scanned
zero files while marking the rule configured -- a green result covering
nothing, the exact failure mode this package exists to prevent. (3)
``model_patterns`` had the same silent-nothing behaviour and additionally
could not point at a single ``models.py`` file at all.
"""

import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

CONFIG = (
    "[tool.txbound.check]\n"
    'scan_roots = ["app/services"]\n'
    'entrypoint_roots = ["app/api"]\n'
    'model_patterns = ["app/models"]\n'
    'session_factories = ["SessionLocal"]\n'
)


@pytest.fixture
def run(project, write):
    def _run(files, pyproject=CONFIG):
        write("pyproject.toml", pyproject)
        for rel, content in files.items():
            write(rel, content)
        return collect(load_settings(project))

    return _run


def rules_hit(v):
    return {x.rule for x in v}


# --------------------------------------------------------------------------- #
# Rule 1 must not contradict the README's documented entrypoint glue         #
# --------------------------------------------------------------------------- #
GLUE = (
    "import txbound\n"
    "from app.db import SessionLocal\n"
    "def get_db_session():\n"
    "    session = SessionLocal()\n"
    "    txbound.install_boundary_guard(session)\n"
    "    try:\n"
    "        yield session\n"
    "    finally:\n"
    "        session.close()\n"
)


def test_rule1_close_in_an_entrypoint_is_the_documented_pattern(run):
    """The entrypoint creates the session and owns its lifetime -- closing it
    there is the FastAPI/Flask glue the README ships. Flagging it tells the
    user to delete a line the docs told them to write."""
    v = run({"app/api/deps.py": GLUE})
    assert "manual-session-control" not in rules_hit(v), [str(x) for x in v]


def test_rule1_owner_close_is_fine_with_an_annotated_assignment(run):
    """Typed glue (`session: Session = SessionLocal()`) is the same
    ownership shape as the plain assignment and must not be flagged."""
    v = run(
        {
            "app/api/deps.py": (
                "import txbound\n"
                "from sqlalchemy.orm import Session\n"
                "from app.db import SessionLocal\n"
                "def get_db_session():\n"
                "    session: Session = SessionLocal()\n"
                "    txbound.install_boundary_guard(session)\n"
                "    try:\n"
                "        yield session\n"
                "    finally:\n"
                "        session.close()\n"
            )
        }
    )
    assert "manual-session-control" not in rules_hit(v), [str(x) for x in v]


def test_rule1_owner_close_is_fine_even_under_scan_roots(run):
    """Ownership, not file location, is what makes a close() legitimate. A
    lazy config whose scan_roots swallow the entrypoint glue (scan_roots =
    ["app"] over a one-package app), or a worker loop living next to the
    services, must not get flagged for closing a session it created."""
    v = run({"app/services/worker.py": GLUE})
    assert "manual-session-control" not in rules_hit(v), [str(x) for x in v]


def test_rule1_commit_in_an_entrypoint_is_still_flagged(run):
    """Owning the lifetime is not owning the commit -- settling the
    transaction from the entrypoint is still rule 1's business."""
    v = run(
        {
            "app/api/deps.py": (
                "import txbound\n"
                "from app.db import SessionLocal\n"
                "def get_db_session():\n"
                "    session = SessionLocal()\n"
                "    txbound.install_boundary_guard(session)\n"
                "    yield session\n"
                "    session.commit()\n"
            )
        }
    )
    assert "manual-session-control" in rules_hit(v)


def test_rule1_close_on_a_session_the_function_was_handed_is_still_flagged(run):
    """A function that received the session as a parameter did not create it
    -- close() there ends a session its actual owner is still holding."""
    v = run(
        {
            "app/services/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "def work(session: Session):\n"
                "    session.close()\n"
            )
        }
    )
    assert "manual-session-control" in rules_hit(v)


# Rules 2, 3 and 4 stay off until configured, so the first thing a project
# turns on is the four that need no config. Adoption therefore *starts* at a
# config with no session_factories -- and rule 1 has to hold up there.
PARTIAL_CONFIG = (
    "[tool.txbound.check]\n"
    'scan_roots = ["app/services"]\n'
    'entrypoint_roots = ["app/api"]\n'
)


def test_rule1_owner_close_is_fine_before_session_factories_is_configured(run):
    """The acquittal and the conviction must not read different evidence.

    ``session: Session = SessionLocal()`` convicts through the *annotation*,
    which needs no config -- so acquitting it only when ``session_factories``
    happens to be configured flags the README's own glue for every project
    that has not reached rule 4 yet, and tells them to delete the ``close()``
    that keeps their connection pool from leaking.
    """
    v = run(
        {
            "app/api/deps.py": (
                "import txbound\n"
                "from sqlalchemy.orm import Session\n"
                "from app.db import SessionLocal\n"
                "def get_db_session():\n"
                "    session: Session = SessionLocal()\n"
                "    txbound.install_boundary_guard(session)\n"
                "    try:\n"
                "        yield session\n"
                "    finally:\n"
                "        session.close()\n"
            )
        },
        pyproject=PARTIAL_CONFIG,
    )
    assert "manual-session-control" not in rules_hit(v), [str(x) for x in v]


def test_rule1_close_on_a_handed_session_is_still_flagged_without_factories(run):
    """The loosened acquittal must not become "any close() is fine" -- a
    session that arrived as a parameter still has its owner elsewhere."""
    v = run(
        {
            "app/services/svc.py": (
                "from sqlalchemy.orm import Session\n"
                "def work(session: Session):\n"
                "    session.close()\n"
            )
        },
        pyproject=PARTIAL_CONFIG,
    )
    assert "manual-session-control" in rules_hit(v)


# --------------------------------------------------------------------------- #
# Rule 4 must recognise the session-creating idioms people actually write     #
# --------------------------------------------------------------------------- #
def test_rule4_accepts_a_guarded_with_statement(run):
    """``with SessionLocal() as session:`` is SQLAlchemy's own documented
    idiom. Flagging it tells the user to call install_boundary_guard on a
    session they guard on the very next line."""
    v = run(
        {
            "app/api/deps.py": (
                "from txbound import install_boundary_guard\n"
                "from app.db import SessionLocal\n"
                "def work():\n"
                "    with SessionLocal() as session:\n"
                "        install_boundary_guard(session)\n"
            )
        }
    )
    assert "unguarded-session" not in rules_hit(v), [str(x) for x in v]


def test_rule1_owner_close_is_fine_across_methods_of_the_same_class(run):
    """A long-lived worker holds its session on ``self`` and closes it in
    ``stop()``. That is the same ownership shape as the request glue, only
    split across two methods -- and ``@independent_transaction`` is not a
    replacement for it, so telling the user to switch is a dead end."""
    v = run(
        {
            "app/services/worker.py": (
                "from txbound import install_boundary_guard\n"
                "from app.db import SessionLocal\n"
                "class Worker:\n"
                "    def __init__(self):\n"
                "        self.session = SessionLocal()\n"
                "        install_boundary_guard(self.session)\n"
                "    def stop(self):\n"
                "        self.session.close()\n"
            )
        }
    )
    assert "manual-session-control" not in rules_hit(v), [str(x) for x in v]


def test_rule1_close_on_an_injected_self_session_is_still_flagged(run):
    """The class did not create this one -- it was handed in, and its owner
    is still holding it."""
    v = run(
        {
            "app/services/worker.py": (
                "from sqlalchemy.orm import Session\n"
                "class Worker:\n"
                "    def __init__(self, session: Session):\n"
                "        self.session = session\n"
                "    def stop(self):\n"
                "        self.session.close()\n"
            )
        }
    )
    assert "manual-session-control" in rules_hit(v), [str(x) for x in v]


# --------------------------------------------------------------------------- #
# Round 2, Finding 3 (acceptance finding 8) -- the acceptance run read       #
# "annotated receiver: close() flagged" (mini/pkg/rule1.py) against          #
# "factory-created receiver: close() not flagged" (mini/pkg/fact.py) as an   #
# inconsistency between the two ways a receiver resolves its kind.          #
#                                                                             #
# Investigated by reproducing both fixtures side by side, with and without   #
# session_factories configured (throwaway probes, not kept as tests --       #
# see the round-2 report). The actual variable between the two acceptance    #
# fixtures was never annotation-vs-factory-call; it was OWNERSHIP:           #
# rule1.py's session is a bare parameter (never created in that function),   #
# fact.py's is created by a factory call in the very function that closes   #
# it. Holding ownership constant and varying only the annotation --          #
# test_rule1_owner_close_is_fine_with_an_annotated_assignment (annotated,    #
# created here) vs test_rule4_the_documented_pattern_is_not_flagged          #
# (unannotated, created here) two sections up -- already shows both sides    #
# agree: both are silently exempted. No code change follows from this       #
# finding; the pinning test below puts that comparison in one place, with    #
# the two fixtures the acceptance report actually named, so a future        #
# change to _closes_a_session_it_created cannot quietly reintroduce the      #
# asymmetry the acceptance run believed it saw.                             #
#                                                                             #
# The report's "related and cheap" note -- unresolved-receiver not firing    #
# for close()/connect() -- was investigated too and left unchanged on       #
# purpose: UNRESOLVED_STRICT_METHODS excludes close/connect/begin with its   #
# own explicit, already-reasoned comment (files, HTTP clients, websockets    #
# and SMTP connections all have .close()), and reconciling that with the    #
# README's wording is a documentation change, out of this round's scope.    #
# --------------------------------------------------------------------------- #


def test_rule1_owner_close_agrees_between_an_annotated_and_a_bare_factory_receiver(
    run,
):
    """mini/pkg/rule1.py's shape (a session handed in as a parameter) next
    to mini/pkg/fact.py's shape (a session created by a configured factory
    in the same function) -- exactly the two fixtures the acceptance report
    named. The parameter is correctly flagged; the factory-created one is
    correctly exempt. Both read the same evidence
    (``_closes_a_session_it_created``); the difference is ownership, not a
    receiver-resolution bug.
    """
    v = run(
        {
            "app/services/handed_in.py": (
                "from sqlalchemy.ext.asyncio import AsyncSession\n"
                "async def f(session: AsyncSession) -> None:\n"
                "    await session.commit()\n"
                "    await session.rollback()\n"
                "    await session.close()\n"
            ),
            "app/services/factory_created.py": (
                "from app.db import SessionLocal\n"
                "async def f() -> None:\n"
                "    db = SessionLocal()\n"
                "    await db.commit()\n"
                "    await db.rollback()\n"
                "    await db.close()\n"
            ),
        },
        # CONFIG already sets session_factories = ["SessionLocal"] -- a
        # second key here would be a duplicate TOML key, which tomllib
        # rejects; load_settings then falls back to empty Settings and
        # every file in this project goes unscanned, silently.
    )
    handed_in = [x for x in v if x.path.endswith("handed_in.py")]
    factory_created = [x for x in v if x.path.endswith("factory_created.py")]
    # The parameter never created its session -- all three settle methods
    # are rule 1's business.
    assert {x.rule for x in handed_in} == {"manual-session-control"}
    assert len([x for x in handed_in if "close()" in x.problem]) == 1
    # The factory-created one owns its session -- commit/rollback are still
    # flagged (plus unguarded-session, unrelated to this comparison, since
    # this fixture never calls install_boundary_guard), but close() is the
    # documented, deliberate exemption.
    assert {x.rule for x in factory_created} == {
        "manual-session-control",
        "unguarded-session",
    }
    assert not [x for x in factory_created if "close()" in x.problem]


def test_rule4_still_flags_an_unguarded_with_statement(run):
    v = run(
        {
            "app/api/deps.py": (
                "from app.db import SessionLocal\n"
                "def work():\n"
                "    with SessionLocal() as session:\n"
                "        session.query(None)\n"
            )
        }
    )
    assert "unguarded-session" in rules_hit(v)


# --------------------------------------------------------------------------- #
# Configuration that covers nothing must say so, loudly                      #
# --------------------------------------------------------------------------- #
def test_config_error_when_a_scan_root_is_a_file(run):
    v = run(
        {"app/services.py": "x = 1\n"},
        pyproject=(
            "[tool.txbound.check]\n"
            'scan_roots = ["app/services.py"]\n'
        ),
    )
    assert "config-error" in rules_hit(v)


def test_config_error_when_a_scan_root_does_not_exist(run):
    v = run(
        {"app/services/svc.py": "x = 1\n"},
        pyproject=(
            "[tool.txbound.check]\n"
            'scan_roots = ["app/servcies"]\n'  # typo'd on purpose
        ),
    )
    assert "config-error" in rules_hit(v)


def test_config_error_when_a_scan_file_is_missing(run):
    v = run(
        {"app/services/svc.py": "x = 1\n"},
        pyproject=(
            "[tool.txbound.check]\n"
            'scan_roots = ["app/services"]\n'
            'scan_files = ["app/gone.py"]\n'
        ),
    )
    assert "config-error" in rules_hit(v)


def test_healthy_config_reports_no_config_error(run):
    v = run(
        {
            "app/services/svc.py": "x = 1\n",
            "app/api/routes.py": "y = 2\n",
            "app/models/order.py": MODELS_MODULE,
        }
    )
    assert "config-error" not in rules_hit(v)


# --------------------------------------------------------------------------- #
# Path scoping must be by path segment, not string prefix                    #
# --------------------------------------------------------------------------- #
def test_scan_scope_does_not_bleed_into_sibling_directories(run):
    """scan_roots = ["app"] must not cover "apps/" -- the scan-scoped rules
    (here rule 2) must not fire on a sibling directory that merely shares a
    string prefix.

    Checked with rule 2 rather than rule 7: rules 6 and 7 need no
    configuration and deliberately run over every discovered file, entrypoint
    roots included, so neither can show whether ``_in_scan_scope`` matches by
    segment. Rules 2 and 3 are the ones still narrowed to ``scan_roots``.
    """
    v = run(
        {
            "app/svc.py": "x = 1\n",
            "apps/handlers.py": (
                "from sqlalchemy.orm import Session\n"
                "def handle(session: Session):\n"
                "    session.add(object())\n"
            ),
        },
        pyproject=(
            "[tool.txbound.check]\n"
            'scan_roots = ["app"]\n'
            'entrypoint_roots = ["apps"]\n'
        ),
    )
    assert "missing-boundary" not in rules_hit(v)


def test_config_free_rules_cover_entrypoint_roots_too(run):
    """Rules 6 and 7 are documented as needing no configuration, so a project
    that configured only ``entrypoint_roots`` must still get them.

    They used to be scoped to ``scan_roots``, which meant such a project had
    both silently cover nothing while the CLI reported only rules 2/3/4 as
    skipped -- a green result over unchecked code.
    """
    v = run(
        {
            "api/handlers.py": (
                "from sqlalchemy.orm import Session\n"
                "from txbound import transactional\n"
                "@transactional\n"
                "async def handle(session: Session):\n"
                "    await httpx.post('https://example.test')\n"
                "class S:\n"
                "    def __init__(self, session: Session) -> None:\n"
                "        self.session = session\n"
                "    @transactional\n"
                "    def swallow(self) -> None:\n"
                "        try:\n"
                "            self.session.flush()\n"
                "        except Exception:\n"
                "            pass\n"
            ),
        },
        pyproject='[tool.txbound.check]\nentrypoint_roots = ["api"]\n',
    )
    assert {"external-await-in-boundary", "swallow-in-boundary"} <= rules_hit(v)


# --------------------------------------------------------------------------- #
# model_patterns must accept a single module file, and must not silently     #
# match nothing                                                              #
# --------------------------------------------------------------------------- #
MODELS_MODULE = (
    "class Order:\n"
    '    __tablename__ = "orders"\n'
)


def test_model_patterns_accepts_a_single_module_file(run):
    """A one-file app keeps its models in db.py -- a pattern pointing at
    that file must load them, not silently skip a non-directory."""
    v = run(
        {
            "app/db.py": MODELS_MODULE,
            "app/services/svc.py": (
                "from txbound import independent_transaction\n"
                "from app.db import Order\n"
                "@independent_transaction\n"
                "def f(session, *, order: Order):\n"
                "    pass\n"
            ),
        },
        pyproject=(
            "[tool.txbound.check]\n"
            'scan_roots = ["app/services"]\n'
            'model_patterns = ["app/db.py"]\n'
        ),
    )
    assert "independent-orm-param" in rules_hit(v)


def test_config_error_when_model_patterns_match_nothing(run):
    v = run(
        {"app/services/svc.py": "x = 1\n"},
        pyproject=(
            "[tool.txbound.check]\n"
            'scan_roots = ["app/services"]\n'
            'model_patterns = ["app/modles"]\n'  # typo'd on purpose
        ),
    )
    assert "config-error" in rules_hit(v)
