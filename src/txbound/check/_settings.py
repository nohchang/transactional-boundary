"""Reads ``[tool.txbound.check]`` from pyproject.toml.

Five of the eight rules work on any codebase. Three need to know where your
code lives, and those stay off until you say. They are reported as skipped
rather than passing — a check that silently covers nothing is worse than no
check at all.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    root: Path
    scan_roots: tuple[str, ...] = ()
    # Every root to walk for files: the configured ``scan_roots`` *and*
    # ``entrypoint_roots`` merged. Deliberately not named ``entrypoint_roots``
    # — that is the name of one of the two TOML keys feeding it, and reusing it
    # for the union made ``settings.entrypoint_roots`` read as "what the user
    # put under entrypoint_roots" when it is strictly more than that.
    discovery_roots: tuple[str, ...] = ()
    scan_files: tuple[str, ...] = ()
    model_patterns: tuple[str, ...] = ()
    session_factories: frozenset[str] = field(default_factory=frozenset)
    exempt_roots: tuple[str, ...] = ()
    extra_write_methods: frozenset[str] = field(default_factory=frozenset)
    # Receiver expressions confirmed not to be a session, with the reason
    # noted alongside each entry in pyproject.toml — this used to be a
    # frozenset hardcoded inside the installed library, which no project
    # using txbound could ever edit.
    unresolved_allowlist: frozenset[str] = field(default_factory=frozenset)

    def configured_rules(self) -> frozenset[int]:
        """Which of the config-dependent rules (2, 3, 4) can run."""
        rules = set()
        if self.scan_roots:
            rules.add(2)
        if self.model_patterns:
            rules.add(3)
        if self.session_factories:
            rules.add(4)
        return frozenset(rules)


def load_settings(root: Path) -> Settings:
    pyproject = root / "pyproject.toml"
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # tomllib.TOMLDecodeError is itself a ValueError; a pyproject.toml
        # with invalid UTF-8 raises UnicodeDecodeError, which is also a
        # ValueError. This function's contract is that it never raises, so
        # both are caught here rather than just the decode error.
        return Settings(root=root)

    section = data.get("tool", {}).get("txbound", {}).get("check", {})
    scan_roots = tuple(section.get("scan_roots", ()))
    # The config-free rules (1, 5, 6, 7, 8) cover entrypoints as well as boundary
    # code, so file discovery walks both keys; only rules 2 and 3 narrow back
    # down to ``scan_roots``.
    entrypoint_list = tuple(section.get("entrypoint_roots", ()))
    discovery = tuple(dict.fromkeys(scan_roots + entrypoint_list))

    return Settings(
        root=root,
        scan_roots=scan_roots,
        discovery_roots=discovery,
        scan_files=tuple(section.get("scan_files", ())),
        model_patterns=tuple(section.get("model_patterns", ())),
        session_factories=frozenset(section.get("session_factories", ())),
        exempt_roots=tuple(section.get("exempt_roots", ())),
        extra_write_methods=frozenset(section.get("extra_write_methods", ())),
        unresolved_allowlist=frozenset(section.get("unresolved_allowlist", ())),
    )
