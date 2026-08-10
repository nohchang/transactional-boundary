# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project
adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.0.1] — 2026-08-10

No new features. This release is about what the package can be shown to do,
and where it stops.

### Added

- **MySQL 8 and MariaDB 11 are measured.** The savepoint, REQUIRES_NEW and
  read-only contracts run against both servers, synchronously and
  asynchronously, on every build — one suite pointed at each in turn. 8
  contracts pass synchronously — the same count as PostgreSQL's synchronous
  suite — and 8 asynchronously, on each server. The README carries a table of
  every verified combination, and every row in it is a CI step that fails the
  build if its tests skip.
- **A pinned limit, and it is worse than a first reading suggests.** On InnoDB
  a deadlock inside a joined `@transactional` destroys the SAVEPOINT before
  this package's own rollback runs, so the joined call's
  `ROLLBACK TO SAVEPOINT` is what fails — error 1305, *SAVEPOINT … does not
  exist* — and it supersedes the deadlock error the outer never sees. The
  outer's `commit()` then raises nothing at all, because no transaction
  remains to commit, and **the outer's own writes are gone too.** A caller who
  swallows the inner failure, which this package documents as supported,
  walks away believing their write committed. Not fixable in a library: the
  savepoint is gone before this package is handed control. It is now asserted
  by a test rather than only described, so it cannot change quietly.
- **psycopg3** joins the compatibility job (8 contracts passing, identical to
  psycopg2), and **Python 3.14** joins the blocking test matrix and the
  classifiers. An informational SQLAlchemy pre-release run reports on every
  build without blocking one.
- `SECURITY.md`, `CONTRIBUTING.md` and issue templates.
- A `## Stability` section stating what SemVer covers — and that the static
  checker's findings deliberately are not covered, with a changelog callout
  promised for every rule change instead. It also documents how to verify a
  release's PEP 740 provenance attestation, and `release.yml` now pins
  `attestations: true` rather than relying on the publishing action's default.

### Changed

- **The SQLAlchemy floor is unchanged at `>=2.0`, and now verified.** It had
  never been checked. It turns out to have been honest: the package needs
  nothing beyond 2.0.0. CI installs exactly 2.0.0 on Python 3.11 and runs
  everything against it, so the declaration cannot drift from the evidence
  again. Separately — and not a requirement of this package — SQLAlchemy
  below 2.0.16 emits a `DeprecationWarning` at import on Python 3.12+, which is
  fatal only under warnings-as-errors; a project running strict warnings wants
  2.0.16 or newer.
- **The comparison table is gone**, replaced by "What this does not do." The
  old table bolded this package's column alone and described a neighbour's
  behaviour as "silently lost" while claiming to rank nothing. It also went
  stale by design: a factual claim about someone else's package expires the
  moment they release. The two alternatives keep their names and links.
- The shared test models declare a VARCHAR length, which MySQL requires and
  the other engines are indifferent to. Test-only; no packaged code changed.

## [1.0.0] — 2026-08-10

The public API settles here. 1.0.0 is a stability declaration, not a rewrite.

### Added

- `txbound.asyncio` — `@transactional` and `@independent_transaction` for
  SQLAlchemy's `AsyncSession`. Same vocabulary, same guarantees: REQUIRED and
  REQUIRES_NEW mean what they meant, a joined inner boundary still runs inside
  a savepoint so a swallowed inner failure cannot ride out on the outer's
  commit, and `read_only=True` still commits nothing and rejects a write inside
  it — including a `session.add()` that never flushed. The runtime guard covers
  all four write shapes here too: it is handed the `AsyncSession` and attaches
  to the `Session` that session drives, where the ORM events actually fire,
  including the `bulk_*` shape reached through `await session.run_sync(...)`.
  The two decorators are the only duplicated names; `install_boundary_guard`,
  `mark_read_only_entrypoint` and `configure` stay at the package root and
  serve both worlds, because an `AsyncSession` and its `Session` share one
  `info` dict and therefore one boundary.
- `configure(async_session_factory=...)` — a second factory slot. Additive; the
  existing single-argument call is unchanged, and a call filling one slot
  leaves the other alone.
- An `asyncio` extra: `pip install "transactional-boundary[asyncio]"`. It adds
  SQLAlchemy's own `asyncio` extra, which is what pulls `greenlet` in.
  SQLAlchemy declares `greenlet` unconditionally only for a fixed list of
  `platform_machine` values, and `arm64` — what an Apple Silicon Mac reports —
  is not on it, so a plain install there has no `greenlet` and the first
  awaited operation inside a boundary raises about `greenlet` rather than
  anything to do with transactions. The base install is unchanged, and a
  sync-only stack still needs nothing beyond it.
- Rule 8, `unawaited-session-call` — an `AsyncSession` call whose `await` was
  forgotten. The call builds a coroutine and discards it, so no SQL is emitted,
  no event fires, the boundary commits an empty transaction and the caller sees
  success. Only static analysis can catch this: the runtime guard observes
  statements, and here there is no statement to observe. It reports a receiver
  it can show to be specifically an `AsyncSession` whose result is discarded
  inside an `async def`, and stays silent on one it cannot — a session that
  only comes from a factory call (`db = AsyncSessionLocal()`) is a real gap,
  left open rather than filled with guesses.

### Changed

- **Rule 7 is re-aimed and renamed.** `async-boundary` (a boundary on an
  `async def`) is gone; `external-await-in-boundary` judges what a boundary
  awaits instead. Some builds that were red go green. A suppression comment
  naming `async-boundary` is now reported as an unknown rule id rather than
  silently doing nothing.
- A boundary decorator on an `async def`, and an `AsyncSession` handed to a
  synchronous decorator, both still raise — with the same exception types, so
  nothing that catches them changes. The messages now point at
  `txbound.asyncio` instead of saying async is unsupported.
- The guard's blame line now survives the greenlet boundary, so an async
  violation names the coroutine that made the write instead of printing no
  location at all.
- `configure()` refuses a `scoped_session` or `async_scoped_session` at
  registration, in either slot, naming the factory to use instead. Both were
  documented as rejected and were in fact accepted, with the refusal arriving
  later and only when the session the registry handed back was detectably
  already in use.
- Every refusal raised as a boundary opens — a read-only entrypoint, leaked
  state, the wrong kind of session, a decorator on a shape whose body does not
  run — now carries `path:line (Qualname)`, and says that the location is
  where the boundary is declared rather than the call site. Guard events
  already carried a location and are unchanged.

### Fixed

- **A joined boundary on SQLite could commit through the outer's rollback.**
  pysqlite and aiosqlite do not emit `BEGIN` until they see DML, so a
  `SAVEPOINT` opened by an outer boundary that had written nothing yet landed
  outside any transaction: its `RELEASE` committed outright and the outer's
  rollback found nothing left to undo. Silent, in both halves, on the backend
  most test suites run. That join now raises `ConfigurationError` carrying the
  two event listeners that hand `BEGIN` control to the engine. It fires on
  SQLite only, for a write join only, and only when the outer has issued no
  write of its own — a single `session.add(...)` is already safe, because
  opening the savepoint flushes first and that flush starts the transaction,
  while a `SELECT` starts nothing and does not make it safe.
- `session.add(...)` followed by `session.commit()` outside a boundary now
  raises `BoundaryError` with its location and its fix, instead of
  SQLAlchemy's `IllegalStateChangeError` raised from inside the guard. The
  rejected state is genuinely discarded now, too: it used to survive on the
  session and ride out on whatever committed next.
- The static checker no longer reads an aliased import of a boundary decorator
  (`from txbound import transactional as sync_tx`) as no decorator at all.
  Rule 2 reported a false positive on such a function and rule 3 went silent
  on it — an ORM-parameter hazard hidden by an import alias. Any module that
  touches both worlds has to alias one of the two names, since `txbound` and
  `txbound.asyncio` export the same pair.
- Rule 7 no longer reports a call to a boundary declared in the scanned tree,
  so both of this README's composition examples — a joined inner service call
  and a `@staticmethod @independent_transaction` — stop being flagged as
  external round trips. The match is by callee spelling, tree-wide, and the
  accepted collision is stated in the rule's own docstring.
- Rule 2 catches a chained Core DML call (`execute(insert(...).values(...))`)
  and a literal `execute(text("INSERT ..."))`. Only the unchained `delete()`
  form was caught before, which made the gap look like policy rather than the
  inconsistency it was.
- Rule 6 exempts a swallow whose only database call is to a declared write
  boundary. Both claims its message made are false for that shape: there is no
  shared transaction to poison, and `session.begin_nested()` around a call
  that never touches `session` is a no-op.
- Rule 8's message for `flush()` no longer says the write is lost. Inside a
  boundary the row is still saved by the commit; what breaks is that call's
  own job — a generated primary key not being back in time, or a flush-time
  error surfacing at commit instead of there.

### Breaking

Changes here can fail a build, or a run, that was green on 0.2.0. Each is
described above; they are repeated here because this is the section an upgrade
gets planned from.

- **A joined write boundary on SQLite is refused unless the engine takes
  `BEGIN` control** (see *Fixed*). The refused shape used to run and silently
  lose the inner's write, so this turns a passing test red rather than leaving
  it lying. The `ConfigurationError` carries the two listeners to paste. Only
  SQLite, only a write join, and only when the outer had issued no write of
  its own before delegating — a `SELECT` first does not change that.
- **Rule 8 can turn a green build red.** It reports a real, silent write loss,
  and `# txbound: ignore[unawaited-session-call]` is the local escape if a
  finding is wrong. It is the only *new rule* here that can fail a build that
  passed on 0.2.0.
- **A `# txbound: ignore[async-boundary]` comment carried over from 0.2.0 now
  fails the build.** Rule 7's rename (see *Changed*) leaves that id naming no
  rule, and an ignore naming an unknown rule is reported as `unused-ignore` and
  exits 1 — on its own, with no other violation in the file. Delete the
  comment if it was excusing a boundary on an `async def`, since that shape is
  now supported and no longer reported at all; rename it to
  `external-await-in-boundary` if the line really does await something other
  than its own session.
- **Rules 2, 3, 6 and 7 report on code that has not changed.** Rule 2 catches
  chained Core DML and literal `text()` writes; rule 3 sees through an import
  alias and fires on an ORM parameter it used to miss; rule 6 reports a
  swallow around a *read-only* inner call, or one that also touches the
  boundary's own session; rule 7 reports an await on a
  `@transactional(read_only=True)` accessor reached through a receiver it
  cannot type, because its new exemption is harvested from write boundaries
  only. `# txbound: ignore[rule-name]` is the escape for each; an annotation
  helps only where the checker could not tell a receiver was a session, which
  is none of these four.
- **A `scoped_session` or `async_scoped_session` in `configure()` now fails at
  startup** (see *Changed*). Both READMEs have described that registration as
  rejected since 0.1.0 and it was in fact accepted, so an application built
  against the documentation is unaffected — but one built against the
  behaviour raises `ConfigurationError` at registration where it used to run.
  Keep the scoped registry in the entrypoint that hands sessions to
  `@transactional`; only `configure()` needs a factory that builds.

## [0.2.0] — 2026-08-07

### Added

- `# txbound: ignore[rule-name]` suppresses one rule on one line. Until now
  the only escape from a false positive was `exempt_roots`, which switches
  every rule off for a whole directory — silencing the rules that were right
  along with the one that was wrong, for every file added to that directory
  afterwards.

  The rule name is required: a bare `# txbound: ignore` is reported rather
  than honoured, because it would also silence rules added in later releases.
  A trailing comment covers its own line and nothing else; a comment written
  on a line of its own also covers the line below it, which is what makes a
  multi-line statement suppressible.

  An ignore that suppresses nothing is reported as `unused-ignore`, so a
  comment left behind after the code was fixed cannot leave that line
  unchecked while reading as handled. An ignore whose rule never ran over
  that file — unconfigured, outside the rule's roots, or a file that did not
  parse — is reported with that reason instead, and kept rather than deleted:
  it may be excusing a violation that reappears the moment the rule runs.

  Applied centrally, so every rule — including any added later — is
  suppressible with nothing to remember.

## [0.1.1] — 2026-08-07

### Fixed

- A boundary decorator on a plain `async def` silently discarded the write.
  Calling the function returned a coroutine, so the boundary committed an
  empty session and closed before the body ran; the body then executed
  outside any boundary, the caller received a normal-looking return value,
  and nothing raised anywhere. `@independent_transaction` was worse still —
  its separate session was closed before the body used it.

  Generator and async-generator functions were already rejected for exactly
  this reason, but a plain coroutine function reports `False` from both
  `inspect.isgeneratorfunction` and `inspect.isasyncgenfunction` and so fell
  through the check. All three are now rejected at decoration time, and the
  error says what to do instead: move the database work into a synchronous
  function and call it with `asyncio.to_thread(...)`.

  The static checker's rule 7 already flagged this shape, so a project
  running `txbound-check` was covered; the gap was at runtime.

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

[Unreleased]: https://github.com/nohchang/transactional-boundary/compare/v1.0.1...HEAD
[1.0.1]: https://github.com/nohchang/transactional-boundary/releases/tag/v1.0.1
[1.0.0]: https://github.com/nohchang/transactional-boundary/releases/tag/v1.0.0
[0.2.0]: https://github.com/nohchang/transactional-boundary/releases/tag/v0.2.0
[0.1.1]: https://github.com/nohchang/transactional-boundary/releases/tag/v0.1.1
[0.1.0]: https://github.com/nohchang/transactional-boundary/releases/tag/v0.1.0
