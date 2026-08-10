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


# --------------------------------------------------------------------------- #
# Round 6 -- _uses_savepoint / _savepoint_guarded_tries matched ast.With     #
# only, never ast.AsyncWith. AsyncSession.begin_nested() is an async        #
# context manager, so `async with` is not an alternative spelling in the    #
# async world -- it is the only one. Both READMEs document the savepoint    #
# exemption and rule 6's own fix line tells the reader to add one; missing  #
# async with made that documented escape a dead end for every async caller. #
#                                                                             #
# Cells for both nestings (try-wraps-with, with-wraps-try) in both          #
# spellings (sync, async). The sync with-wraps-try cell is pinned above     #
# already (test_rule6_savepoint_is_the_documented_exception); the other     #
# three are new here.                                                       #
# --------------------------------------------------------------------------- #


def test_rule6_sync_try_wraps_savepoint_is_exempt(run):
    """Nesting (1): the try wraps the with -- begin_nested()'s __exit__
    rolls the savepoint back before control reaches except, so this is the
    normal retry-loop shape. Not pinned anywhere before this round.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        with session.begin_nested():\n"
            "            session.add(1)\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_async_try_wraps_savepoint_is_exempt(run):
    """The async spelling of nesting (1) -- `async with`, the only way to
    write AsyncSession.begin_nested().
    """
    v = run(
        {"app/svc.py": (
            "from txbound.asyncio import transactional\n"
            "from sqlalchemy.ext.asyncio import AsyncSession\n"
            "@transactional\n"
            "async def work(session: AsyncSession):\n"
            "    try:\n"
            "        async with session.begin_nested():\n"
            "            session.add(1)\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_async_savepoint_wraps_try_is_exempt(run):
    """The async spelling of nesting (2) -- the try is caught inside the
    savepoint block.
    """
    v = run(
        {"app/svc.py": (
            "from txbound.asyncio import transactional\n"
            "from sqlalchemy.ext.asyncio import AsyncSession\n"
            "@transactional\n"
            "async def work(session: AsyncSession):\n"
            "    async with session.begin_nested():\n"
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


# --------------------------------------------------------------------------- #
# Round 2, Finding 4 (acceptance finding 9) -- rule 6's message asserts the  #
# swallowed exception "comes back as PendingRollbackError" and suggests a    #
# savepoint. Both are false when the swallowed call is                       #
# @independent_transaction: it runs on its own session and connection, so a  #
# failure inside it never touches the boundary's own transaction, and        #
# session.begin_nested() around a call that never uses `session` is a       #
# no-op. The right answer for that shape is silence, not a reworded         #
# finding -- there is no version of the warning that is true here.          #
#                                                                             #
# Round 3, Finding (Important 2) -- the same two false claims turned out to  #
# be JUST as false for a joined inner @transactional call. Round 2's own    #
# test here asserted the opposite (`swallow-in-boundary` in rules_hit),      #
# copying the acceptance report's claim that this shape was "already        #
# exempted" without verifying the mechanism. It was not: the report's own   #
# fixture used a narrow `except GiftUnavailable`, which `_is_broad_handler`  #
# already ignores for reasons that have nothing to do with savepoints.      #
# Widen that one except clause to `Exception` (or `SQLAlchemyError`/        #
# `IntegrityError`/`OperationalError` -- precisely what someone catching a   #
# failing inner service reaches for) and it fired, on the README's own      #
# *Composing services* pattern, before this fix. A real runtime check       #
# confirmed the mechanism: the outer boundary commits normally and only the #
# inner's own write rolls back to the savepoint the decorator already       #
# opened -- no PendingRollbackError, the same outcome REQUIRES_NEW gives an  #
# independent transaction, by a different mechanism (savepoint vs. a        #
# separate connection). Both decorators now share one exemption.            #
#                                                                             #
# Negative space:                                                           #
#   * a try swallowing ONLY an independent-transaction call must go silent  #
#   * a try swallowing ONLY a joined inner @transactional call, with a      #
#     BROAD except, must now ALSO go silent -- the fix                     #
#   * a try swallowing a joined inner call with a NARROW except (the        #
#     README's own domain-specific exception) must stay silent for the      #
#     reason it always was -- _is_broad_handler, unrelated to this fix --   #
#     pinned so nobody mistakes the new exemption for the reason           #
#   * a try that swallows EITHER kind of boundary call AND ALSO writes to   #
#     the boundary's own session in the same block must stay flagged --     #
#     the own-session write is the real hazard, independent of what else    #
#     the block happens to call                                             #
# --------------------------------------------------------------------------- #


def test_rule6_independent_transaction_swallow_is_not_flagged(run):
    v = run(
        {"app/svc.py": (
            "from txbound import independent_transaction, transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@independent_transaction\n"
            "def record_failure(session: Session, *, label: str) -> None:\n"
            "    session.add(label)\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        record_failure(session=session, label='x')\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_joined_inner_swallow_with_a_broad_except_is_not_flagged(run):
    """The fix: a try whose only DB call is a joined inner @transactional
    call, caught with a broad except, must go silent -- the decorator's own
    savepoint already protects the caller's transaction, the same outcome
    the independent-transaction exemption relies on, by a different
    mechanism.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@transactional\n"
            "def inner(session: Session) -> None:\n"
            "    session.add('x')\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        inner(session)\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_joined_inner_swallow_with_a_narrow_except_stays_silent_as_before(run):
    """The README's own shape -- a domain-specific exception, not a broad
    one. This must be silent for the reason it always was
    (`_is_broad_handler` never treats `GiftUnavailable`-style narrow
    exceptions as a swallow at all), not because of the new exemption --
    pinned so a future change to the exemption cannot be credited for
    behaviour it does not produce.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "class GiftUnavailable(Exception):\n"
            "    pass\n"
            "@transactional\n"
            "def inner(session: Session) -> None:\n"
            "    session.add('x')\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        inner(session)\n"
            "    except GiftUnavailable:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_independent_transaction_swallow_with_an_own_session_write_stays_flagged(
    run,
):
    """The exemption is scoped to a try whose only DB call is a declared
    boundary -- adding a direct write to the boundary's own session in the
    same block brings back the real hazard rule 6 exists to catch, and
    must not be waved through just because an independent transaction is
    also called nearby.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import independent_transaction, transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@independent_transaction\n"
            "def record_failure(session: Session, *, label: str) -> None:\n"
            "    session.add(label)\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        session.add('leak')\n"
            "        record_failure(session=session, label='x')\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_joined_inner_swallow_with_an_own_session_write_stays_flagged(run):
    """Same scoping, for the joined-inner shape this round adds: a direct
    write to the boundary's own session in the same try keeps the ordinary
    finding, regardless of the joined inner call sitting next to it.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "@transactional\n"
            "def inner(session: Session) -> None:\n"
            "    session.add('x')\n"
            "@transactional\n"
            "def work(session: Session):\n"
            "    try:\n"
            "        session.add('leak')\n"
            "        inner(session)\n"
            "    except Exception:\n"
            "        pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


# --------------------------------------------------------------------------- #
# Round 4 -- the round-3 widening (any boundary decorator, not narrowed to   #
# writes) introduced two new coverage losses of its own, both silencing the  #
# README's own hazard shapes.                                               #
#                                                                             #
# The exemption's premise, stated once so every piece of the mechanism can   #
# be checked against it: a try's protected block is safe to swallow with a  #
# broad except only when every failure it could raise is isolated from the   #
# boundary's own transaction -- true for a call to a declared write         #
# boundary (savepoint, or a separate connection), false the moment the      #
# block also calls the boundary's OWN session directly, in any way, because #
# that call runs outside any savepoint and its failure IS the boundary's    #
# own failure.                                                              #
#                                                                             #
#   Important 1 -- the own-session guard matched only a write               #
#   (SESSION_WRITE_CALLS / Core-DML execute), so self.session.flush() or    #
#   self.session.execute(select(...)) sitting next to a joined inner call   #
#   broke the premise without the guard noticing -- neither is savepoint-   #
#   protected, and rule 6's message is literally true for both. Fixed by    #
#   widening the guard to any call on the boundary's own session.           #
#                                                                             #
#   Important 2 -- the harvest was not gated on write boundaries, so a      #
#   read-only accessor's spelling (get/list/fetch) could make an unrelated  #
#   external call (self.client.get(...)) with NO boundary call in the try   #
#   at all read as "safe to swallow" by spelling accident alone. Fixed by   #
#   gating the harvest on _is_write_boundary, mirroring rule 7's own gate.  #
#                                                                             #
# Negative space, both directions:                                          #
#   * a joined inner call plus the outer's OWN flush/select -- must fire    #
#     (k_own_flush, l_own_select)                                          #
#   * a read-only-boundary spelling collision plus the outer's own flush -- #
#     must fire (both fixes independently catch this; o_collision_plus_     #
#     flush)                                                               #
#   * a read-only-boundary spelling collision ALONE, no session touch at   #
#     all -- must fire (Important 2 specifically; nothing here needs       #
#     Important 1's flush fix, since there is no flush to catch)          #
#   * a non-colliding external call plus the outer's own flush -- must     #
#     fire, unaffected control (n_http_post)                              #
#   * a write boundary alone (no own-session touch) -- must stay silent,   #
#     the exemption's actual target, unaffected by either fix              #
#   * a read-only boundary alone (no own-session touch) -- now fires,      #
#     the accepted cost of Important 2's gate, pinned so it is a decision  #
#     rather than an accident                                              #
# --------------------------------------------------------------------------- #

SWALLOW_COMPOSE = (
    "from txbound import transactional\n"
    "from sqlalchemy import select\n"
    "from sqlalchemy.orm import Session\n"
    "@transactional\n"
    "def inner_write(session: Session, label: str) -> None:\n"
    "    session.add(label)\n"
    "class Svc:\n"
    "    def __init__(self, session: Session, client) -> None:\n"
    "        self.session = session\n"
    "        self.client = client\n"
    "{body}"
)


def test_rule6_joined_inner_swallow_with_an_own_flush_stays_flagged(run):
    """k_own_flush -- a joined inner call plus the outer's own flush() in
    the same try. The flush runs on the boundary's own session, outside
    any savepoint -- a failure there is exactly rule 6's own hazard, and
    the old write-only guard missed it entirely because flush() is not a
    write call.
    """
    v = run(
        {"app/svc.py": SWALLOW_COMPOSE.format(
            body=(
                "    @transactional\n"
                "    def k_own_flush(self, label):\n"
                "        try:\n"
                "            inner_write(self.session, label)\n"
                "            self.session.flush()\n"
                "        except Exception:\n"
                "            pass\n"
            )
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_joined_inner_swallow_with_an_own_select_stays_flagged(run):
    """l_own_select -- the read half of the same premise: session.execute
    (select(...)) can fail (a bad query, a lost connection) just as surely
    as a write, and is not savepoint-protected either.
    """
    v = run(
        {"app/svc.py": SWALLOW_COMPOSE.format(
            body=(
                "    @transactional\n"
                "    def l_own_select(self, label):\n"
                "        try:\n"
                "            inner_write(self.session, label)\n"
                "            self.session.execute(select(1))\n"
                "        except Exception:\n"
                "            pass\n"
            )
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_read_only_collision_plus_own_flush_stays_flagged(run):
    """o_collision_plus_flush -- an HTTP call whose spelling collides with
    an unrelated read-only boundary elsewhere, plus the outer's own
    flush(). No boundary is actually called in this try at all; either
    fix on its own is enough to catch it (Important 1 via the flush,
    Important 2 via the ungated-harvest collision), and both are applied.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "class ReadRepo:\n"
            "    def __init__(self, session: Session) -> None:\n"
            "        self.session = session\n"
            "    @transactional(read_only=True)\n"
            "    def get(self, item_id: int):\n"
            "        return self.session.get(object, item_id)\n"
            "class Svc:\n"
            "    def __init__(self, session: Session, client) -> None:\n"
            "        self.session = session\n"
            "        self.client = client\n"
            "    @transactional\n"
            "    def o_collision_plus_flush(self, label):\n"
            "        try:\n"
            "            self.client.get('https://example.test')\n"
            "            self.session.flush()\n"
            "        except Exception:\n"
            "            pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_read_only_collision_alone_stays_flagged(run):
    """The collision-without-flush shape Important 1 does not reach on its
    own: nothing in this try touches the boundary's own session at all --
    only an HTTP call whose spelling collides with an unrelated read-only
    `get` boundary. With the harvest gated on write boundaries (Important
    2), `get` never enters swallow_safe_names, so this stays the ordinary
    finding -- there is no boundary call here, and nothing is savepoint-
    protected.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "class ReadRepo:\n"
            "    def __init__(self, session: Session) -> None:\n"
            "        self.session = session\n"
            "    @transactional(read_only=True)\n"
            "    def get(self, item_id: int):\n"
            "        return self.session.get(object, item_id)\n"
            "class Svc:\n"
            "    def __init__(self, session: Session, client) -> None:\n"
            "        self.session = session\n"
            "        self.client = client\n"
            "    @transactional\n"
            "    def p_collision_alone(self, label):\n"
            "        try:\n"
            "            self.client.get('https://example.test')\n"
            "        except Exception:\n"
            "            pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_non_colliding_external_call_plus_own_flush_stays_flagged(run):
    """n_http_post -- the control: a non-colliding external call
    (`.post`, not `.get`) next to the outer's own flush(). Must fire
    exactly like the collision case above -- confirms the rule does not
    depend on which spelling the external call happens to use.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "class Svc:\n"
            "    def __init__(self, session: Session, client) -> None:\n"
            "        self.session = session\n"
            "        self.client = client\n"
            "    @transactional\n"
            "    def n_http_post(self, label):\n"
            "        try:\n"
            "            self.client.post('https://example.test')\n"
            "            self.session.flush()\n"
            "        except Exception:\n"
            "            pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule6_write_boundary_still_widens_the_swallow_exemption(run):
    """The gate must not remove the exemption's actual target: a write
    boundary swallowed alone, with nothing else touching the boundary's
    own session, still goes silent -- mirrors rule 7's own
    `test_a_write_boundary_still_widens_the_tree_wide_exemption`.
    """
    v = run(
        {"app/svc.py": SWALLOW_COMPOSE.format(
            body=(
                "    @transactional\n"
                "    def q_write_alone(self, label):\n"
                "        try:\n"
                "            inner_write(self.session, label)\n"
                "        except Exception:\n"
                "            pass\n"
            )
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" not in rules_hit(v)


def test_rule6_read_only_boundary_does_not_widen_the_swallow_exemption(run):
    """The accepted cost of gating: a read-only joined inner call,
    swallowed alone with nothing else touching the session, now keeps the
    ordinary finding -- pinned so this narrowing is a decision, not an
    accident that silently reverses the next time someone touches this
    code. Mirrors rule 7's own
    `test_a_read_only_boundary_does_not_widen_the_tree_wide_exemption`.
    """
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "from sqlalchemy.orm import Session\n"
            "class Inner:\n"
            "    @transactional(read_only=True)\n"
            "    def get(self, session: Session, label: str):\n"
            "        return session.execute(None)\n"
            "class Svc:\n"
            "    def __init__(self, session: Session, inner: Inner) -> None:\n"
            "        self.session = session\n"
            "        self.inner = inner\n"
            "    @transactional\n"
            "    def r_readonly_alone(self, label):\n"
            "        try:\n"
            "            self.inner.get(self.session, label)\n"
            "        except Exception:\n"
            "            pass\n"
        )},
        pyproject=SCANNED,
    )
    assert "swallow-in-boundary" in rules_hit(v)


def test_rule7_external_await_in_boundary_is_flagged(run):
    v = run(
        {"app/svc.py": (
            "from txbound import transactional\n"
            "@transactional\n"
            "async def work(session):\n"
            "    await httpx.post('https://example.test')\n"
        )},
        pyproject=SCANNED,
    )
    assert "external-await-in-boundary" in rules_hit(v)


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
