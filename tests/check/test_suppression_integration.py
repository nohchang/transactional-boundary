from txbound.check._settings import load_settings
from txbound.check.rules import collect

CONFIG = '[tool.txbound.check]\nentrypoint_roots = ["app"]\n'

COMMITS = (
    "from sqlalchemy.orm import Session\n"
    "def w(session: Session):\n"
    "    session.commit()\n"
)


def rules_hit(violations):
    return {v.rule for v in violations}


def run(project, write, body, pyproject=CONFIG):
    write("pyproject.toml", pyproject)
    write("app/svc.py", body)
    return collect(load_settings(project))


def test_an_ignore_removes_that_violation(project, write):
    body = COMMITS.replace(
        "    session.commit()\n",
        "    session.commit()  # txbound: ignore[manual-session-control]\n",
    )
    assert "manual-session-control" not in rules_hit(run(project, write, body))


def test_an_ignore_for_another_rule_does_not_remove_it(project, write):
    body = COMMITS.replace(
        "    session.commit()\n",
        "    session.commit()  # txbound: ignore[raw-connection]\n",
    )
    hit = rules_hit(run(project, write, body))
    assert "manual-session-control" in hit


def test_an_ignore_that_suppressed_nothing_is_reported(project, write):
    body = "x = 1  # txbound: ignore[raw-connection]\n"
    v = run(project, write, body)
    assert "unused-ignore" in rules_hit(v)


def test_an_unknown_rule_name_is_reported(project, write):
    body = "x = 1  # txbound: ignore[no-such-rule]\n"
    v = run(project, write, body)
    unused = [x for x in v if x.rule == "unused-ignore"]
    assert unused and "no rule named" in unused[0].problem


def test_a_bare_ignore_is_reported_and_suppresses_nothing(project, write):
    body = COMMITS.replace(
        "    session.commit()\n",
        "    session.commit()  # txbound: ignore\n",
    )
    hit = rules_hit(run(project, write, body))
    assert "manual-session-control" in hit, "a bare ignore must not suppress"
    assert "unused-ignore" in hit


def test_unused_ignore_cannot_itself_be_suppressed(project, write):
    """Otherwise the report that keeps suppressions honest could be switched
    off by the same mechanism it polices."""
    body = "x = 1  # txbound: ignore[raw-connection] ignore[unused-ignore]\n"
    assert "unused-ignore" in rules_hit(run(project, write, body))


def test_a_used_ignore_is_not_reported_as_unused(project, write):
    body = COMMITS.replace(
        "    session.commit()\n",
        "    session.commit()  # txbound: ignore[manual-session-control]\n",
    )
    assert rules_hit(run(project, write, body)) == set()


def test_a_comma_separated_second_ignore_is_reported(project, write):
    body = COMMITS.replace(
        "    session.commit()\n",
        "    session.commit()  "
        "# txbound: ignore[manual-session-control], ignore[raw-connection]\n",
    )
    hit = rules_hit(run(project, write, body))
    assert "manual-session-control" not in hit, "the first form still works"
    assert "unused-ignore" in hit, "the orphaned second form must be reported"


def test_an_ignore_never_attached_to_the_marker_is_reported(project, write):
    body = "x = 1  # txbound: TODO check ignore[raw-connection] later\n"
    assert "unused-ignore" in rules_hit(run(project, write, body))


def _unused_ignore(violations):
    hits = [v for v in violations if v.rule == "unused-ignore"]
    assert hits, "expected an unused-ignore violation"
    return hits[0]


def test_a_real_suppressible_rule_that_never_fired_says_suppressed_nothing(
    project, write
):
    """Case 3 -- the name is real and suppression could have applied, it
    just never matched a violation on this line."""
    body = "x = 1  # txbound: ignore[raw-connection]\n"
    v = _unused_ignore(run(project, write, body))
    assert "suppressed nothing" in v.problem
    assert "no rule named" not in v.detail
    assert "can never be suppressed" not in v.detail


def test_an_unknown_rule_name_only_offers_suppressible_ids(project, write):
    """The 'no rule named' hint must not recommend a target that could never
    take effect -- config-error/parse-error are real rule ids but are not
    suppressible, so listing them here would send the reader chasing a typo
    fix that cannot exist."""
    body = "x = 1  # txbound: ignore[no-such-rule]\n"
    v = _unused_ignore(run(project, write, body))
    fixes_text = " ".join(v.fixes)
    assert "config-error" not in fixes_text
    assert "parse-error" not in fixes_text
    assert "unused-ignore" not in fixes_text
    assert "manual-session-control" in fixes_text


def test_ignoring_unused_ignore_itself_says_it_can_never_be_suppressed(
    project, write
):
    """Case 2 -- the name is spelled right and is a real rule id, but
    unused-ignore is the report that keeps suppressions honest, so it is
    reported as categorically unsuppressible rather than sent through the
    'check your spelling' message, which would be false: spelling was never
    the problem."""
    body = "x = 1  # txbound: ignore[unused-ignore]\n"
    v = _unused_ignore(run(project, write, body))
    assert "no rule named" not in v.detail
    assert "check the spelling" not in v.detail
    assert "can never be suppressed" in v.detail


def test_ignoring_config_error_says_it_is_not_tied_to_application_code(
    project, write
):
    """Same category as the unused-ignore case above, different reason:
    config-error/parse-error are reported against the configuration, not a
    line of application code an ignore comment could sit on."""
    body = "x = 1  # txbound: ignore[config-error]\n"
    v = _unused_ignore(run(project, write, body))
    assert "no rule named" not in v.detail
    assert "check the spelling" not in v.detail
    assert "can never be suppressed" in v.detail


def test_ignoring_parse_error_says_no_rule_ran_not_that_it_is_config(
    project, write
):
    """parse-error is unsuppressible for a different reason than
    config-error: it DOES sit on a real line of application code (a
    genuine syntax error), so the config-error rationale ("not against a
    line of application code") would be false here. The true reason is
    that the file never got parsed, so no rule ran over it at all -- there
    is no analysis for a comment to opt out of.

    Uses a body that tokenizes cleanly but fails ast.parse -- the shape
    parse-error is actually reported for -- rather than a file the
    tokenizer itself rejects. That distinction is version-sensitive:
    ``x = )`` is one such case on 3.12/3.13, but on 3.11 the tokenizer
    itself raises TokenError on it, so parse() returns empty suppressions
    (its documented behaviour for an unreadable file) and this test's
    ignore comment is never even seen, let alone reported unused. ``1 = 2``
    tokenizes cleanly and fails ast.parse the same way on 3.11, 3.12 and
    3.13, so it exercises the intended branch on every supported version.
    """
    body = "1 = 2  # txbound: ignore[parse-error]\n"
    v = _unused_ignore(run(project, write, body))
    assert "no rule named" not in v.detail
    assert "check the spelling" not in v.detail
    assert "not against a line of application code" not in v.detail
    assert "can never be suppressed" in v.detail
    assert "no rule ran over it" in v.detail
    assert "fix the syntax error" in v.detail


GUARD_CONFIG = (
    '[tool.txbound.check]\n'
    'entrypoint_roots = ["app"]\n'
    'session_factories = ["SessionLocal"]\n'
)
SCAN_CONFIG = '[tool.txbound.check]\nscan_roots = ["app"]\n'


def _located(violations):
    return [(v.line, v.rule) for v in violations]


def test_a_trailing_ignore_does_not_excuse_the_next_line(project, write):
    """The whole file used to pass: the trailing comment on the first
    SessionLocal() reached down to the second one, which carries no comment of
    its own."""
    body = (
        "def two():\n"
        "    primary = SessionLocal()  "
        "# txbound: ignore[unguarded-session] -- guarded by caller\n"
        "    replica = SessionLocal()\n"
    )
    v = run(project, write, body, GUARD_CONFIG)
    assert (3, "unguarded-session") in _located(v)
    assert (2, "unguarded-session") not in _located(v), "the comment still works"
    assert "unused-ignore" not in rules_hit(v)


def test_a_stale_trailing_ignore_is_reported_and_excuses_nothing(project, write):
    """Both halves of the same defect: the commit() below went unreported, and
    the stale comment was marked used, so unused-ignore did not fire either."""
    body = (
        "from sqlalchemy.orm import Session\n"
        "def w(session: Session):\n"
        "    total = 0  # txbound: ignore[manual-session-control]\n"
        "    session.commit()\n"
    )
    v = run(project, write, body)
    assert (4, "manual-session-control") in _located(v)
    stale = _unused_ignore(v)
    assert stale.line == 3
    assert "suppressed nothing" in stale.problem


def test_a_snake_case_rule_name_is_reported_as_an_unknown_name(project, write):
    """It used to hit the malformed branch, whose fix line reads "write each
    rule as its own form directly after the marker" -- which is exactly what
    the reader did."""
    body = "x = 1  # txbound: ignore[manual_session_control]\n"
    v = _unused_ignore(run(project, write, body))
    assert "no rule named 'manual_session_control'" in v.problem
    assert "not attached to a" not in v.detail
    assert "manual-session-control" in " ".join(v.fixes)


def test_a_capitalised_rule_name_is_reported_as_an_unknown_name(project, write):
    body = "x = 1  # txbound: ignore[Manual-Session-Control]\n"
    v = _unused_ignore(run(project, write, body))
    assert "no rule named 'Manual-Session-Control'" in v.problem
    assert "not attached to a" not in v.detail


def test_empty_brackets_are_reported_as_naming_no_rule(project, write):
    body = "x = 1  # txbound: ignore[]\n"
    v = _unused_ignore(run(project, write, body))
    assert "names no rule" in v.problem
    assert "not attached to a" not in v.detail


def test_an_ignore_in_an_unparseable_file_is_not_told_to_delete_itself(
    project, write
):
    """No rule ran over the file, so the comment suppressed nothing for a
    reason that has nothing to do with the comment. Following "delete it" and
    then fixing the syntax error resurrects the violation it excused -- and it
    contradicts the parse-error branch's own rationale."""
    body = (
        "from sqlalchemy.orm import Session\n"
        "def w(session: Session):\n"
        "    session.commit()  # txbound: ignore[manual-session-control]\n"
        "    1 = 2\n"
    )
    v = run(project, write, body)
    assert "parse-error" in rules_hit(v)
    stale = _unused_ignore(v)
    assert "could not be parsed" in stale.problem
    assert "no rule ran over it" in stale.problem
    assert "delete it" not in stale.detail
    assert "keep this comment" in stale.detail


def test_an_ignore_for_a_rule_outside_its_scope_is_not_told_to_delete_itself(
    project, write
):
    """Rule 2 never runs over an entrypoint-only file, so the line is
    unchecked because the rule is off -- not because the comment is dead."""
    body = (
        "from sqlalchemy.orm import Session\n"
        "def w(session: Session):\n"
        "    session.add(object())  # txbound: ignore[missing-boundary]\n"
    )
    v = _unused_ignore(run(project, write, body))
    assert "never ran over this file" in v.problem
    assert "delete it" not in v.detail
    assert "keep the comment" in v.detail


def test_an_ignore_for_an_unconfigured_rule_is_not_told_to_delete_itself(
    project, write
):
    """Same rationale reached the other way: the file is in scope, but rule 4
    is unconfigured, so it did not run -- the CLI already says such rules are
    "NOT passing; they did not run"."""
    body = "x = 1  # txbound: ignore[unguarded-session]\n"
    v = _unused_ignore(run(project, write, body, SCAN_CONFIG))
    assert "never ran over this file" in v.problem
    assert "delete it" not in v.detail


def test_a_stale_ignore_for_a_rule_that_did_run_still_says_delete_it(
    project, write
):
    """The counterpart the two tests above must not have broken: when the
    named rule really did run over the file and reported nothing on that line,
    the comment is dead and deleting it is the right advice."""
    body = "x = 1  # txbound: ignore[raw-connection]\n"
    v = _unused_ignore(run(project, write, body))
    assert "this ignore[raw-connection] suppressed nothing." == v.problem
    assert "delete it" in v.detail
