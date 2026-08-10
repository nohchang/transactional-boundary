"""Whole-branch review, Critical 2 -- ``inherited_attr_kinds`` is a flat,
tree-wide merge of every class's ``attr_kinds`` (``ModuleIndex.kind_of``,
merged in ``collect()``). Two unrelated classes that happen to assign the
same bare attribute name (``self.db``) were indistinguishable to it: a real
``Session``/``Engine`` in one class made the *other* class's own,
differently-typed ``self.db`` resolve as a session/engine too, as soon as
the second class's own assignment failed to resolve to anything
(``db: MongoClient``, or any other value this checker cannot identify).

Annotating the true type did not escape it -- ``_record`` only ever writes
an ``attr_kinds`` entry when a kind resolves, so a resolved-to-nothing
annotation left no local entry to take precedence, and ``kind_of`` fell
straight through to the tree-wide map regardless of what the reader wrote.

The fix: a per-class ``attr_assigned`` set (every ``self.X`` a class
assigns, regardless of whether X's kind resolved), consulted in
``kind_of`` before falling through to ``inherited_attr_kinds`` -- a class
that assigned the attribute itself has already answered the question,
even when the answer is "unknown," and an unrelated class's answer for
the same attribute *name* elsewhere in the tree must not override that.

Both directions of both repros, plus the base-class case
``inherited_attr_kinds`` exists for -- a subclass that never assigns
``self.session`` itself, while its base does, in another module -- must
still resolve.
"""

import pytest

from txbound.check._settings import load_settings
from txbound.check.rules import collect

SCANNED = '[tool.txbound.check]\nscan_roots = ["app"]\n'


@pytest.fixture
def run(project, write):
    def _run(files, pyproject=SCANNED):
        write("pyproject.toml", pyproject)
        for rel, content in files.items():
            write(rel, content)
        return collect(load_settings(project))

    return _run


def rules_hit(v):
    return {x.rule for x in v}


def test_a_real_session_does_not_contaminate_an_unrelated_mongo_wrapper(run):
    """UserRepo.db is a real Session; MongoWrapper.db is a MongoClient
    (unresolvable) in a different module, but shares the bare attribute
    name. Before this fix, MongoWrapper.db.commit()/close() read as
    manual-session-control -- a real Session finding on a receiver that is
    not a session at all.
    """
    v = run(
        {
            "app/repo.py": (
                "from sqlalchemy.orm import Session\n"
                "class UserRepo:\n"
                "    def __init__(self, db: Session) -> None:\n"
                "        self.db = db\n"
                "    def save(self) -> None:\n"
                "        self.db.add(object())\n"
            ),
            "app/mongo.py": (
                "class MongoClient:\n"
                "    def commit(self): ...\n"
                "    def close(self): ...\n"
                "class MongoWrapper:\n"
                "    def __init__(self, db: MongoClient) -> None:\n"
                "        self.db = db\n"
                "    def flush_and_close(self) -> None:\n"
                "        self.db.commit()\n"
            ),
        }
    )
    mongo_violations = [x for x in v if x.path.endswith("mongo.py")]
    assert "manual-session-control" not in rules_hit(mongo_violations)
    # The honest answer is unresolved, not a silent pass -- rule 1 already
    # reports commit()/rollback() on a receiver it cannot identify.
    assert rules_hit(mongo_violations) == {"unresolved-receiver"}


def test_annotating_the_true_type_still_escapes_the_contamination(run):
    """The README's own upgrade prose says annotating a receiver is the
    escape when the checker mistook it for a session. Before this fix it
    was not, here: MongoClient never resolves through the ordinary
    annotation path, so no local attr_kinds entry was ever written, and
    kind_of fell straight through to the contaminated tree-wide map
    regardless of the annotation.
    """
    v = run(
        {
            "app/repo.py": (
                "from sqlalchemy.orm import Session\n"
                "class UserRepo:\n"
                "    def __init__(self, db: Session) -> None:\n"
                "        self.db = db\n"
            ),
            "app/mongo.py": (
                "class MongoClient:\n"
                "    def commit(self): ...\n"
                "class MongoWrapper:\n"
                "    def __init__(self, db: MongoClient) -> None:\n"
                "        self.db = db\n"
                "    def flush(self) -> None:\n"
                "        self.db.commit()\n"
            ),
        }
    )
    mongo_violations = [x for x in v if x.path.endswith("mongo.py")]
    assert "manual-session-control" not in rules_hit(mongo_violations)


def test_a_real_engine_does_not_contaminate_an_unrelated_mongo_wrapper(run):
    """The same contamination, for rule 5's engine-side judgement:
    Enginey.db is a real Engine; MongoWrapper2.db is a MongoClient in a
    different module, sharing the bare attribute name. Before this fix,
    MongoWrapper2.db.raw_connection() read as raw-connection -- a real
    engine finding on a receiver that is not an engine at all.
    """
    v = run(
        {
            "app/enginey.py": (
                "from sqlalchemy import Engine\n"
                "class Enginey:\n"
                "    def __init__(self, db: Engine) -> None:\n"
                "        self.db = db\n"
                "    def get_raw(self):\n"
                "        return self.db.raw_connection()\n"
            ),
            "app/mongo2.py": (
                "class MongoClient2:\n"
                "    def raw_connection(self): ...\n"
                "class MongoWrapper2:\n"
                "    def __init__(self, db: MongoClient2) -> None:\n"
                "        self.db = db\n"
                "    def get_raw(self):\n"
                "        return self.db.raw_connection()\n"
            ),
        }
    )
    mongo_violations = [x for x in v if x.path.endswith("mongo2.py")]
    assert "raw-connection" not in rules_hit(mongo_violations)
    assert rules_hit(mongo_violations) == {"unresolved-receiver"}
    # The real engine, in its own file, is unaffected -- this is not a
    # global switch that turns rule 5 off for every raw_connection() call.
    enginey_violations = [x for x in v if x.path.endswith("enginey.py")]
    assert "raw-connection" in rules_hit(enginey_violations)


def test_the_base_class_case_inherited_attr_kinds_exists_for_still_resolves(run):
    """A subclass that never assigns self.session at all, while its base
    class does, in another module -- the fix must not overcorrect into
    refusing every inherited answer. Only a class that assigns the
    attribute itself gets a local "unknown" answer; a class that never
    mentions the attribute must still fall through to the base class's.
    """
    v = run(
        {
            "app/base_repo.py": (
                "from sqlalchemy.orm import Session\n"
                "class BaseRepo:\n"
                "    def __init__(self, session: Session) -> None:\n"
                "        self.session = session\n"
            ),
            "app/sub_repo.py": (
                "from .base_repo import BaseRepo\n"
                "class SubRepo(BaseRepo):\n"
                "    def close_it(self) -> None:\n"
                "        self.session.close()\n"
            ),
        }
    )
    sub_violations = [x for x in v if x.path.endswith("sub_repo.py")]
    assert "manual-session-control" in rules_hit(sub_violations)
