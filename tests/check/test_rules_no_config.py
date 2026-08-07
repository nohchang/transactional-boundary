import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

ENTRYPOINTS_ONLY = '[tool.txbound.check]\nentrypoint_roots = ["app"]\n'
SCANNED = '[tool.txbound.check]\nscan_roots = ["app"]\n'


@pytest.fixture
def run(project, write):
    """Write a throwaway project and collect its violations."""

    def _run(files, pyproject=ENTRYPOINTS_ONLY):
        write("pyproject.toml", pyproject)
        for rel, content in files.items():
            write(rel, content)
        return collect(load_settings(project))

    return _run


def rules_hit(violations):
    return {v.rule for v in violations}


def test_rule1_direct_commit_is_flagged(run):
    v = run({"app/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(session: Session):\n"
        "    session.commit()\n"
    )})
    assert "manual-session-control" in rules_hit(v)


def test_rule1_ignores_non_session_receivers(run):
    v = run({"app/svc.py": (
        "def work(db_client):\n"
        "    db_client.close()\n"
    )})
    assert "manual-session-control" not in rules_hit(v)


def test_rule1_catches_short_names_via_annotation(run):
    """Name-based matching would miss `s.commit()`. Annotation-based must not."""
    v = run({"app/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(s: Session):\n"
        "    s.commit()\n"
    )})
    assert "manual-session-control" in rules_hit(v)


def test_rule1_requests_session_is_not_a_db_session(run):
    """requests.Session shares the class name with SQLAlchemy's Session but
    is not one -- session.close() on it is not a boundary violation (Minor
    12).
    """
    v = run({"app/svc.py": (
        "import requests\n"
        "def fetch(session: requests.Session, url: str):\n"
        "    try:\n"
        "        return session.get(url).text\n"
        "    finally:\n"
        "        session.close()\n"
    )})
    assert "manual-session-control" not in rules_hit(v)


def test_rule1_unresolved_receiver_honours_settings_allowlist(run):
    """UNRESOLVED_ALLOWLIST used to be a frozenset hardcoded inside the
    installed library -- no project could edit it (Important 10). It now
    comes from settings.
    """
    v = run(
        {"app/svc.py": (
            "def work(conn):\n"
            "    conn.commit()\n"
        )},
        pyproject=ENTRYPOINTS_ONLY + 'unresolved_allowlist = ["conn"]\n',
    )
    assert "unresolved-receiver" not in rules_hit(v)


def test_rule1_unresolved_receiver_flagged_without_allowlist_entry(run):
    v = run({"app/svc.py": (
        "def work(conn):\n"
        "    conn.commit()\n"
    )})
    assert "unresolved-receiver" in rules_hit(v)


def test_exempt_roots_suppresses_rule1_too(run):
    """exempt_roots used to be consulted only by rule 2 -- rules 1, 5, 6, 7
    had no suppression mechanism at all (Important 11). A path listed in
    exempt_roots is now out of scope for every rule.
    """
    v = run(
        {"vendor/legacy.py": (
            "from sqlalchemy.orm import Session\n"
            "def work(session: Session):\n"
            "    session.commit()\n"
        )},
        pyproject=(
            '[tool.txbound.check]\nentrypoint_roots = ["vendor"]\n'
            'exempt_roots = ["vendor"]\n'
        ),
    )
    assert v == []


def test_rule6_independent_transaction_read_only_is_not_a_write_boundary(run):
    """@independent_transaction(read_only=True) cannot write -- swallowing an
    exception inside it is not this rule's concern (Minor 14). Only the
    transactional decorator honoured read_only before this fix.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import independent_transaction\n"
            "from sqlalchemy.orm import Session\n"
            "@independent_transaction(read_only=True)\n"
            "def audit(session: Session):\n"
            "    try:\n"
            "        session.execute('select 1')\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_independent_transaction_write_is_still_flagged(run):
    """The fix for the above must not blind rule 6 to a genuine write
    boundary -- @independent_transaction with no read_only=True still
    commits, so swallowing inside it is still wrong.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import independent_transaction\n"
            "from sqlalchemy.orm import Session\n"
            "@independent_transaction\n"
            "def audit(session: Session):\n"
            "    try:\n"
            "        session.execute('select 1')\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule5_session_connection_is_flagged(run):
    v = run({"app/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(session: Session):\n"
        "    session.connection().execute('x')\n"
    )})
    assert "raw-connection" in rules_hit(v)


def test_rule5_engine_connect_is_flagged(run):
    v = run({"app/svc.py": (
        "from sqlalchemy import create_engine\n"
        "engine = create_engine('sqlite://')\n"
        "def work():\n"
        "    engine.connect()\n"
    )})
    assert "raw-connection" in rules_hit(v)


def test_rule6_broad_except_inside_boundary_is_flagged(run):
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        session.add(1)\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_savepoint_is_the_documented_exception(run):
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    with session.begin_nested():\n"
            "        try:\n"
            "            session.add(1)\n"
            "        except Exception:\n"
            "            pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_narrow_except_is_not_flagged(run):
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        session.add(1)\n"
            "    except KeyError:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule7_async_boundary_is_flagged(run):
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "@transactional\n"
            "async def work(session):\n"
            "    pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "async-boundary" in rules_hit(v)


def test_syntax_error_is_reported_not_swallowed(run):
    v = run({"app/svc.py": "def broken(\n"})
    assert "parse-error" in rules_hit(v)


def test_clean_module_produces_no_violations(run):
    v = run({"app/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def read(session: Session):\n"
        "    return session.query(int).count()\n"
    )})
    assert v == []


def test_violation_block_has_location_problem_and_fix(run):
    v = run({"app/svc.py": (
        "from sqlalchemy.orm import Session\n"
        "def work(session: Session):\n"
        "    session.commit()\n"
    )})
    block = v[0].block()
    assert "app/svc.py:3" in block
    assert "fix:" in block
