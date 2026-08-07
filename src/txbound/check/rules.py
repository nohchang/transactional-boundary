"""Static rules for the transaction-boundary convention that no config buys.

The runtime guard in :mod:`txbound._guard` hangs off session events. Code that
bypasses the session and grabs a connection directly never trips it -- that
blind spot, plus a couple of conventions no runtime check can see, is what
this module covers. Four rules need to know nothing about where an
application's code lives:

1. do not call a session's commit/rollback/close directly -- the boundary
   decorator decides when to settle, at the end of the function it wraps.
5. do not bypass the session to grab a connection directly
   (``session.connection()``, ``engine.connect()``) -- the runtime guard is
   wired to session events and never sees a connection acquired this way.
6. do not swallow a DB exception inside a write boundary -- a failed
   transaction cannot be committed; swallowing it just delays the failure
   until commit time, where it resurfaces as ``PendingRollbackError``.
7. do not put a boundary on ``async def`` -- awaiting inside a boundary holds
   a connection for the duration of whatever is being awaited, which is
   usually an external round trip that belongs outside the boundary.

The other three rules -- a write with no declared boundary, an ORM object
passed across an independent transaction, and a session created with no guard
installed -- need to know where the application's code lives, and live behind
:class:`txbound.check._settings.Settings`.

Two principles carry the design.

**A receiver is judged by type and origin, never by name.** Whether ``x`` in
``x.commit()`` is a session cannot be decided by whether "db" or "session"
appears in the identifier -- that is wrong in both directions. It flags
``self.db_client.close()`` and misses ``s.commit()``. Judgement comes from
three sources instead: a parameter or variable's type **annotation**, a call
to a known session/engine **factory**, and a ``self`` attribute that one of
those was assigned to. The last source is gathered across every file this
run scans, not just the one currently being checked -- a base class living in
another module may be what assigns ``self.session``.

**An unresolvable receiver is reported, not passed.** Letting an unknown
receiver through means a new idiom quietly escapes the check forever. Coming
down on the side of reporting flips the failure mode from a silent miss to a
false positive -- a false positive costs one type annotation and CI says so
immediately.
"""

from __future__ import annotations

import ast
from pathlib import Path

from ._settings import Settings
from ._suppression import Suppressions
from ._suppression import parse as parse_suppressions

SESSION = "session"
ENGINE = "engine"

# Direct calls that settle a transaction. The boundary decorator is the only
# thing that should call these.
SESSION_SETTLE_METHODS = frozenset({"commit", "rollback", "close"})
# Writes seen as ORM calls -- the receiver must resolve to a session, so a
# plain collection's ``.add()`` is not mistaken for one. The three
# ``bulk_*`` methods bypass the ORM flush the runtime guard is wired to (see
# ``_guard._attach_bulk_write_guard``), so a write made through one of them
# with no boundary is a real miss, not just an inconsistency to flag.
SESSION_WRITE_CALLS = frozenset(
    {
        "add",
        "add_all",
        "delete",
        "merge",
        "bulk_save_objects",
        "bulk_insert_mappings",
        "bulk_update_mappings",
    }
)
# SQLAlchemy Core DML passed through ``session.execute(...)``. The receiver
# must still resolve to a session; the argument must be a call to one of
# these constructs.
CORE_DML_CONSTRUCTS = frozenset({"insert", "update", "delete"})
# Grabbing a connection this way bypasses the session, so it never touches
# the session events the runtime guard is wired to.
SESSION_CONNECTION_METHODS = frozenset({"connection", "get_bind", "raw_connection"})
ENGINE_CONNECTION_METHODS = frozenset({"connect", "begin", "raw_connection"})

# Whether a receiver is a session or engine is judged by type and assignment
# origin, never by name -- name-substring matching is wrong in both
# directions. It flags ``self.db_client.close()`` as a session and misses
# ``s.commit()``.
SESSION_ANNOTATIONS = frozenset({"Session"})
ENGINE_ANNOTATIONS = frozenset({"Engine", "AsyncEngine"})
ENGINE_FACTORIES = frozenset({"create_engine", "create_async_engine"})

# ``Session`` is not unique to SQLAlchemy -- ``requests.Session``,
# ``boto3.Session`` and friends share the name and are not database
# sessions. Matching on the last name component alone would flag
# ``requests.Session().close()`` as a database session settling its own
# transaction. This only helps when the annotation is qualified
# (``requests.Session``); an unqualified ``Session`` imported from one of
# these modules is indistinguishable from SQLAlchemy's at the AST level and
# is a known limitation, not something this list fixes.
NON_DB_SESSION_MODULES = frozenset({"requests", "boto3", "botocore", "aiohttp"})

BOUNDARY_DECORATORS = frozenset({"transactional", "independent_transaction"})

# Exceptions broad enough to swallow a DB failure. A narrow exception (e.g.
# ``except KeyError``) cannot catch a flush failure, so it is not this rule's
# concern -- narrowing this list further would flood real code with false
# positives, and widening it would miss real flush failures.
BROAD_EXCEPTION_NAMES = frozenset(
    {
        "Exception",
        "BaseException",
        "SQLAlchemyError",
        "DBAPIError",
        "IntegrityError",
        "OperationalError",
        "DataError",
        "InternalError",
        "InvalidRequestError",
        "StatementError",
    }
)

# Methods that only ever exist on a session, used to decide when an
# unresolved receiver is worth reporting. ``close``/``connect``/``begin`` are
# common on files, HTTP clients, websockets and SMTP connections too, so
# flagging those on an unresolved receiver would cost more false positives
# than it is worth. ``commit``/``rollback``/``connection``/``get_bind``/
# ``raw_connection`` are DB-specific vocabulary. The connection-acquiring
# ones in particular are the one path the runtime guard cannot see, so static
# analysis is the last line of defence -- letting an unresolved receiver pass
# here leaves no other way to catch it.
UNRESOLVED_STRICT_METHODS = frozenset(
    {"commit", "rollback", "connection", "get_bind", "raw_connection"}
)

# Label for the "what to do" line, and the indent that keeps continuation
# lines aligned under it.
FIX_LABEL = "fix: "
FIX_INDENT = " " * len(FIX_LABEL)

# One-line summary per rule, printed once above each group of violations
# instead of repeating the explanation for every hit.
RULE_SUMMARY: dict[str, str] = {
    "manual-session-control": "the function decides commit timing itself",
    "missing-boundary": "a function that writes has no boundary declared",
    "independent-orm-param": "a separate-session function takes an ORM object",
    "unguarded-session": "creates a session with no guard installed",
    "raw-connection": "bypasses the session to grab a connection",
    "swallow-in-boundary": "swallows a DB exception inside a boundary",
    "async-boundary": "an async function carries a boundary",
    "unresolved-receiver": "cannot determine whether this receiver is a session",
    "parse-error": "the file could not be parsed",
    "config-error": "the configuration points at nothing",
    "unused-ignore": "an ignore comment that suppresses nothing",
}

# Every rule id a suppression comment may name. Derived from RULE_SUMMARY so a
# rule added later is spellable in an ignore without a second list to update.
_KNOWN_RULES = frozenset(RULE_SUMMARY) - {"unused-ignore"}

# Suppression does not apply to these. ``unused-ignore`` is excluded so the
# report that keeps suppressions honest cannot be switched off by the very
# mechanism it polices; the other two are not tied to a line of application
# code that a comment could sit on.
_UNSUPPRESSABLE = frozenset({"unused-ignore", "config-error", "parse-error"})

# Rule ids a suppression comment can actually have take effect. Used for the
# "valid ids" hint on an unknown-name report, so that hint does not recommend
# ``config-error``/``parse-error`` as suppression targets -- naming either one
# would still do nothing, for the same reason _UNSUPPRESSABLE excludes them.
_SUPPRESSIBLE_RULES = _KNOWN_RULES - _UNSUPPRESSABLE

# The rule ids that run over every parsed file, needing no configuration --
# rules 1, 5, 6 and 7. ``unresolved-receiver`` is reported by rules 1 and 5,
# so it runs whenever they do. Used to build the per-file record of which
# rules actually ran, which _apply_suppressions needs in order to tell a
# stale ignore from one whose rule was simply switched off here.
_CONFIG_FREE_RULE_IDS = frozenset(
    {
        "manual-session-control",
        "raw-connection",
        "unresolved-receiver",
        "swallow-in-boundary",
        "async-boundary",
    }
)


class Violation:
    """One violation. ``problem`` (what is wrong) and ``fixes`` (what to do)
    are kept apart rather than joined into one line -- when the line wraps in
    a terminal, joining them blurs where the location ends and the fix begins.
    """

    def __init__(
        self, path: str, line: int, rule: str, problem: str, *fixes: str
    ) -> None:
        self.path = path
        self.line = line
        self.rule = rule
        self.problem = problem
        self.fixes = fixes

    @property
    def detail(self) -> str:
        """Problem and fixes joined onto one line."""
        return " ".join((self.problem, *self.fixes))

    def __str__(self) -> str:
        return f"{self.path}:{self.line}  [{self.rule}] {self.detail}"

    def block(self) -> str:
        """The human-readable form -- location / problem / how to fix it."""
        lines = [f"  {self.path}:{self.line}", f"    {self.problem}"]
        for i, fix in enumerate(self.fixes):
            lines.append(f"    {FIX_LABEL if i == 0 else FIX_INDENT}{fix}")
        return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Receiver resolution -- by annotation and assignment origin, never by name  #
#
# Rules 1 and 5 need to know whether ``x`` in ``x.commit()`` is a session.
# Judging that from whether some word appears in the name is wrong in both
# directions:
#
#   false positive: ``self.db_client.close()``, ``redis_db.close()`` -- CI breaks
#   false negative: ``s.commit()``, ``conn.close()``  -- the check passes silently
#
# Instead three sources are consulted. (1) a parameter or variable's type
# **annotation** (``Session``). (2) a call to a known session/engine
# **factory** (``create_engine()``, or a name from
# ``settings.session_factories``). (3) a ``self`` attribute that (1) or (2)
# was assigned to.
#
# (3) is gathered across every file this run scans, because of inheritance --
# a base class's ``__init__`` may assign ``self.session`` while a subclass
# using it lives in a different module. So the set of "attribute names that
# hold a session" is not a hand-maintained convention -- it is derived from
# the annotations and factory calls actually present in the code.
# --------------------------------------------------------------------------- #
class FunctionInfo:
    """One function, and the names inside it that hold a session or engine."""

    def __init__(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        qualname: str,
        class_qualname: str | None,
    ) -> None:
        self.node = node
        self.qualname = qualname
        self.class_qualname = class_qualname
        self.kinds: dict[str, str] = {}


def _annotation_root_name(node: ast.expr) -> str | None:
    """Pull one representative name out of ``Model | None`` / ``list[Model]``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _annotation_root_name(node.slice) or _annotation_root_name(node.value)
    if isinstance(node, ast.BinOp):
        return _annotation_root_name(node.left) or _annotation_root_name(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip("\"'").split("|")[0].strip() or None
    return None


def _annotation_qualifier(node: ast.expr) -> str | None:
    """The leading module name in a dotted annotation, e.g. ``requests`` in
    ``requests.Session``. ``None`` for a bare name -- there is nothing to
    disambiguate an unqualified ``Session`` with.
    """
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id
    if isinstance(node, ast.Subscript):
        return _annotation_qualifier(node.slice) or _annotation_qualifier(node.value)
    if isinstance(node, ast.BinOp):
        return _annotation_qualifier(node.left) or _annotation_qualifier(node.right)
    return None


def _kind_from_annotation(node: ast.expr | None) -> str | None:
    if node is None:
        return None
    name = _annotation_root_name(node)
    if name in SESSION_ANNOTATIONS:
        if _annotation_qualifier(node) in NON_DB_SESSION_MODULES:
            return None
        return SESSION
    if name in ENGINE_ANNOTATIONS:
        return ENGINE
    return None


def _kind_from_call(node: ast.Call, session_factories: frozenset[str]) -> str | None:
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    if name in session_factories:
        return SESSION
    if name in ENGINE_FACTORIES:
        return ENGINE
    return None


class ModuleIndex:
    """A module's functions, and which names in each hold a session or engine."""

    def __init__(
        self, tree: ast.Module, session_factories: frozenset[str] = frozenset()
    ) -> None:
        self.functions: list[FunctionInfo] = []
        self.module_kinds: dict[str, str] = {}
        self.attr_kinds: dict[str, dict[str, str]] = {}
        # Self-attributes assigned a session/engine in *other* modules, e.g. a
        # base class's __init__. Empty until collect() merges every scanned
        # module's attr_kinds together and hands the result back here --
        # until then, a self-attribute this module doesn't itself assign
        # resolves to "unknown" rather than guessing.
        self.inherited_attr_kinds: dict[str, str] = {}
        # class qualname -> self-attributes this class assigns the result of a
        # *call* to (``self.session = SessionLocal()``). That is what makes a
        # class the owner of its own session, and it is why closing it in
        # another method of the same class is not rule 1's business.
        self.attr_created: dict[str, set[str]] = {}
        self._session_factories = session_factories
        self._owner: dict[int, FunctionInfo] = {}
        self._collect(tree.body, class_qualname=None, prefix="")
        self._link_owners()

    # -- collection -----------------------------------------------------------
    def _collect(
        self, body: list[ast.stmt], class_qualname: str | None, prefix: str
    ) -> None:
        for stmt in body:
            if isinstance(stmt, ast.ClassDef):
                qual = f"{prefix}{stmt.name}"
                self.attr_kinds.setdefault(qual, {})
                self._collect(stmt.body, qual, f"{qual}.")
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn = FunctionInfo(stmt, f"{prefix}{stmt.name}", class_qualname)
                self.functions.append(fn)
                self._fill_params(fn)
                self._fill_assignments(fn)
                self._collect(stmt.body, class_qualname, f"{prefix}{stmt.name}.")
            elif class_qualname is not None:
                self._fill_class_attr(stmt, class_qualname)
            else:
                self._fill_module_level(stmt)

    def _fill_params(self, fn: FunctionInfo) -> None:
        args = fn.node.args
        for param in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            kind = _kind_from_annotation(param.annotation)
            if kind:
                fn.kinds[param.arg] = kind

    def _fill_assignments(self, fn: FunctionInfo) -> None:
        for node in ast.walk(fn.node):
            if isinstance(node, ast.AnnAssign):
                kind = _kind_from_annotation(node.annotation) or self._value_kind(
                    node.value, fn
                )
                self._record(fn, node.target, kind)
                self._record_creation(fn, node.target, node.value)
            elif isinstance(node, ast.Assign):
                kind = self._value_kind(node.value, fn)
                for target in node.targets:
                    self._record(fn, target, kind)
                    self._record_creation(fn, target, node.value)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is None:
                        continue
                    self._record(
                        fn,
                        item.optional_vars,
                        self._value_kind(item.context_expr, fn),
                    )
                    self._record_creation(fn, item.optional_vars, item.context_expr)

    def _record_creation(
        self, fn: FunctionInfo, target: ast.expr, value: ast.expr | None
    ) -> None:
        """Note ``self.X = <some call>`` as this class creating its own X.

        Only a call counts. ``self.session = session`` takes delivery of one
        somebody else made and still holds -- the distinction rule 1 needs in
        order to tell a worker closing its own session from a service closing
        the caller's.
        """
        if not isinstance(value, ast.Call) or not fn.class_qualname:
            return
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
        ):
            self.attr_created.setdefault(fn.class_qualname, set()).add(target.attr)

    def _fill_class_attr(self, stmt: ast.stmt, class_qualname: str) -> None:
        """A class-body annotation, e.g. ``session: Session``."""
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            kind = _kind_from_annotation(stmt.annotation)
            if kind:
                self.attr_kinds.setdefault(class_qualname, {})[stmt.target.id] = kind

    def _fill_module_level(self, stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            kind = (
                _kind_from_annotation(stmt.annotation)
                if isinstance(stmt, ast.AnnAssign)
                else None
            ) or self._value_kind(stmt.value, None)
            if not kind:
                return
            for target in targets:
                if isinstance(target, ast.Name):
                    self.module_kinds[target.id] = kind

    def _record(self, fn: FunctionInfo, target: ast.expr, kind: str | None) -> None:
        if kind is None:
            return
        if isinstance(target, ast.Name):
            fn.kinds[target.id] = kind
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and fn.class_qualname
        ):
            self.attr_kinds.setdefault(fn.class_qualname, {})[target.attr] = kind

    def _value_kind(
        self, value: ast.expr | None, fn: FunctionInfo | None
    ) -> str | None:
        if value is None:
            return None
        if isinstance(value, ast.Call):
            return _kind_from_call(value, self._session_factories)
        return self.kind_of(value, fn)

    def _link_owners(self) -> None:
        """Map every node to the innermost function that wraps it.

        ``self.functions`` lists an outer function before the ones nested in
        it, so overwriting in that order lets a nested function win.
        """
        for fn in self.functions:
            for node in ast.walk(fn.node):
                self._owner[id(node)] = fn

    # -- lookup -----------------------------------------------------------
    def owner_of(self, node: ast.AST) -> FunctionInfo | None:
        return self._owner.get(id(node))

    def kind_of(self, expr: ast.expr, fn: FunctionInfo | None) -> str | None:
        """Is this expression a session, an engine, or unknown."""
        if isinstance(expr, ast.Name):
            if fn and expr.id in fn.kinds:
                return fn.kinds[expr.id]
            return self.module_kinds.get(expr.id)
        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Name) and expr.value.id == "self":
                if fn and fn.class_qualname:
                    local = self.attr_kinds.get(fn.class_qualname, {}).get(expr.attr)
                    if local:
                        return local
                # A base class in another module may have assigned this.
                return self.inherited_attr_kinds.get(expr.attr)
            return None
        if isinstance(expr, ast.Call):
            return _kind_from_call(expr, self._session_factories)
        return None

    def kind_of_receiver(self, call: ast.Call) -> str | None:
        """What is ``x`` in ``x.method()``. ``None`` if this isn't a method call."""
        if not isinstance(call.func, ast.Attribute):
            return None
        return self.kind_of(call.func.value, self.owner_of(call))


def _decorator_names(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    names = set()
    for deco in fn.decorator_list:
        node = deco.func if isinstance(deco, ast.Call) else deco
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    return names


def _receiver_text(node: ast.expr) -> str:
    try:
        return ast.unparse(node)
    except Exception:  # pragma: no cover - defensive; ast.unparse rarely fails
        return "<expr>"


def _unresolved_violation(
    rel: str, call: ast.Call, method: str, settings: Settings
) -> Violation | None:
    receiver = _receiver_text(call.func.value)  # type: ignore[union-attr]
    if receiver in settings.unresolved_allowlist:
        return None
    return Violation(
        rel,
        call.lineno,
        "unresolved-receiver",
        f"cannot tell whether {receiver} is a session, so {receiver}.{method}() "
        "went unchecked.",
        f"annotate {receiver} with a type (e.g. session: Session).",
        "if it is not a session, add it to unresolved_allowlist under "
        "[tool.txbound.check] in pyproject.toml, with the reason in a "
        "comment on the line above.",
    )


def _closes_a_session_it_created(node: ast.Call, index: ModuleIndex) -> bool:
    """Did the function enclosing this ``close()`` call also *create* the
    session it is closing (``session = SessionLocal()``)?

    Creating and closing in the same function is what "the entrypoint owns
    the session's lifetime" looks like in code -- request glue and worker
    loops both have this shape. A session that arrived as a parameter or
    attribute has its owner elsewhere and is still flagged.

    **Any call counts as creation, not only a configured factory.** Rule 1
    convicts a receiver resolved through its type *annotation*
    (``session: Session = SessionLocal()``), and an annotation needs no
    configuration -- so acquitting only on ``settings.session_factories``
    would read different evidence than the conviction did. Every project
    that has not configured rule 4 yet (the README presents rules 2-4 as
    opt-in, so that is where adoption *starts*) would see the README's own
    entrypoint glue flagged, and be told to delete the ``close()`` that
    keeps its connection pool from leaking. Binding creation to the same
    evidence the conviction used costs a false negative on
    ``session: Session = get_shared_session()`` -- a shape that hands back
    someone else's session from a call -- which is the cheaper mistake.

    A long-lived worker owns its session the same way, only split across two
    methods -- ``self.session = SessionLocal()`` in ``__init__``, closed in
    ``stop()``. That counts too, through
    :attr:`ModuleIndex.attr_created`; ``@independent_transaction`` is not a
    replacement for a worker that holds one session across a run, so
    flagging that shape would leave the reader with nowhere to go.
    """
    receiver = node.func.value  # type: ignore[attr-defined]
    owner = index.owner_of(node)
    if owner is None:
        return False
    if (
        isinstance(receiver, ast.Attribute)
        and isinstance(receiver.value, ast.Name)
        and receiver.value.id == "self"
    ):
        if not owner.class_qualname:
            return False
        return receiver.attr in index.attr_created.get(owner.class_qualname, set())
    if not isinstance(receiver, ast.Name):
        return False
    for stmt in ast.walk(owner.node):
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
            value = stmt.value
        elif isinstance(stmt, ast.withitem):
            # ``with SessionLocal() as session:`` -- SQLAlchemy's own idiom.
            targets = [stmt.optional_vars] if stmt.optional_vars else []
            value = stmt.context_expr
        else:
            continue
        if not isinstance(value, ast.Call):
            continue
        if any(isinstance(t, ast.Name) and t.id == receiver.id for t in targets):
            return True
    return False


def check_manual_session_control(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 1 -- do not call a session-settling method directly."""
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        if method not in SESSION_SETTLE_METHODS:
            continue
        if method == "close" and _closes_a_session_it_created(node, index):
            # "The entrypoint creates the session and owns its lifetime" --
            # so ownership, not file location, is what makes a close() okay.
            # A function that created the session right here (the README's
            # FastAPI/Flask glue, a worker's main loop) is that owner, and
            # closing it at the end is the documented pattern. Closing a
            # session the function was merely handed is still flagged --
            # its owner is elsewhere and is still holding it.
            continue
        kind = index.kind_of_receiver(node)
        if kind == SESSION:
            fixes = (
                (
                    "delete this line -- the boundary decorator commits or "
                    "rolls back at the end of the function.",
                    "if you need a separate transaction, use "
                    "@independent_transaction.",
                )
                if method != "close"
                else (
                    "delete this line -- the entrypoint that created the "
                    "session owns its lifetime and closes it.",
                    "if this function must control a session's whole "
                    "lifetime, use @independent_transaction and let the "
                    "decorator manage it.",
                )
            )
            out.append(
                Violation(
                    rel,
                    node.lineno,
                    "manual-session-control",
                    f"calls session.{method}() directly.",
                    *fixes,
                )
            )
        elif kind is None and method in UNRESOLVED_STRICT_METHODS:
            violation = _unresolved_violation(rel, node, method, settings)
            if violation:
                out.append(violation)
    return out


def check_raw_connection(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 5 -- do not bypass the session to grab a connection directly.

    The runtime guard is wired to session events (``before_flush``,
    ``do_orm_execute``). Grabbing a connection directly never touches those
    events, so a write made through it passes with no boundary. This is the
    one path the guard cannot structurally see, which is why it is blocked
    here instead.
    """
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        method = node.func.attr
        if method not in SESSION_CONNECTION_METHODS | ENGINE_CONNECTION_METHODS:
            continue
        kind = index.kind_of_receiver(node)

        if method in SESSION_CONNECTION_METHODS and kind == SESSION:
            out.append(
                Violation(
                    rel,
                    node.lineno,
                    "raw-connection",
                    f"session.{method}() grabs a connection directly. "
                    "This path bypasses the boundary guard.",
                    "use session.execute() so the call goes through the session.",
                )
            )
        elif method in ENGINE_CONNECTION_METHODS and kind == ENGINE:
            out.append(
                Violation(
                    rel,
                    node.lineno,
                    "raw-connection",
                    f"engine.{method}() grabs a connection with no boundary "
                    "guard attached.",
                    "run it through open_session() or an injected session "
                    "instead.",
                )
            )
        elif kind is None and method in UNRESOLVED_STRICT_METHODS:
            violation = _unresolved_violation(rel, node, method, settings)
            if violation:
                out.append(violation)
    return out


def _is_write_boundary(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Is this a write boundary (``read_only=True`` is excluded)?

    ``read_only=True`` means the same thing on both decorators: writes raise
    ``BoundaryError`` instead of committing, so there is no transaction here
    for a swallowed exception to poison.
    """
    for deco in fn.decorator_list:
        node = deco.func if isinstance(deco, ast.Call) else deco
        name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
        if name not in BOUNDARY_DECORATORS:
            continue
        keywords = deco.keywords if isinstance(deco, ast.Call) else []
        read_only = any(
            kw.arg == "read_only" and getattr(kw.value, "value", False)
            for kw in keywords
        )
        return not read_only
    return False


def _is_broad_handler(handler: ast.ExceptHandler) -> bool:
    """Is this except clause broad enough to swallow a DB failure."""
    if handler.type is None:
        return True  # bare except
    candidates = (
        handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    )
    for node in candidates:
        name = node.id if isinstance(node, ast.Name) else getattr(node, "attr", None)
        if name in BROAD_EXCEPTION_NAMES:
            return True
    return False


def _uses_savepoint(node: ast.With) -> bool:
    return any(
        isinstance(call := item.context_expr, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "begin_nested"
        for item in node.items
    )


def _savepoint_guarded_tries(fn: ast.AST) -> set[int]:
    """Ids of the ``Try`` nodes that a savepoint protects.

    A savepoint rolls a failure back to its own scope, leaving the session
    usable again -- so swallowing a failure inside one is safe, and that is
    rule 6's only exemption.

    Both shapes count. The first is the one actually used --
    ``begin_nested()``'s ``__exit__`` rolls the savepoint back *before*
    control reaches ``except``, so a ``try`` wrapping the ``with`` is the
    normal retry-loop shape.

    ```python
    try:                                   # (1) try wraps the savepoint
        with session.begin_nested(): ...
    except IntegrityError:
        continue

    with session.begin_nested():           # (2) caught inside the savepoint
        try: ...
        except IntegrityError: ...
    ```
    """
    guarded: set[int] = set()

    # (1) the try's protected block contains a savepoint.
    for node in ast.walk(fn):
        if not isinstance(node, ast.Try):
            continue
        if any(
            isinstance(inner, ast.With) and _uses_savepoint(inner)
            for stmt in node.body
            for inner in ast.walk(stmt)
        ):
            guarded.add(id(node))

    # (2) the try sits inside a savepoint block.
    for node in ast.walk(fn):
        if isinstance(node, ast.With) and _uses_savepoint(node):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Try):
                    guarded.add(id(inner))

    return guarded


def check_swallow_in_boundary(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 6 -- do not swallow a DB exception inside a write boundary.

    The catcher believes it moved past the failure quietly, but a failed
    transaction cannot be committed -- the moment the boundary tries to
    commit, it comes back to life as ``PendingRollbackError`` and climbs up to
    the caller. The place to swallow it is outside the boundary, in a public
    method.

    Wrapping it with ``with session.begin_nested():`` is the only exception --
    a savepoint rolls the failure back to its own scope, leaving the session
    usable again.
    """
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_write_boundary(fn):
            continue

        guarded = _savepoint_guarded_tries(fn)
        for node in ast.walk(fn):
            if not isinstance(node, ast.Try) or id(node) in guarded:
                continue
            for handler in node.handlers:
                if any(isinstance(x, ast.Raise) for x in ast.walk(handler)):
                    continue
                if not _is_broad_handler(handler):
                    continue
                out.append(
                    Violation(
                        rel,
                        handler.lineno,
                        "swallow-in-boundary",
                        f"{fn.name}() swallows a DB exception inside a "
                        "boundary. Swallowing it does not help -- it comes "
                        "back as PendingRollbackError when the boundary "
                        "commits.",
                        "move this try/except outside the boundary (to a "
                        "public method).",
                        "if it must be swallowed inside the boundary, wrap "
                        "it with session.begin_nested():.",
                    )
                )
    return out


def check_async_boundary(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 7 -- do not put a boundary on ``async def``.

    A boundary goes async so it can ``await`` inside it, but what is worth
    awaiting there is usually an external round trip, and that belongs
    outside the boundary -- a transaction wrapping an HTTP round trip holds a
    connection for its whole duration. This enforces "external round trips
    stay outside the boundary" structurally: the async orchestrator carries
    no boundary, and the database work goes to a synchronous helper that does.
    """
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        declared = BOUNDARY_DECORATORS & _decorator_names(fn)
        if not declared:
            continue
        out.append(
            Violation(
                rel,
                fn.lineno,
                "async-boundary",
                f"async def {fn.name}() carries @{sorted(declared)[0]}. "
                "Awaiting inside a boundary holds the connection for the "
                "duration of the external round trip.",
                "move the DB work into a synchronous helper and put "
                f"@{sorted(declared)[0]} on that helper.",
                f"leave {fn.name}() to just orchestrate the call to that "
                "helper.",
            )
        )
    return out


# --------------------------------------------------------------------------- #
# Rules 2, 3, 4 -- the three that need to know where the application's code  #
# lives, and stay off until settings.configured_rules() says they can run.   #
# --------------------------------------------------------------------------- #


def _is_exempt(rel: str, settings: Settings) -> bool:
    """Is this path under one of ``settings.exempt_roots``?

    Applied once, in :func:`collect`, at file-discovery time -- before any
    rule runs -- so a listed path is out of scope for every rule (1, 2, 3, 4,
    5, 6, 7), not just the write-boundary check this originally guarded.
    ``exempt_roots`` was never a rule-2-specific name; only its one call site
    was.
    """
    return any(rel == e or rel.startswith(e + "/") for e in settings.exempt_roots)


def _in_scan_scope(rel: str, settings: Settings) -> bool:
    """Is this file boundary code (``scan_roots`` / ``scan_files``), as
    opposed to an entrypoint-only file?

    Matched by path segment, not string prefix -- ``scan_roots = ["app"]``
    must not cover a sibling ``apps/`` directory that merely shares the
    first three characters.
    """
    if rel in settings.scan_files:
        return True
    return any(rel == r or rel.startswith(r + "/") for r in settings.scan_roots)


def _is_write_via_execute(call: ast.Call) -> bool:
    """Is ``call`` a ``session.execute(...)`` given an ``insert``/``update``/
    ``delete`` construct as its argument?
    """
    if not call.args:
        return False
    arg = call.args[0]
    if not isinstance(arg, ast.Call):
        return False
    func = arg.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    return name in CORE_DML_CONSTRUCTS


def _qualnames_called_within_boundaries(index: ModuleIndex) -> set[str]:
    """Qualnames of same-module functions (directly or indirectly) called
    from a function that carries a boundary.

    This follows a boundary function's helpers, and those helpers' helpers --
    a unit of work commonly splits its writes across several steps.

    **Matched by qualname, not by name.** Matching by name would exempt an
    unrelated same-named helper on a different class -- one class's
    ``_persist`` called under a boundary would shadow another class's
    boundary-less ``_persist``, and that write would sail through unchecked.
    A call whose receiver cannot be resolved (``svc.persist()``) is not
    exempted -- if it is another service's method, that service must declare
    its own boundary (it joins in).
    """
    by_qualname = {fn.qualname: fn for fn in index.functions}
    module_level = {q for q in by_qualname if "." not in q}

    def targets(fn: FunctionInfo) -> set[str]:
        found: set[str] = set()
        for node in ast.walk(fn.node):
            if not isinstance(node, ast.Call) or index.owner_of(node) is not fn:
                continue
            func = node.func
            if isinstance(func, ast.Name):
                if func.id in module_level:
                    found.add(func.id)
            elif (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id == "self"
                and fn.class_qualname
            ):
                qualname = f"{fn.class_qualname}.{func.attr}"
                if qualname in by_qualname:
                    found.add(qualname)
        return found

    calls = {fn.qualname: targets(fn) for fn in index.functions}

    frontier: set[str] = set()
    for fn in index.functions:
        if BOUNDARY_DECORATORS & _decorator_names(fn.node):
            frontier |= calls[fn.qualname]

    reachable: set[str] = set()
    while frontier:
        qualname = frontier.pop()
        if qualname in reachable:
            continue
        reachable.add(qualname)
        frontier |= calls.get(qualname, set()) - reachable
    return reachable


def check_write_needs_boundary(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 2 -- a function that writes to the session must declare a
    boundary.

    A helper called from within a boundary is the exception -- when it
    commits is decided by the caller's boundary, and putting a boundary on
    every helper would split one unit of work across several transactions.
    So "is this reachable from a boundary" is checked within the same
    module.

    A savepoint (``with session.begin_nested():``) inside a function is not
    a boundary of its own -- it only makes sense nested inside an outer one,
    so it is not treated separately here.

    ``exempt_roots`` is applied earlier, in :func:`collect`'s file-discovery
    pass -- an exempt path never reaches this function at all.
    """
    reachable = _qualnames_called_within_boundaries(index)

    out = []
    for fn in index.functions:
        if BOUNDARY_DECORATORS & _decorator_names(fn.node):
            continue
        if fn.qualname in reachable:
            continue
        for node in ast.walk(fn.node):
            if not isinstance(node, ast.Call) or index.owner_of(node) is not fn:
                continue
            if not isinstance(node.func, ast.Attribute):
                continue
            method = node.func.attr
            is_write = (
                (
                    method in SESSION_WRITE_CALLS
                    and index.kind_of_receiver(node) == SESSION
                )
                or (
                    method == "execute"
                    and index.kind_of_receiver(node) == SESSION
                    and _is_write_via_execute(node)
                )
                # Matched by method name alone -- the receiver is a user's own
                # query builder, not something this checker can resolve to a
                # session.
                or method in settings.extra_write_methods
            )
            if not is_write:
                continue
            out.append(
                Violation(
                    rel,
                    node.lineno,
                    "missing-boundary",
                    f"{fn.qualname}() writes to the session but declares no "
                    "boundary. As written, nothing is saved.",
                    f"add @transactional to {fn.qualname}.",
                    "if it only runs inside an existing boundary, list its "
                    "directory in exempt_roots.",
                )
            )
            break
    return out


def _is_mapped_model(cls: ast.ClassDef) -> bool:
    """Does this class declare a table -- ``__tablename__`` or ``__table__``?

    A models package holds more than tables: enums, dataclass DTOs,
    ``TypedDict``s, mixins, the declarative ``Base`` itself. None of those
    have their own identity map, so passing one across an
    ``@independent_transaction`` boundary is fine -- flagging them anyway
    would flood a real codebase with false positives on exactly the values
    the rule should leave alone. ``__table__`` is included alongside
    ``__tablename__`` because SQLAlchemy 2.0's imperative and hybrid mapping
    styles declare a table without ever setting ``__tablename__``.
    """
    for stmt in cls.body:
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        for target in targets:
            if isinstance(target, ast.Name) and target.id in (
                "__tablename__",
                "__table__",
            ):
                return True
    return False


def _orm_model_names(settings: Settings) -> frozenset[str]:
    """Names of mapped classes defined directly under ``settings.model_patterns``.

    Only classes that declare a table count -- see :func:`_is_mapped_model`.
    ``model_patterns`` (glob patterns, e.g. ``app/**/models``) narrows *where*
    to look for models compared to the original's hardcoded glob, but it does
    not by itself tell you which classes there are models; a package that
    holds tables also holds things that are not tables.
    """
    names: set[str] = set()
    for pattern in settings.model_patterns:
        for match in settings.root.glob(pattern):
            # A one-file app keeps its models in a single module -- a
            # pattern may name a directory or a .py file, and both count.
            if match.is_dir():
                paths = match.rglob("*.py")
            elif match.suffix == ".py":
                paths = [match]
            else:
                continue
            for path in paths:
                try:
                    module = ast.parse(path.read_text(encoding="utf-8"))
                except SyntaxError:
                    continue
                for node in module.body:
                    if isinstance(node, ast.ClassDef) and _is_mapped_model(node):
                        names.add(node.name)
    return frozenset(names)


def check_independent_orm_param(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 3 -- an ``@independent_transaction`` parameter must not be an ORM
    model.

    It runs in a separate session, with its own identity map. Passing in an
    entity attached to the outer session means updates made there do not
    show up, or an expired attribute blows up on access. Pass values
    instead.
    """
    model_names = _orm_model_names(settings)
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if "independent_transaction" not in _decorator_names(fn):
            continue
        args = fn.args
        for param in [*args.args, *args.kwonlyargs]:
            if param.arg in ("self", "cls", "session"):
                continue
            annotation = param.annotation
            if annotation is None:
                continue
            name = _annotation_root_name(annotation)
            if name and name in model_names:
                out.append(
                    Violation(
                        rel,
                        param.lineno,
                        "independent-orm-param",
                        f"{fn.name}() takes an ORM object as a parameter "
                        f"({param.arg}: {name}).",
                        f"change {param.arg} to a scalar value (e.g. "
                        f"{param.arg}_id: int).",
                        "a separate session has a different identity map -- "
                        "the entity you pass in silently drifts out of sync.",
                    )
                )
    return out


_INSTALL_GUARD_NAME = "install_boundary_guard"


def _build_parents(tree: ast.AST) -> dict[int, ast.AST]:
    """Map every node to its direct parent, for the one lookup rule 4 needs:

    "what statement was this call's result assigned to." ``ast`` does not
    carry parent pointers, so this is built once per module rather than
    re-walked for every factory call found.
    """
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    return parents


def _assigned_target_text(call: ast.Call, parents: dict[int, ast.AST]) -> str | None:
    """The name a session-factory call was bound to, if any -- ``None`` if the
    call's result was never bound to a single name (e.g. passed straight into
    another call).

    All three binding forms count, including ``with SessionLocal() as
    session:``. That one is SQLAlchemy's own documented idiom, so missing it
    here reports the guard as absent on code that installs it on the very
    next line -- a fix instruction the reader has already followed.
    """
    parent = parents.get(id(call))
    if (
        isinstance(parent, ast.Assign)
        and parent.value is call
        and len(parent.targets) == 1
    ):
        return _receiver_text(parent.targets[0])
    if isinstance(parent, ast.AnnAssign) and parent.value is call:
        return _receiver_text(parent.target)
    if (
        isinstance(parent, ast.withitem)
        and parent.context_expr is call
        and parent.optional_vars is not None
    ):
        return _receiver_text(parent.optional_vars)
    return None


def _is_guarded_in_scope(
    call: ast.Call, tree: ast.AST, index: ModuleIndex, parents: dict[int, ast.AST]
) -> bool:
    """Is ``install_boundary_guard`` called, in the same scope, on the
    session this factory call just opened?

    "Same scope" is the enclosing function's body if the call is inside one,
    or the whole module otherwise -- a module-level session is rare enough
    that scoping any tighter is not worth the complexity.

    Two shapes count, both of which leave the session guarded by the time
    the enclosing function hands it back to its caller:

    * assigned, then guarded by name -- ``session = SessionLocal()`` /
      ``install_boundary_guard(session)``, matched by comparing the
      unparsed text of the assignment target and the guard call's argument.
      This also covers a guarded ``self.session``.
    * guarded inline, with no intermediate variable --
      ``install_boundary_guard(SessionLocal())`` -- matched by identity: the
      factory call node is a descendant of the guard call's argument.
    """
    fn = index.owner_of(call)
    scope = ast.walk(fn.node) if fn else ast.walk(tree)
    target_text = _assigned_target_text(call, parents)

    for node in scope:
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name != _INSTALL_GUARD_NAME:
            continue
        for arg in node.args:
            if target_text is not None and _receiver_text(arg) == target_text:
                return True
            if any(inner is call for inner in ast.walk(arg)):
                return True
    return False


def check_unguarded_session(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 4 -- a session opened from a configured factory must get a
    guard installed on it.

    ``settings.session_factories`` names the callables an application uses
    to open a session (e.g. ``SessionLocal``). Calling one directly, with
    nothing installing the boundary guard on the result, is invisible to
    every other rule here -- a write through it commits with no
    ``BoundaryError`` and no trace.

    A guard installed on the result in the same scope -- the package's own
    documented pattern, ``session = SessionLocal(); install_boundary_guard
    (session)`` -- is not a violation; see :func:`_is_guarded_in_scope`.
    Only a session created and used (or handed to a caller) with no guard
    installed anywhere is.
    """
    out = []
    parents = _build_parents(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id not in settings.session_factories:
            continue
        if _is_guarded_in_scope(node, tree, index, parents):
            continue
        out.append(
            Violation(
                rel,
                node.lineno,
                "unguarded-session",
                f"{node.func.id}() creates a session with no boundary guard "
                "installed.",
                "call install_boundary_guard(session) on it before use.",
                "if this is an HTTP entrypoint, inject an already-guarded "
                "session instead.",
            )
        )
    return out


def _apply_suppressions(
    violations: list[Violation],
    suppressions: dict[str, Suppressions],
    rules_run: dict[str, frozenset[str] | None],
) -> list[Violation]:
    """Drop suppressed violations, then report the comments that earned no keep.

    Applied here rather than inside each check so that no rule function knows
    suppression exists -- and so a rule added later is suppressible the day it
    lands, with nothing to remember.

    ``rules_run`` maps each scanned file to the rule ids that actually ran over
    it, or to ``None`` when the file never parsed. Without it, "this ignore
    suppressed nothing, delete it" is advice that destroys working
    suppressions: an ignore naming a rule that was switched off for this file
    -- unconfigured, or the file is outside the rule's roots -- suppressed
    nothing only because there was no analysis to opt out of. Deleting it and
    then switching the rule on resurrects exactly the violation it excused.
    Every key in ``suppressions`` has an entry here; :func:`collect` fills both
    in the same pass.
    """
    kept: list[Violation] = []
    for violation in violations:
        found = suppressions.get(violation.path)
        if (
            found is not None
            and violation.rule not in _UNSUPPRESSABLE
            and found.allows(violation.line, violation.rule)
        ):
            continue
        kept.append(violation)

    for rel, found in suppressions.items():
        ran = rules_run[rel]
        for line, rule in found.unused():
            if rule not in RULE_SUMMARY:
                # The name is not a rule id at all -- most likely a typo, so
                # point at the ids that are actually spellable *and* capable
                # of taking effect (see _SUPPRESSIBLE_RULES above).
                kept.append(
                    Violation(
                        rel,
                        line,
                        "unused-ignore",
                        f"there is no rule named '{rule}'.",
                        "check the spelling against the rule id in the "
                        "violation you meant to silence.",
                        f"valid ids: {', '.join(sorted(_SUPPRESSIBLE_RULES))}.",
                    )
                )
            elif rule in _UNSUPPRESSABLE:
                # The name is spelled correctly and is a real rule id, but it
                # is one no ignore comment can ever silence -- telling the
                # reader to check their spelling here would be false, since
                # spelling was never the problem.
                if rule == "unused-ignore":
                    why = (
                        "it is the report that keeps suppressions honest -- "
                        "letting it silence itself would let a dead "
                        "suppression hide the very warning meant to catch it."
                    )
                    action = (
                        "delete this comment -- there is no way to make it "
                        "take effect."
                    )
                elif rule == "parse-error":
                    # Unlike config-error, this one does sit on a real line
                    # of application code -- but no rule ever ran over that
                    # file, so there is nothing here for a comment to opt
                    # out of. Suppressing it would hide that the file went
                    # unchecked entirely, which is worse than the noise.
                    why = (
                        "the file could not be parsed, so no rule ran over "
                        "it at all -- there is no analysis here for a "
                        "comment to opt out of."
                    )
                    action = (
                        "fix the syntax error the parse-error violation "
                        "reports, then delete this comment -- once the file "
                        "parses, the rules run over it for the first time."
                    )
                else:
                    why = (
                        f"'{rule}' is reported against the project's "
                        "configuration, not against a line of application "
                        "code that a comment could sit on."
                    )
                    action = (
                        "delete this comment -- there is no way to make it "
                        "take effect."
                    )
                kept.append(
                    Violation(
                        rel,
                        line,
                        "unused-ignore",
                        f"'{rule}' can never be suppressed, so this "
                        f"ignore[{rule}] does nothing.",
                        why,
                        action,
                    )
                )
            elif ran is None:
                # The file never parsed, so no rule ran over it -- the same
                # rationale the parse-error branch above gives. The comment
                # may be excusing a real violation that only reappears once
                # the file parses, so it must not be sent to the "delete it"
                # message below.
                kept.append(
                    Violation(
                        rel,
                        line,
                        "unused-ignore",
                        f"this ignore[{rule}] suppressed nothing, but only "
                        "because the file could not be parsed -- no rule ran "
                        "over it at all.",
                        "fix the syntax error the parse-error violation "
                        "reports; the rules run over this file for the first "
                        "time once it parses.",
                        "keep this comment until then -- it may be excusing a "
                        "real violation, and deleting it would bring that "
                        "violation back.",
                    )
                )
            elif rule not in ran:
                # The rule is switched off for this file, so the line is
                # unchecked because of the configuration, not because of the
                # comment. Telling the reader to delete it would be wrong
                # twice over: the comment may be correct, and following the
                # advice hides that fact until the rule is switched on again.
                kept.append(
                    Violation(
                        rel,
                        line,
                        "unused-ignore",
                        f"this ignore[{rule}] suppressed nothing, because "
                        f"'{rule}' never ran over this file.",
                        "the rule is off here -- it is either not configured, "
                        "or this file is outside the roots it runs over -- so "
                        "there was no analysis for the comment to opt out of.",
                        "keep the comment: it may be excusing a real "
                        "violation. Delete it only once the rule runs over "
                        "this file and still reports nothing on this line.",
                    )
                )
            else:
                kept.append(
                    Violation(
                        rel,
                        line,
                        "unused-ignore",
                        f"this ignore[{rule}] suppressed nothing.",
                        "delete it -- left in place it leaves this line "
                        "unchecked for that rule while reading as handled.",
                        "if the violation moved, put the comment on the line "
                        "the checker now reports.",
                    )
                )
        for line in found.bare():
            kept.append(
                Violation(
                    rel,
                    line,
                    "unused-ignore",
                    "this ignore names no rule, so it suppresses nothing.",
                    "name the rule: # txbound: ignore[missing-boundary].",
                    "a bare ignore would also silence rules added in later "
                    "releases, so it is reported instead of honoured.",
                )
            )
        for line in found.malformed():
            kept.append(
                Violation(
                    rel,
                    line,
                    "unused-ignore",
                    "this line has an ignore that is not attached to a "
                    "txbound: marker, so it suppresses nothing.",
                    "write each rule as its own form directly after the "
                    "marker: # txbound: ignore[rule-a] ignore[rule-b].",
                    "separators between them (a comma, the word 'and') end "
                    "the suppression -- everything after is read as prose.",
                )
            )
    return kept


def collect(settings: Settings) -> list[Violation]:
    """Run the rules that need no configuration over the configured roots.

    The four rules that need no configuration (1, 5, 6 and 7) run over every
    file discovered. ``Settings.discovery_roots`` is already the union of the
    configured ``scan_roots`` and ``entrypoint_roots``, so one file-discovery
    pass over it plus ``scan_files`` is the whole set. If neither is
    configured nothing is discovered and this returns an empty list -- which
    is *not* a pass, and saying so is the CLI's job.

    Rules 2, 3 and 4 need to know where the application's code lives and run
    only when ``settings.configured_rules()`` says they can -- an
    unconfigured rule contributes nothing here rather than running against
    an empty or wrong set of roots. The CLI reports which ones did not run
    and why.

    ``settings.exempt_roots`` is applied here, at file discovery -- before
    any rule sees a path -- so it suppresses every rule (1 through 7), not
    just the write-boundary check it originally guarded.
    """
    configured = settings.configured_rules()
    out: list[Violation] = []
    targets: dict[str, Path] = {}
    # A configured path that matches nothing is reported as a violation, not
    # skipped -- a root that scans zero files marks its rules "configured"
    # while covering nothing, and the result reads as a pass. That silent
    # gap is the exact failure mode this checker exists to prevent.
    for root in settings.discovery_roots:
        matched = sorted((settings.root / root).rglob("*.py"))
        if not matched:
            out.append(
                Violation(
                    "pyproject.toml",
                    0,
                    "config-error",
                    f"configured root '{root}' matched no Python files.",
                    "if it points at a single file, list it in scan_files "
                    "instead.",
                    "fix the path or remove it -- a root that scans nothing "
                    "reads as passing while checking nothing.",
                )
            )
            continue
        for path in matched:
            rel = str(path.relative_to(settings.root))
            if _is_exempt(rel, settings):
                continue
            targets[rel] = path
    for rel in settings.scan_files:
        if _is_exempt(rel, settings):
            continue
        path = settings.root / rel
        if path.exists():
            targets[rel] = path
        else:
            out.append(
                Violation(
                    "pyproject.toml",
                    0,
                    "config-error",
                    f"configured scan file '{rel}' does not exist.",
                    "fix the path or remove it from scan_files.",
                )
            )
    if 3 in configured:
        for pattern in settings.model_patterns:
            if not any(
                m.is_dir() or m.suffix == ".py" for m in settings.root.glob(pattern)
            ):
                out.append(
                    Violation(
                        "pyproject.toml",
                        0,
                        "config-error",
                        f"model pattern '{pattern}' matched no directory or "
                        ".py file.",
                        "fix the pattern or remove it -- rule 3 knows no "
                        "models and reads as passing while checking nothing.",
                    )
                )

    parsed: dict[str, ast.Module] = {}
    indexes: dict[str, ModuleIndex] = {}
    # Comments are discarded by ast.parse, so the source is kept and read a
    # second time for the ignore comments in it.
    suppressions: dict[str, Suppressions] = {}
    # Which rules actually ran over each file -- ``None`` for a file that
    # never parsed. An unused ignore means something different depending on
    # this; see _apply_suppressions.
    rules_run: dict[str, frozenset[str] | None] = {}
    for rel, path in sorted(targets.items()):
        source = path.read_text(encoding="utf-8")
        suppressions[rel] = parse_suppressions(source)
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            out.append(Violation(rel, exc.lineno or 0, "parse-error", str(exc)))
            rules_run[rel] = None
            continue
        parsed[rel] = tree
        indexes[rel] = ModuleIndex(tree, settings.session_factories)

    # A self-attribute's session/engine may be assigned by a base class
    # living in another module. Merge every scanned module's attr_kinds into
    # one map, then hand it back to each index before running the checks
    # below -- gathered across the whole scanned tree, not just the file
    # currently being checked.
    inherited: dict[str, str] = {}
    for index in indexes.values():
        for attrs in index.attr_kinds.values():
            inherited.update(attrs)
    for index in indexes.values():
        index.inherited_attr_kinds = inherited

    for rel, tree in parsed.items():
        index = indexes[rel]
        # Recorded alongside the calls below, not derived separately, so the
        # record cannot drift from which checks this loop actually invokes.
        ran = set(_CONFIG_FREE_RULE_IDS)
        out.extend(check_manual_session_control(rel, tree, index, settings))
        out.extend(check_raw_connection(rel, tree, index, settings))
        # Rules 6 and 7 need no configuration, so they run over every file
        # discovered -- not just the ``scan_roots`` subset. Both fire only on a
        # function that already carries a boundary decorator, so widening them
        # to entrypoint files costs no false positives: a file with no boundary
        # in it has nothing for either rule to match. Scoping them to
        # ``scan_roots`` used to mean a project that configured only
        # ``entrypoint_roots`` had them silently cover nothing while the CLI
        # reported only rules 2/3/4 as skipped -- the "reads as passing while
        # checking nothing" failure this package exists to prevent, and a
        # contradiction of the README, which lists both as needing no config.
        out.extend(check_swallow_in_boundary(rel, tree, index, settings))
        out.extend(check_async_boundary(rel, tree, index, settings))
        if 4 in configured:
            out.extend(check_unguarded_session(rel, tree, index, settings))
            ran.add("unguarded-session")
        if _in_scan_scope(rel, settings):
            if 2 in configured:
                out.extend(check_write_needs_boundary(rel, tree, index, settings))
                ran.add("missing-boundary")
            if 3 in configured:
                out.extend(check_independent_orm_param(rel, tree, index, settings))
                ran.add("independent-orm-param")
        rules_run[rel] = frozenset(ran)

    # Sorted by (path, line) so output does not depend on the two-pass
    # structure above -- parse errors are collected in the first pass and
    # would otherwise always sort ahead of every other violation, an
    # implementation artifact rather than something callers should rely on.
    out = _apply_suppressions(out, suppressions, rules_run)
    out.sort(key=lambda v: (v.path, v.line))
    return out
