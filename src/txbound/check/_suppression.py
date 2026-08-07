"""Per-site suppression -- ``# txbound: ignore[rule-name]``.

Before this existed, the only escape from a false positive was
``exempt_roots``, which switches off every rule for a whole directory. That is
a sledgehammer: it silences the rules that were right along with the one that
was wrong, and it does so for every file added to that directory afterwards.

Three decisions shape the syntax.

**The rule name is required.** A bare ``# txbound: ignore`` would also silence
rules added in later releases -- coverage lost silently, which is the failure
mode this package exists to prevent. A bare form is therefore reported rather
than honoured.

**An ignore that never suppressed anything is reported.** Once the underlying
code is fixed, a leftover comment leaves that line permanently unchecked while
reading as handled.

**A named ignore that never reached the marker is reported too, not just
dropped.** ``ignore[a], ignore[b]`` (comma) or ``ignore[a] and ignore[b]``
reads, to a person, as two suppressions -- but only ``ignore[a]`` is glued
directly to ``txbound:``, so ``ignore[b]`` is not a suppression at all. Silent
failure there is the same danger as the bare form: a comment that looks like
it is doing something and quietly is not. It is reported through
:meth:`Suppressions.malformed` rather than added to :meth:`Suppressions.bare`,
since the fix a reader needs (rejoin it to the marker, or add a second
``txbound:``) is different from the fix a bare ignore needs (add a name).

**How far a comment reaches depends on where it sits.** A trailing comment
covers its own line and nothing else; a comment written on a line of its own
also covers the line below it. Only the second needs the extra reach, and only
the second is unambiguous about wanting it -- see :meth:`Suppressions.allows`.

A marker's territory -- how far past it text is read looking for a stray
``ignore`` -- stops where another tool's directive begins. tokenize hands back
an entire trailing comment as one token, so
``# txbound: ignore[a]  # type: ignore[arg-type]`` (a txbound suppression
sharing a line with an unrelated mypy directive) is a single piece of text to
this module, and without a boundary mypy's own ``ignore[code]`` would be
misread as a second, malformed txbound entry on every such line.

The boundary is the *shape* of a directive -- ``#`` followed by a named word
and a colon, as in ``# type:``, ``# noqa:``, ``# ruff:``, ``# pylint:`` -- and
not a bare ``#``. A bare ``#`` also appears in ordinary prose (``see issue
#1234``), and stopping there would drop a genuine malformed suppression
written after it with no signal on any channel: ``# txbound: ignore[a], see
issue #1234, ignore[b]`` would lose ``ignore[b]`` silently, which is the very
failure this module reports rather than tolerates.

Both halves of "named word and a colon" are load-bearing. The colon is what
excludes a bare ``#1234``; the *name* is what excludes ``#1234:``, since
``Fixes #123: memory leak`` is the ordinary GitHub/Jira way to write an issue
reference and a directive is never a bare number. Together they keep the mypy
case bounded while leaving prose inside the territory.

One false positive is accepted rather than chased: ``# txbound: ignore[a] --
see also ignore[b] in the docs`` is flagged malformed, because prose
mentioning a second rule name inside a suppression comment is genuinely
ambiguous, and the cost of guessing wrong is asymmetric -- flagging a comment
that meant no harm costs a reader a moment's confusion, while missing one
that meant to suppress a second rule and silently failed to costs a
regression nobody is watching for. This is a deliberate reading of that
trade-off, not an oversight.
"""

from __future__ import annotations

import io
import re
import tokenize

_MARKER = re.compile(r"txbound:")
# The run of ``ignore[name]`` forms glued to a marker (only whitespace
# between them). Matched with ``.match(text, pos)`` at each marker position
# found above, rather than ``.search`` over the whole comment -- ``.search``
# would find only the first marker, so a comment repeating ``txbound:`` for a
# second name (see the module docstring's ``and`` example) lost the second
# entry entirely. Anchoring to a specific marker position, rather than
# testing "marker present" and "ignore[...] present" as two independent facts
# about the comment, is also what keeps an unrelated ``ignore[`` elsewhere in
# the same comment (a mypy ``# type: ignore[code]`` sharing the line) from
# being mistaken for a suppression. ``\b`` keeps ``preignore[foo]`` from
# matching as ``ignore[foo]``.
#
# The name class is deliberately wider than a valid rule id. Rule ids are
# kebab-case, but ``ignore[manual_session_control]`` is the likeliest
# first-time typo -- every config key under ``[tool.txbound.check]`` is
# snake_case -- and a narrow class would not recognise it as a named form at
# all. It would fall through to the malformed branch, whose advice ("write
# each rule as its own form directly after the marker") is exactly what the
# reader already did. Recognising it here routes it to the unknown-name
# report instead, which names the ids that do exist. Validity is still
# membership in the rule table (see rules._KNOWN_RULES); this class only
# decides what is *shaped* like a name.
_NAMED_RUN = re.compile(r"txbound:\s*(?:\bignore\[\s*[A-Za-z0-9_-]+\s*\]\s*)+")
# Pulls the rule names back out of a run matched above, and -- reused below
# -- finds a named ignore left over after a run stops early. Used with
# findall rather than match since ``ignore[a] ignore[b]`` is one run with two
# names.
_NAMED = re.compile(r"\bignore\[\s*([A-Za-z0-9_-]+)\s*\]")
# ``ignore`` right after the marker, not followed by a bracket. Checked only
# when no named run was found, so ``txbound: ignore[x] ignore`` is treated as
# the named form it leads with. ``\b`` on both sides keeps ordinary words --
# ``ignored``, ``preignore`` -- from reading as the bare form.
_BARE = re.compile(r"txbound:\s*\bignore\b(?!\[)")
# ``ignore[]`` -- brackets written, no name in them. Reported as the bare
# form rather than as malformed: the reader attached it to the marker
# correctly and left out only the name, so "name the rule" is the fix they
# need, and the malformed message would tell them to do what they already did.
_EMPTY_NAME = re.compile(r"txbound:\s*\bignore\[\s*\]")
# Any whole occurrence of the word, named or bare, used only once a marker's
# territory has already failed both patterns above -- ``# txbound: TODO
# check ignore[a] later`` is neither a clean run nor a clean bare form, but
# it is clearly an attempt at one, and reporting nothing here would be the
# same silent failure this module exists to avoid.
_ANY_IGNORE = re.compile(r"\bignore\b")
# The start of some other tool's directive comment, which ends the current
# marker's territory. Deliberately narrower than a bare ``#``: what makes
# ``# type: ignore[arg-type]`` someone else's business is that it is
# *directive-shaped* -- ``#``, a **named** word, a colon -- not merely that a
# second ``#`` appeared. A ``#`` loose in prose has no colon at all, and an
# issue reference has no name: ``Fixes #123: memory leak`` is the standard
# GitHub/Jira convention, so the leading character must be a letter or an
# underscore or every colon-suffixed issue number would end the territory and
# silently swallow a malformed suppression written after it.
_DIRECTIVE = re.compile(r"#\s*[A-Za-z_][\w.-]*\s*:")


class Suppressions:
    """The ignore comments found in one module, and which ones got used."""

    def __init__(
        self,
        named: list[tuple[int, str, bool]],
        bare: list[int],
        malformed: list[int],
    ) -> None:
        # (line, rule) -> has anything consulted it yet
        self._named: dict[tuple[int, str], bool] = {}
        # The subset of the above written on a line of its own. Only those may
        # reach the line below -- see allows().
        self._own_line: set[tuple[int, str]] = set()
        for line, rule, own_line in named:
            self._named.setdefault((line, rule), False)
            if own_line:
                self._own_line.add((line, rule))
        self._bare = tuple(sorted(set(bare)))
        self._malformed = tuple(sorted(set(malformed)))

    def allows(self, line: int, rule: str) -> bool:
        """Is a ``rule`` violation reported at ``line`` suppressed?

        A comment on the reported line always counts. A comment on the line
        *directly above* counts only when it sits on a line of its own.

        That second form exists for multi-line statements: a violation is
        reported at the line the call *opens* on, and a reader looking at

        ```python
        # txbound: ignore[raw-connection]
        session.connection(
            ...
        )
        ```

        necessarily writes the comment above, because there is no natural
        trailing position. A *trailing* comment has no such need -- it plainly
        belongs to the statement it sits on, and letting it reach forward made
        one comment opt out of two lines (``a = SessionLocal()  # txbound:
        ignore[unguarded-session]`` silencing the next line's ``SessionLocal()``
        too), while marking it used so ``unused-ignore`` never fired either.

        Consulting an entry marks it used, which is what :meth:`unused` later
        reports on.
        """
        if (line, rule) in self._named:
            self._named[(line, rule)] = True
            return True
        above = (line - 1, rule)
        if above in self._own_line:
            self._named[above] = True
            return True
        return False

    def unused(self) -> list[tuple[int, str]]:
        """``(line, rule)`` for every ignore that never suppressed anything."""
        return sorted(key for key, used in self._named.items() if not used)

    def bare(self) -> tuple[int, ...]:
        """Lines carrying an ignore with no rule name."""
        return self._bare

    def malformed(self) -> tuple[int, ...]:
        """Lines carrying a named ignore that never reached the marker.

        ``# txbound: ignore[a], ignore[b]`` is the case this reports: the
        comma breaks the run, so ``ignore[b]`` never attaches to ``txbound:``
        and is not a suppression. Distinct from :meth:`bare`, whose fix is
        "add a rule name" rather than "rejoin this to the marker."
        """
        return self._malformed


def parse(source: str) -> Suppressions:
    """Collect the ignore comments in one module's source.

    Read from comment *tokens* rather than by matching raw lines. A regex over
    lines would also match the syntax inside a string literal -- a docstring
    describing the feature, or this package's own test fixtures -- and quietly
    switch a rule off.
    """
    # (line, rule, written on a line of its own). Own-line-ness is recorded
    # here, at tokenize time, because it is a fact about the physical line and
    # nothing downstream can recover it -- and allows() needs it to decide
    # whether the comment may reach the line below.
    named: list[tuple[int, str, bool]] = []
    bare: list[int] = []
    malformed: list[int] = []
    try:
        comments = [
            # Own-line when nothing but whitespace precedes it on its line;
            # indentation does not make a comment trailing.
            (token.start[0], token.string, not token.line[: token.start[1]].strip())
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT
        ]
    except (tokenize.TokenError, IndentationError, SyntaxError):
        # A file that will not tokenize is already reported as a parse error
        # by collect(). Staying silent here keeps that the single complaint,
        # rather than adding a second one about a file nobody can read yet.
        return Suppressions([], [], [])

    for line, text, own_line in comments:
        # A comment may repeat the marker (``txbound: ignore[a] --
        # txbound: ignore[b]``); each occurrence gets its own attempt at a
        # run, bounded by whichever comes first of the next marker, the next
        # directive-shaped ``#`` (see _DIRECTIVE), or the comment's end.
        positions = [m.start() for m in _MARKER.finditer(text)]
        for index, start in enumerate(positions):
            next_marker = (
                positions[index + 1] if index + 1 < len(positions) else len(text)
            )
            directive = _DIRECTIVE.search(text, start)
            next_directive = directive.start() if directive else len(text)
            end_of_territory = min(next_marker, next_directive)

            run = _NAMED_RUN.match(text, start)
            if run:
                named.extend(
                    (line, rule, own_line) for rule in _NAMED.findall(run.group(0))
                )
                # Anything after the run, up to the end of territory, that
                # still looks like a named ignore was meant to attach here
                # and did not -- a separator (a comma, "and") broke the run.
                if _NAMED.search(text, run.end(), end_of_territory):
                    malformed.append(line)
            elif _BARE.match(text, start) or _EMPTY_NAME.match(text, start):
                bare.append(line)
            elif _ANY_IGNORE.search(text, start, end_of_territory):
                # Neither a clean run nor a clean bare form, but the word is
                # in there somewhere -- an attempt that did not land, not an
                # unrelated comment that merely mentions the marker.
                malformed.append(line)
    return Suppressions(named, bare, malformed)
