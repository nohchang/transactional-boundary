# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0] — 2026-08-07

First public release.

### Added

- `@transactional` — REQUIRED propagation. Joins an enclosing boundary when
  one exists, and a joined inner call runs inside a savepoint so a swallowed
  inner failure cannot ride out on the outer's commit. The session is taken
  from `self.session` or from the positional arguments, searched left to
  right, so a `classmethod` (whose leading positional is `cls`) works the
  same as a plain function or an instance method.
- `@independent_transaction` — REQUIRES_NEW propagation. Always a separate
  session and transaction, with an enforced `(session, *, ...)` signature so
  a caller has no way to share a session in. `lock_timeout` (default `"3s"`,
  PostgreSQL only) bounds lock waits; `lock_timeout=None` turns it off for
  paths that are supposed to wait.
- `read_only=True` on both decorators — commits nothing, and a write inside
  raises `BoundaryError`. A `session.add()` that never flushed is caught at
  the end of the boundary instead of vanishing on the rollback.
- `install_boundary_guard(session)` — a runtime guard that raises
  `BoundaryError` on any write outside a declared boundary, covering ORM
  flushes, Core DML, textual DML and the legacy `bulk_*` methods. The
  rejected state is disposed of so it cannot be committed later by an
  unrelated boundary.
- `mark_read_only_entrypoint(session)` — lets an entrypoint (an HTTP
  GET/HEAD/OPTIONS request, a report-only worker) declare that nothing will
  be committed through this session, so a write boundary cannot open on it.
- `configure(session_factory=...)` — registers the factory
  `@independent_transaction` opens sessions with. A `scoped_session` is
  rejected with `ConfigurationError`, since it would silently defeat
  REQUIRES_NEW by handing back the caller's own session. An engine whose pool
  shares one connection (`SingletonThreadPool`, which is what `sqlite://`
  uses, or `StaticPool`) is rejected the same way: the session would be new
  but land on the caller's connection, so its commit would carry the caller's
  uncommitted work with it and the caller's rollback would find nothing left
  to undo.
- `txbound-check` / `python -m txbound.check` — a static checker with seven
  rules covering what the runtime guard structurally cannot see, configured
  through `[tool.txbound.check]` in `pyproject.toml`. The three rules that
  need to know where your code lives are reported as *skipped* until
  configured, never as passing. A run that walks zero files reports that
  nothing was checked and exits 1 rather than printing a pass, so an
  unconfigured checker cannot become a permanently green CI gate.

### Notes

- Synchronous `Session` only. An `AsyncSession` is rejected with a clear
  error rather than committing nothing behind an unawaited coroutine; async
  support is planned for a following release.
- Decorating a generator function raises at import time — the boundary would
  close before the body ever ran.

[Unreleased]: https://github.com/nohchang/transactional-boundary/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/nohchang/transactional-boundary/releases/tag/v0.1.0
