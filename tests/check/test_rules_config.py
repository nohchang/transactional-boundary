import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

CONFIG = (
    "[tool.txbound.check]\n"
    'scan_roots = ["app/services"]\n'
    'entrypoint_roots = ["app/api"]\n'
    'model_patterns = ["app/models"]\n'
    'session_factories = ["SessionLocal"]\n'
    'exempt_roots = ["app/services/repo"]\n'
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


MAPPED_MODEL = 'class Order:\n    __tablename__ = "orders"\n'


def test_rule2_write_without_boundary_is_flagged(run):
    v = run({"app/services/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(session: Session):\n"
        "    session.add(object())\n"
    )})
    assert "missing-boundary" in rules_hit(v)


def test_rule2_write_with_boundary_is_clean(run):
    v = run({"app/services/svc.py": (
        "from txbound import transactional\n"
        "from sqlalchemy.orm import Session\n"
        "@transactional\n"
        "def work(session: Session):\n"
        "    session.add(object())\n"
    )})
    assert "missing-boundary" not in rules_hit(v)


def test_rule2_exempt_root_is_skipped(run):
    v = run({"app/services/repo/orders.py": (
        "from sqlalchemy.orm import Session\n"
        "def save(session: Session):\n"
        "    session.add(object())\n"
    )})
    assert "missing-boundary" not in rules_hit(v)


def test_rule2_bulk_insert_mappings_needs_a_boundary(run):
    """SESSION_WRITE_CALLS only knew bulk_save_objects; the runtime guard now
    also catches bulk_insert_mappings/bulk_update_mappings (see _guard.py),
    so the static checker must recognise the same family (handoff from the
    previous task).
    """
    v = run({"app/services/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(session: Session):\n"
        "    session.bulk_insert_mappings(object, [])\n"
    )})
    assert "missing-boundary" in rules_hit(v)


def test_rule2_bulk_update_mappings_needs_a_boundary(run):
    v = run({"app/services/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(session: Session):\n"
        "    session.bulk_update_mappings(object, [])\n"
    )})
    assert "missing-boundary" in rules_hit(v)


def test_rule2_extra_write_methods_are_detected(run):
    v = run(
        {"app/services/svc.py": (
            "def work(session):\n"
            "    build(session).update_execute(x=1)\n"
        )},
        pyproject=CONFIG + 'extra_write_methods = ["update_execute"]\n',
    )
    assert "missing-boundary" in rules_hit(v)


def test_rule2_extra_write_methods_off_by_default(run):
    v = run({"app/services/svc.py": (
        "def work(session):\n"
        "    build(session).update_execute(x=1)\n"
    )})
    assert "missing-boundary" not in rules_hit(v)


def test_rule3_orm_model_parameter_is_flagged(run):
    v = run({
        "app/models/order.py": MAPPED_MODEL,
        "app/services/svc.py": (
            "from txbound import independent_transaction\n"
            "from app.models.order import Order\n"
            "@independent_transaction\n"
            "def audit(session, *, order: Order):\n"
            "    pass\n"
        ),
    })
    assert "independent-orm-param" in rules_hit(v)


def test_rule3_scalar_parameter_is_clean(run):
    v = run({
        "app/models/order.py": MAPPED_MODEL,
        "app/services/svc.py": (
            "from txbound import independent_transaction\n"
            "@independent_transaction\n"
            "def audit(session, *, order_id: int):\n"
            "    pass\n"
        ),
    })
    assert "independent-orm-param" not in rules_hit(v)


def test_rule3_ignores_non_mapped_classes_in_model_patterns(run):
    """A models package holds more than tables — enums, mixins, DTOs, Base itself.

    Treating every class under model_patterns as a model floods the user with false
    positives on values that are perfectly fine to pass across a session
    boundary. Only a class that declares a table is a model.
    """
    v = run({
        "app/models/kinds.py": (
            "import enum\n"
            "class Status(enum.Enum):\n"
            "    OPEN = 1\n"
            "class TimestampMixin:\n"
            "    pass\n"
        ),
        "app/services/svc.py": (
            "from txbound import independent_transaction\n"
            "from app.models.kinds import Status\n"
            "@independent_transaction\n"
            "def audit(session, *, status: Status):\n"
            "    pass\n"
        ),
    })
    assert "independent-orm-param" not in rules_hit(v)


def test_rule3_recognises_table_attribute_mapping(run):
    """__table__ is as much a mapping as __tablename__ (imperative/hybrid styles)."""
    v = run({
        "app/models/order.py": "class Order:\n    __table__ = None\n",
        "app/services/svc.py": (
            "from txbound import independent_transaction\n"
            "from app.models.order import Order\n"
            "@independent_transaction\n"
            "def audit(session, *, order: Order):\n"
            "    pass\n"
        ),
    })
    assert "independent-orm-param" in rules_hit(v)


def test_rule4_unguarded_session_factory_is_flagged(run):
    v = run({"app/api/route.py": (
        "from app.db import SessionLocal\n"
        "def handler():\n"
        "    session = SessionLocal()\n"
    )})
    assert "unguarded-session" in rules_hit(v)


def test_rule4_not_flagged_without_configured_factory(run):
    v = run(
        {"app/api/route.py": (
            "from app.db import SessionLocal\n"
            "def handler():\n"
            "    session = SessionLocal()\n"
        )},
        pyproject='[tool.txbound.check]\nentrypoint_roots = ["app/api"]\n',
    )
    assert "unguarded-session" not in rules_hit(v)


def test_rule4_the_documented_pattern_is_not_flagged(run):
    """session = SessionLocal(); install_boundary_guard(session) is what the
    package's own docs teach. Flagging it makes rule 4 unusable (Critical 5).
    """
    v = run({"app/api/route.py": (
        "from txbound import install_boundary_guard\n"
        "from app.db import SessionLocal\n"
        "def get_session():\n"
        "    session = SessionLocal()\n"
        "    install_boundary_guard(session)\n"
        "    return session\n"
    )})
    assert "unguarded-session" not in rules_hit(v)


def test_rule4_guard_on_self_attribute_is_not_flagged(run):
    v = run({"app/api/route.py": (
        "from txbound import install_boundary_guard\n"
        "from app.db import SessionLocal\n"
        "class Repo:\n"
        "    def __init__(self):\n"
        "        self.session = SessionLocal()\n"
        "        install_boundary_guard(self.session)\n"
    )})
    assert "unguarded-session" not in rules_hit(v)


def test_rule4_guard_called_inline_is_not_flagged(run):
    v = run({"app/api/route.py": (
        "from txbound import install_boundary_guard\n"
        "from app.db import SessionLocal\n"
        "def get_session():\n"
        "    return install_boundary_guard(SessionLocal())\n"
    )})
    assert "unguarded-session" not in rules_hit(v)


def test_rule4_still_catches_a_session_with_no_guard_anywhere(run):
    """The permissive cases above must not swallow the real one: a session
    created and used, handed back to the caller, with no guard installed on
    it anywhere in scope.
    """
    v = run({"app/api/route.py": (
        "from app.db import SessionLocal\n"
        "def handler():\n"
        "    session = SessionLocal()\n"
        "    session.execute('select 1')\n"
        "    return session\n"
    )})
    assert "unguarded-session" in rules_hit(v)


def test_rule4_guard_in_a_different_function_does_not_count(run):
    """install_boundary_guard() called on a same-named variable in an
    unrelated function must not exempt this one -- "same scope" means the
    enclosing function, not the module.
    """
    v = run({"app/api/route.py": (
        "from txbound import install_boundary_guard\n"
        "from app.db import SessionLocal\n"
        "def other():\n"
        "    session = SessionLocal()\n"
        "    install_boundary_guard(session)\n"
        "def handler():\n"
        "    session = SessionLocal()\n"
        "    return session\n"
    )})
    assert "unguarded-session" in rules_hit(v)
