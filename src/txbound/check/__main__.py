"""Command line entry point: ``python -m txbound.check``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ._settings import Settings, load_settings
from .rules import RULE_SUMMARY, Violation, collect

# What each config-dependent rule needs, for the skip notice.
_RULE_REQUIREMENTS = {
    2: ("scan_roots", "functions that write must declare a boundary"),
    3: ("model_patterns", "@independent_transaction must not take ORM models"),
    4: ("session_factories", "no unguarded session-factory calls"),
}


def _report_skips(settings: Settings) -> None:
    configured = settings.configured_rules()
    missing = [n for n in sorted(_RULE_REQUIREMENTS) if n not in configured]
    if not missing:
        return
    print(
        f"{len(missing)} rule(s) skipped — not configured. "
        "These are NOT passing; they did not run.",
        file=sys.stderr,
    )
    for number in missing:
        key, what = _RULE_REQUIREMENTS[number]
        print(f"  rule {number} ({what})", file=sys.stderr)
        print(
            f"    set {key} under [tool.txbound.check] in pyproject.toml",
            file=sys.stderr,
        )
    print(file=sys.stderr)


def _nothing_to_scan(settings: Settings) -> bool:
    """Would this run walk zero files?

    Decided from the configuration rather than by counting discovered files,
    so it costs no extra filesystem walk: ``discovery_roots`` is already the
    union of both root keys, so if it and ``scan_files`` are both empty there
    is nothing to find. Roots that *are* configured but match nothing are a
    different case — :func:`~txbound.check.rules.collect` already reports each
    one as a ``config-error`` violation.
    """
    return not settings.discovery_roots and not settings.scan_files


def _report_nothing_scanned() -> None:
    """Say that no rule ran, rather than printing a pass.

    Every rule needs files to look at, and with no roots configured there are
    none — including rules 1, 5, 6 and 7, which need no *other* configuration
    and would otherwise be counted as passing by a reader who only saw rules
    2/3/4 listed as skipped. A pass here is the "green gate that checks
    nothing" this package exists to prevent, so this exits non-zero instead.
    """
    print(
        "No files were scanned — nothing was checked, and this is NOT a pass.",
        file=sys.stderr,
    )
    print(
        "  fix: set scan_roots (and entrypoint_roots, if your entrypoints "
        "live elsewhere)\n"
        "       under [tool.txbound.check] in pyproject.toml.",
        file=sys.stderr,
    )
    print(
        "  e.g. [tool.txbound.check]\n"
        '       scan_roots = ["myapp/services"]\n'
        '       entrypoint_roots = ["myapp/api"]',
        file=sys.stderr,
    )


def _report(violations: list[Violation]) -> None:
    grouped: dict[str, list[Violation]] = {}
    for v in violations:
        grouped.setdefault(v.rule, []).append(v)

    print(f"{len(violations)} transaction boundary violation(s)", file=sys.stderr)
    for rule, items in grouped.items():
        summary = RULE_SUMMARY.get(rule, "")
        head = f"[{rule}] {summary}" if summary else f"[{rule}]"
        print(f"\n{head} ({len(items)})\n", file=sys.stderr)
        for v in items:
            print(v.block(), file=sys.stderr)
    print(
        "\nBoundaries are declared by the function that does the work:\n"
        "  @transactional                  join an outer boundary, or open one\n"
        "  @transactional(read_only=True)  never commits; writes raise BoundaryError\n"
        "  @independent_transaction        always a separate session and transaction\n"
        "\nKeep external API round-trips and exception swallowing outside boundaries.",
        file=sys.stderr,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="txbound-check")
    parser.add_argument("--list", action="store_true", help="one line per violation")
    parser.add_argument("--root", type=Path, default=None, help="project root")
    args = parser.parse_args(argv)

    root = args.root or Path.cwd()
    settings = load_settings(root)

    # Checked before collect(): with no roots there is nothing to collect, and
    # reporting the empty result as a pass is the failure mode this check is
    # here to prevent. Applies to --list too — a machine-readable gate must not
    # go green on a run that scanned nothing either.
    if _nothing_to_scan(settings):
        _report_nothing_scanned()
        return 1

    violations = collect(settings)

    if args.list:
        for v in violations:
            print(v)
        # A CI job that wires --list into a gate needs a real exit code, not
        # an unconditional 0 -- otherwise the check is permanently green
        # regardless of what it finds, which is the exact "silently covers
        # nothing" failure this package exists to prevent.
        return 1 if violations else 0

    _report_skips(settings)

    if violations:
        _report(violations)
        return 1

    print("transaction boundary check passed")
    return 0


def cli() -> None:
    sys.exit(main())


if __name__ == "__main__":
    cli()
