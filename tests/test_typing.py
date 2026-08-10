"""The decorators must not erase the signatures they wrap.

This package ships ``py.typed`` and is aimed at codebases that type-check, so
a decorator returning ``Any`` would take away with one hand what the static
checker gives with the other: every decorated call would silently lose
argument checking, and the parenthesised form would be an outright
``untyped-decorator`` error under ``mypy --strict``.

Checked by running mypy over a consumer snippet rather than by asserting on
``__annotations__`` -- what matters is what a *user's* type checker concludes
at the call site, and only a type checker can answer that. Both halves are
required: the calls that should pass must produce no error, and the calls
that should fail must produce one. Asserting only the first would pass just
as well if the decorators returned ``Any`` again.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

pytest.importorskip("mypy", reason="typing contract is checked with mypy")

CONSUMER = '''
from sqlalchemy.orm import Session

from txbound import independent_transaction, transactional


class Svc:
    def __init__(self, session: Session) -> None:
        self.session = session

    @transactional
    def place(self, label: str) -> int:
        return 1

    @transactional(read_only=True)
    def count(self) -> int:
        return 0

    @independent_transaction
    def audit_method(self, session: Session, *, reason: str) -> None:
        pass

    # The parenthesised form on a *method*. Both keyword shapes are listed:
    # this combination once type-checked as an error while working perfectly at
    # runtime, because the parenthesised overload described only the plain
    # function shape (session, *, ...) and a method's leading self could not
    # match it.
    @independent_transaction(read_only=True)
    def peek_method(self, session: Session, *, key: str) -> int:
        return 0

    @independent_transaction(lock_timeout=None)
    def audit_untimed(self, session: Session, *, reason: str) -> None:
        pass


@independent_transaction
def audit(session: Session, *, reason: str) -> None:
    pass


@independent_transaction(read_only=True)
def peek(session: Session, *, key: str) -> int:
    return 0


def correct_calls(s: Svc) -> None:
    """Every line here must type-check clean."""
    n: int = s.place("a")
    m: int = s.count()
    k: int = peek(key="x")
    audit(reason="x")
    s.audit_method(reason="x")
    j: int = s.peek_method(key="x")
    s.audit_untimed(reason="x")


def wrong_calls(s: Svc) -> None:
    s.place(123)                   # want-error: str expected
    s.place("a", "b")              # want-error: too many arguments
    bad: str = s.place("a")        # want-error: returns int, not str
    audit(reason=1)                # want-error: str expected
    audit(object(), reason="x")    # want-error: the session is not passable
'''


def _run_mypy(tmp_path, text=CONSUMER):
    source = tmp_path / "consumer.py"
    source.write_text(text, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--no-incremental",
            "--cache-dir",
            str(tmp_path / ".mypy_cache"),
            str(source),
        ],
        capture_output=True,
        text=True,
    )


@pytest.fixture(scope="module")
def mypy_output(tmp_path_factory):
    return _run_mypy(tmp_path_factory.mktemp("typing"))


def _reported_lines(output: str) -> set[int]:
    lines = set()
    for entry in output.splitlines():
        parts = entry.split(":")
        if len(parts) > 2 and parts[2].strip() == "error":
            lines.add(int(parts[1]))
    return lines


def _lines_marked(marker: str, text: str = CONSUMER) -> set[int]:
    # CONSUMER (or whichever snippet is passed) opens with a newline, so its
    # first splitlines() entry is the empty line that becomes line 1 of the
    # written file -- start=1 is what lines these numbers up with the ones
    # mypy reports.
    return {
        number
        for number, line in enumerate(text.splitlines(), start=1)
        if marker in line
    }


def test_correct_calls_type_check_clean(mypy_output):
    """A decorated function keeps its signature, so calling it correctly is
    not an error -- and ``@transactional(read_only=True)`` in particular does
    not trip ``untyped-decorator``.

    Asserted over the **whole snippet**: every line except the ones marked
    ``want-error`` must be clean. Checking only a hand-picked few is what let
    ``@independent_transaction(read_only=True)`` on a method ship broken --
    the combination was simply absent from the list, and from the snippet. An
    error on a decorator application line counts too, which a call-site-only
    assertion would also have missed.
    """
    reported = _reported_lines(mypy_output.stdout)
    unexpected = reported - _lines_marked("want-error")
    assert not unexpected, (
        f"mypy reported errors on unmarked lines {sorted(unexpected)} -- a "
        f"legal way to apply or call these decorators does not type-check.\n"
        f"{mypy_output.stdout}"
    )
    assert "untyped-decorator" not in mypy_output.stdout, mypy_output.stdout


def test_wrong_calls_are_caught(mypy_output):
    """The signature is preserved *precisely*, not merely made permissive --
    a decorator returning ``Any`` would also pass the test above."""
    reported = _reported_lines(mypy_output.stdout)
    expected = _lines_marked("want-error")
    assert expected, "the consumer snippet lost its want-error markers"
    missing = expected - reported
    assert not missing, (
        f"mypy did not flag lines {sorted(missing)} -- the decorators are "
        f"erasing the signature they wrap.\n{mypy_output.stdout}"
    )


def test_the_session_parameter_is_dropped_from_the_caller_view(mypy_output):
    """``@independent_transaction`` supplies the session, so it must not be
    part of the signature callers see -- the runtime rejects a positional
    argument there, and the type must say so before it runs."""
    assert 'Argument 1 to "audit"' in mypy_output.stdout, mypy_output.stdout


# --------------------------------------------------------------------------- #
# The typing matrix -- generated, not hand-listed                             #
# --------------------------------------------------------------------------- #
# The snippet above is hand-written, so it only covers combinations someone
# thought to write down. That is how the parenthesised form on a method
# shipped broken. This generates the whole space instead: every decorator x
# call form x target shape, applied and then called. Every cell is legal
# usage, so any mypy error at all is a failure.
_FORMS_T = [
    "@transactional",
    "@transactional()",
    "@transactional(read_only=False)",
    "@transactional(read_only=True)",
]
_FORMS_I = [
    "@independent_transaction",
    "@independent_transaction()",
    "@independent_transaction(read_only=False)",
    "@independent_transaction(read_only=True)",
    "@independent_transaction(lock_timeout=None)",
    "@independent_transaction(lock_timeout='1s')",
    "@independent_transaction(read_only=True, lock_timeout=None)",
]
_SHAPES = ["func", "method", "static", "classm"]


def _matrix_source() -> str:
    parts = [
        "from sqlalchemy.orm import Session\n\n"
        "from txbound import independent_transaction, transactional\n"
    ]
    calls = []
    for kind, forms in (("t", _FORMS_T), ("i", _FORMS_I)):
        # @independent_transaction supplies the session and takes the rest by
        # keyword; @transactional leaves the signature exactly as written.
        params = "session: Session, *, tag: str" if kind == "i" else (
            "session: Session, tag: str"
        )
        for index, decorator in enumerate(forms):
            for shape in _SHAPES:
                name = f"{kind}{index}_{shape}"
                if shape == "func":
                    parts.append(
                        f"{decorator}\ndef {name}({params}) -> int:\n    return 1\n"
                    )
                    call = (
                        f"{name}(tag='x')" if kind == "i" else f"{name}(s, 'x')"
                    )
                elif shape == "method":
                    inner = (
                        f"    def run(self, {params}) -> int:\n        return 1\n"
                        if kind == "i"
                        else "    def run(self, tag: str) -> int:\n        return 1\n"
                    )
                    init = (
                        ""
                        if kind == "i"
                        else "    def __init__(self, session: Session) -> None:\n"
                        "        self.session = session\n"
                    )
                    parts.append(f"class C{name}:\n{init}    {decorator}\n{inner}")
                    call = (
                        f"C{name}().run(tag='x')"
                        if kind == "i"
                        else f"C{name}(s).run('x')"
                    )
                elif shape == "static":
                    parts.append(
                        f"class C{name}:\n    @staticmethod\n    {decorator}\n"
                        f"    def run({params}) -> int:\n        return 1\n"
                    )
                    call = (
                        f"C{name}.run(tag='x')"
                        if kind == "i"
                        else f"C{name}.run(s, 'x')"
                    )
                else:
                    parts.append(
                        f"class C{name}:\n    @classmethod\n    {decorator}\n"
                        f"    def run(cls, {params}) -> int:\n        return 1\n"
                    )
                    call = (
                        f"C{name}.run(tag='x')"
                        if kind == "i"
                        else f"C{name}.run(s, 'x')"
                    )
                calls.append(f"    r_{name}: int = {call}")
    parts.append("\ndef use(s: Session) -> None:\n" + "\n".join(calls) + "\n")
    return "\n".join(parts)


def test_every_decorator_application_type_checks(tmp_path):
    """Every legal way to apply and call these decorators must type-check.

    Generated rather than listed, so a combination cannot be missing because
    nobody thought of it -- which is precisely how
    ``@independent_transaction(read_only=True)`` on a method reached a
    release candidate working at runtime but failing ``mypy --strict``.
    """
    pytest.importorskip("mypy", reason="typing contract is checked with mypy")
    source = _matrix_source()
    result = _run_mypy(tmp_path, source)
    errors = [line for line in result.stdout.splitlines() if ": error:" in line]
    assert not errors, (
        f"{len(errors)} of {len(_SHAPES) * (len(_FORMS_T) + len(_FORMS_I))} "
        f"generated cells fail to type-check:\n" + "\n".join(errors[:25])
    )


# --------------------------------------------------------------------------- #
# txbound.asyncio — the same contract, on AsyncSession                       #
# --------------------------------------------------------------------------- #
ASYNC_CONSUMER = '''
from sqlalchemy.ext.asyncio import AsyncSession

from txbound.asyncio import independent_transaction, transactional


class Svc:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @transactional
    async def place(self, label: str) -> int:
        return 1

    @transactional(read_only=True)
    async def count(self) -> int:
        return 0

    @independent_transaction
    async def audit_method(self, session: AsyncSession, *, reason: str) -> None:
        pass

    # The parenthesised form on a *method* — the same combination CONSUMER's
    # peek_method guards above. It once type-checked as an error while working
    # perfectly at runtime, because the parenthesised overload described only
    # the plain function shape (session, *, ...) and a method's leading self
    # could not match it.
    @independent_transaction(read_only=True)
    async def peek_method(self, session: AsyncSession, *, key: str) -> int:
        return 0


@independent_transaction
async def audit(session: AsyncSession, *, reason: str) -> None:
    pass


@independent_transaction(read_only=True)
async def peek(session: AsyncSession, *, key: str) -> int:
    return 0


async def correct_calls(s: Svc) -> None:
    n: int = await s.place("a")
    m: int = await s.count()
    await audit(reason="x")
    k: int = await peek(key="x")
    await s.audit_method(reason="x")
    j: int = await s.peek_method(key="x")


async def wrong_calls(s: Svc) -> None:
    await s.place(123)                  # want-error: str expected
    bad: str = await s.place("a")       # want-error: returns int, not str
    await audit(object(), reason="x")   # want-error: the session is not passable
'''


def test_the_async_decorators_keep_the_signatures_they_wrap(tmp_path):
    """Both halves matter here for the same reason they do for the sync
    decorators: asserting only that the correct calls pass would hold just as
    well if the decorator went back to returning Any."""
    result = _run_mypy(tmp_path, ASYNC_CONSUMER)
    reported = _reported_lines(result.stdout)
    expected = _lines_marked("want-error", ASYNC_CONSUMER)
    assert reported == expected, result.stdout
