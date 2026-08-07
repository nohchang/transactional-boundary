from txbound.check._suppression import parse


def test_a_named_ignore_suppresses_that_rule_on_that_line():
    s = parse("session.commit()  # txbound: ignore[manual-session-control]\n")
    assert s.allows(1, "manual-session-control")


def test_it_does_not_suppress_a_different_rule():
    s = parse("session.commit()  # txbound: ignore[manual-session-control]\n")
    assert not s.allows(1, "raw-connection")


def test_it_does_not_suppress_a_different_line():
    s = parse("x = 1\nsession.commit()  # txbound: ignore[manual-session-control]\n")
    assert not s.allows(5, "manual-session-control")


def test_a_comment_on_the_line_above_also_suppresses():
    """A violation is reported at the line a call opens on, which for a
    multi-line call is rarely where a reader would put the comment."""
    source = (
        "# txbound: ignore[raw-connection]\n"
        "session.connection(\n"
        ")\n"
    )
    assert parse(source).allows(2, "raw-connection")


def test_a_trailing_comment_does_not_reach_the_line_below():
    """A trailing comment plainly belongs to the statement it sits on. Letting
    it reach forward let one comment opt out of two lines -- and marked it
    used, so unused-ignore never caught it either. Only an own-line comment
    needs the extra reach, because a multi-line statement leaves nowhere else
    to write it."""
    source = (
        "primary = SessionLocal()  # txbound: ignore[unguarded-session]\n"
        "replica = SessionLocal()\n"
    )
    s = parse(source)
    assert not s.allows(2, "unguarded-session")
    assert s.allows(1, "unguarded-session")


def test_a_trailing_comment_reaching_forward_leaves_it_reported_as_unused():
    """The other half of the same defect: the stale comment was marked used by
    the line below, so it escaped the unused-ignore report as well."""
    s = parse(
        "total = 0  # txbound: ignore[manual-session-control]\n"
        "session.commit()\n"
    )
    assert not s.allows(2, "manual-session-control")
    assert s.unused() == [(1, "manual-session-control")]


def test_an_indented_own_line_comment_still_reaches_the_line_below():
    """Own-line means nothing but whitespace precedes it -- indentation does
    not make a comment trailing, and almost every real one is indented."""
    source = (
        "def f(session):\n"
        "    # txbound: ignore[raw-connection]\n"
        "    session.connection(\n"
        "    )\n"
    )
    assert parse(source).allows(3, "raw-connection")


def test_a_snake_case_rule_name_is_read_as_a_named_ignore():
    """Every config key under [tool.txbound.check] is snake_case while rule
    ids are kebab-case, so snake_case is the likeliest first-time typo. It
    must reach the unknown-name report, which names the real ids -- not the
    malformed report, whose advice the reader already followed."""
    s = parse("x = 1  # txbound: ignore[manual_session_control]\n")
    assert s.unused() == [(1, "manual_session_control")]
    assert s.malformed() == ()
    assert s.bare() == ()


def test_a_capitalised_rule_name_is_read_as_a_named_ignore():
    """Same defect, different miswriting of a real id."""
    s = parse("x = 1  # txbound: ignore[Manual-Session-Control]\n")
    assert s.unused() == [(1, "Manual-Session-Control")]
    assert s.malformed() == ()


def test_empty_brackets_are_read_as_a_bare_ignore():
    """``ignore[]`` is attached to the marker correctly and only left the name
    out, so "name the rule" is the fix -- the malformed message would tell the
    reader to attach it to the marker, which is what they did."""
    s = parse("x = 1  # txbound: ignore[]\n")
    assert s.bare() == (1,)
    assert s.malformed() == ()
    assert s.unused() == []


def test_text_inside_a_string_is_not_a_suppression():
    """Parsed from comment tokens, not by matching raw lines -- otherwise a
    docstring or a test fixture mentioning the syntax would silently disable
    a rule."""
    s = parse('MESSAGE = "# txbound: ignore[manual-session-control]"\n')
    assert not s.allows(1, "manual-session-control")


def test_a_bare_ignore_is_recorded_rather_than_honoured():
    """Without a rule name it would also silence rules added later."""
    s = parse("session.commit()  # txbound: ignore\n")
    assert not s.allows(1, "manual-session-control")
    assert s.bare() == (1,)


def test_an_ignore_that_never_matched_is_reported_as_unused():
    s = parse("x = 1  # txbound: ignore[raw-connection]\n")
    assert s.unused() == [(1, "raw-connection")]


def test_an_ignore_that_matched_is_not_reported_as_unused():
    s = parse("x = 1  # txbound: ignore[raw-connection]\n")
    s.allows(1, "raw-connection")
    assert s.unused() == []


def test_two_rules_on_one_line_are_both_honoured():
    s = parse(
        "session.connection()  "
        "# txbound: ignore[raw-connection] ignore[manual-session-control]\n"
    )
    assert s.allows(1, "raw-connection")
    assert s.allows(1, "manual-session-control")


def test_a_file_that_does_not_tokenize_yields_no_suppressions():
    """collect() already reports the file as a parse error; this must not add
    a second, confusing complaint about it."""
    s = parse("def broken(  \n")
    assert s.unused() == []
    assert s.bare() == ()


def test_a_mypy_ignore_sharing_the_line_is_not_a_suppression():
    """``# type: ignore[code]`` is mypy's own syntax and may share a trailing
    comment with an unrelated mention of ``txbound:``. The two must not be
    stitched together into a suppression just because both appear in the same
    comment -- a mypy error code can collide with a txbound rule name, and
    that must not silently switch the rule off."""
    s = parse(
        "y = 2  # type: ignore[arg-type] -- txbound: doc note, not a suppression\n"
    )
    assert s.unused() == []


def test_an_ignore_before_the_marker_does_not_count():
    """The rule name must follow ``txbound:``, not merely share a comment
    with it -- otherwise an unrelated ``ignore[...]`` earlier in the same
    comment would be mistaken for a suppression."""
    s = parse(
        "x = 1  # see ignore[raw-connection] notes; unrelated txbound: mention here\n"
    )
    assert not s.allows(1, "raw-connection")


def test_ignore_as_a_word_prefix_does_not_match():
    """``preignore[foo]`` contains the substring ``ignore[foo]`` but is not
    the suppression syntax -- a word boundary is required before ``ignore``."""
    s = parse("y = 2  # txbound: preignore[foo] setup\n")
    assert s.unused() == []


def test_the_word_ignored_in_prose_is_not_a_bare_ignore():
    """An ordinary sentence that happens to contain ``ignored`` must not be
    mistaken for the bare-ignore form -- a word boundary is required after
    ``ignore`` too."""
    s = parse("x = 1  # txbound: this legacy config format is largely ignored now\n")
    assert s.bare() == ()


def test_a_comma_separated_second_ignore_is_reported_malformed():
    """``ignore[a], ignore[b]`` reads, to a person, as two suppressions, but
    the comma breaks the run glued to ``txbound:`` -- only ``ignore[a]``
    attaches to the marker. The second name must not be silently dropped: it
    is neither honoured nor reported as unused, so it is surfaced as
    malformed instead."""
    s = parse(
        "x = 1  # txbound: ignore[raw-connection], ignore[manual-session-control]\n"
    )
    assert not s.allows(1, "manual-session-control")
    assert s.unused() == [(1, "raw-connection")]
    assert s.bare() == ()
    assert s.malformed() == (1,)


def test_an_and_separated_second_ignore_is_reported_malformed():
    """Same failure as the comma case, spelled with ``and`` instead."""
    s = parse(
        "x = 1  # txbound: ignore[raw-connection] and "
        "ignore[manual-session-control]\n"
    )
    assert not s.allows(1, "manual-session-control")
    assert s.unused() == [(1, "raw-connection")]
    assert s.bare() == ()
    assert s.malformed() == (1,)


def test_a_second_marker_reattaches_a_second_ignore_cleanly():
    """Repeating the marker, rather than separating with a comma or ``and``,
    is a second well-formed suppression -- not malformed. Each ``txbound:``
    occurrence gets its own attempt at a run."""
    s = parse(
        "x = 1  # txbound: ignore[raw-connection] -- "
        "txbound: ignore[manual-session-control]\n"
    )
    assert s.allows(1, "raw-connection")
    assert s.allows(1, "manual-session-control")
    assert s.malformed() == ()


def test_a_mypy_ignore_sharing_the_comment_is_not_malformed():
    """tokenize hands back an entire trailing comment as one token, so a
    txbound suppression sharing a line with an unrelated mypy ``# type:
    ignore[code]`` directive is a single piece of text to this module. The
    second ``#`` must end the first marker's territory, or mypy's own
    ignore[code] reads as an orphaned second name and the combination becomes
    impossible to write without a spurious malformed report."""
    s = parse("x = 1  # txbound: ignore[raw-connection]  # type: ignore[arg-type]\n")
    assert s.allows(1, "raw-connection")
    assert s.malformed() == ()


def test_a_todo_style_mention_of_ignore_is_reported_malformed():
    """A marker whose territory contains the word ``ignore`` but produces
    neither a clean run nor a clean bare form is still a written attempt at
    a suppression, not unrelated prose -- reporting nothing here would be
    the same silent failure as the comma/``and`` cases."""
    s = parse("x = 1  # txbound: TODO check ignore[raw-connection] later\n")
    assert not s.allows(1, "raw-connection")
    assert s.unused() == []
    assert s.bare() == ()
    assert s.malformed() == (1,)


def test_ignore_before_the_marker_still_does_not_count_as_malformed():
    """Re-verifies the closed mypy-before-marker finding under the new
    malformed-detection pass: a marker's territory starts at the marker, so
    text before it is never scanned and never flagged."""
    s = parse("y = 2  # type: ignore[arg-type] -- txbound: doc note\n")
    assert s.unused() == []
    assert s.malformed() == ()


def test_ignore_before_a_later_marker_still_does_not_count_as_malformed():
    """Re-verifies the closed pre-marker finding: an ignore[...] earlier in
    the comment than the marker is outside the marker's territory."""
    s = parse("x = 1  # see ignore[raw-connection]; txbound: mention\n")
    assert not s.allows(1, "raw-connection")
    assert s.malformed() == ()


def test_ignored_in_prose_still_does_not_count_as_malformed():
    """Re-verifies the closed word-boundary finding: ``ignored`` fails
    ``\\bignore\\b`` just as it failed the bare-ignore pattern."""
    s = parse("x = 1  # txbound: this is largely ignored now\n")
    assert s.bare() == ()
    assert s.malformed() == ()


def test_prose_naming_a_second_rule_is_a_documented_false_positive():
    """Accepted trade-off, pinned rather than left to drift: prose inside a
    suppression comment that happens to name a second rule is flagged
    malformed even though it may only be a comment for a human reader. The
    first, well-formed ignore still works -- only the ambiguous trailing
    mention is flagged."""
    s = parse(
        "x = 1  # txbound: ignore[a] -- see also ignore[b] in the docs\n"
    )
    assert s.allows(1, "a")
    assert s.malformed() == (1,)


def test_an_issue_reference_does_not_end_the_territory():
    """A ``#`` in prose is not another tool's directive. Ending the territory
    at any literal ``#`` made ``ignore[b]`` here vanish on every channel --
    not honoured, not unused, not bare, not malformed -- which is the silent
    failure the malformed signal exists to prevent. Only a directive-shaped
    ``#word:`` ends the territory, and ``#1234`` is not one."""
    s = parse("x = 1  # txbound: ignore[a], see issue #1234, ignore[b]\n")
    assert not s.allows(1, "b")
    assert s.unused() == [(1, "a")]
    assert s.bare() == ()
    assert s.malformed() == (1,)


def test_an_issue_reference_before_an_unattached_ignore_still_reports():
    """Same boundary defect reached through the other malformed branch: a
    marker with no clean run at all, whose only ``ignore`` sits after a ``#``
    in prose. It must still be reported, exactly as it is without the ``#``."""
    s = parse("x = 1  # txbound: TODO see #1234 ignore[a] later\n")
    assert not s.allows(1, "a")
    assert s.unused() == []
    assert s.bare() == ()
    assert s.malformed() == (1,)


def test_a_colon_suffixed_issue_reference_does_not_end_the_territory():
    """``Fixes #123: memory leak`` is the ordinary GitHub/Jira way to write an
    issue reference, and it is colon-suffixed. Requiring only ``#word:`` was
    not enough, because digits are word characters -- a directive is never a
    bare number, so the name must start with a letter or an underscore, or
    this sentence truncates the territory and swallows ``ignore[b]``."""
    s = parse(
        "x = 1  # txbound: ignore[a], see issue #1234: title of the bug, "
        "ignore[b]\n"
    )
    assert not s.allows(1, "b")
    assert s.unused() == [(1, "a")]
    assert s.bare() == ()
    assert s.malformed() == (1,)


def test_a_noqa_directive_sharing_the_comment_still_ends_the_territory():
    """The narrowed boundary must still bound the case it was introduced for.
    ``# noqa:`` is directive-shaped, so ruff's own codes are out of bounds and
    the txbound suppression next to them is not reported as malformed."""
    s = parse("x = 1  # txbound: ignore[a]  # noqa: E501 ignore[b]\n")
    assert s.allows(1, "a")
    assert s.malformed() == ()
