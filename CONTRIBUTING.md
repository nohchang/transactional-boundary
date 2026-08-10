# Contributing

## Running the tests

The full suite needs real database servers. SQLite alone passes the savepoint
contract **for the wrong reasons**, so a green run without these proves less
than it looks.

```bash
docker run -d --name tb-pg      -e POSTGRES_PASSWORD=pw                        -p 55441:5432 postgres:16
docker run -d --name tb-mysql   -e MYSQL_ROOT_PASSWORD=pw   -e MYSQL_DATABASE=txbound   -p 55442:3306 mysql:8
docker run -d --name tb-mariadb -e MARIADB_ROOT_PASSWORD=pw -e MARIADB_DATABASE=txbound -p 55443:3306 mariadb:11

pip install -e ".[dev]"

TXBOUND_POSTGRES_URL=postgresql+psycopg2://postgres:pw@localhost:55441/postgres \
TXBOUND_MYSQL_URL=mysql+pymysql://root:pw@127.0.0.1:55442/txbound \
  pytest -q
```

There is no separate variable for the async suites or for MariaDB. The async
test files derive their URL from the sync one by swapping the driver, and
MariaDB is exercised by pointing `TXBOUND_MYSQL_URL` at a MariaDB server
instead of a MySQL one — same wire protocol, same driver. Point it at port
55443 to run the same files against MariaDB:

```bash
TXBOUND_POSTGRES_URL=postgresql+psycopg2://postgres:pw@localhost:55441/postgres \
TXBOUND_MYSQL_URL=mysql+pymysql://root:pw@127.0.0.1:55443/txbound \
  pytest -q
```

Pick ports that are yours. The defaults above are deliberately unusual so they
do not collide with a database you are already running for something else.

## Before you open a pull request

```bash
ruff check .
pytest -q          # with the servers above up, so nothing skips
```

A skipped test is not a passing test. CI has a step per engine that fails the
build if that engine's tests skipped, and it will fail yours the same way —
but that guard is per-step, not blanket. CI's bare `pytest -q` step runs in
the `test` job with only PostgreSQL available and no per-engine guard, so it
stays green even if tests skip. The next step in that job—"Verify PostgreSQL
tests actually ran"—catches PostgreSQL skips. MySQL and MariaDB guards are in
the separate `compat` job, running in parallel. So do not trust a plain local
`pytest -q` either — bring the servers up as shown above and let CI's
per-engine steps (or the equivalent commands) be the thing that actually
catches a skip.

## Testing rules specific to this project

**Check what your test actually proves.** This is not a style preference; it
is the failure mode this project keeps hitting.

- A savepoint isolation test here once passed with `begin_nested()` deleted.
- An advisory lock test never contended, because connection pool reuse handed
  both sides the same backend.
- A matrix generated from `itertools.product` reported green with an axis
  emptied to zero cases.

So: **break the thing on purpose and watch your test fail.** Delete the
guard, remove the savepoint, empty the axis. If the test still passes, it is
asserting something other than what its name says, and it needs rewriting
before the feature is worth reviewing.

MySQL deserves extra suspicion here. Unlike PostgreSQL it does *not* abort the
transaction on an ordinary error, so a test written against PostgreSQL's
semantics can pass on MySQL for a reason that has nothing to do with the
contract.

## Style

- Source, docstrings, comments, error messages and commit messages are in
  English.
- Examples use `Order` and `User`.
- `ruff` settings live in `pyproject.toml`; do not add per-file ignores
  without saying why in the same commit.
- Comments explain *why*, especially where the obvious implementation was
  tried and rejected. Several comments in this codebase exist because someone
  reverted them once and broke something quietly.
