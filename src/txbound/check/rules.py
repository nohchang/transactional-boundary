"""Static rules for the transaction-boundary convention that no config buys.

The runtime guard in :mod:`txbound._guard` hangs off session events. Code that
bypasses the session and grabs a connection directly never trips it -- that
blind spot, plus a couple of conventions no runtime check can see, is what
this module covers. Five rules need to know nothing about where an
application's code lives:

1. do not call a session's commit/rollback/close directly -- the boundary
   decorator decides when to settle, at the end of the function it wraps.
5. do not bypass the session to grab a connection directly
   (``session.connection()``, ``engine.connect()``) -- the runtime guard is
   wired to session events and never sees a connection acquired this way.
6. do not swallow a DB exception inside a write boundary -- a failed
   transaction cannot be committed; swallowing it just delays the failure
   until commit time, where it resurfaces as ``PendingRollbackError``.
7. inside an async boundary, only the boundary's own session may be
   awaited -- awaiting anything else holds the connection open for the
   duration of that external round trip.
8. inside an async function, a session call whose await was forgotten is a
   coroutine that never runs -- no SQL is emitted and no event fires, so the
   runtime guard cannot see it either.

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
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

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
# these constructs, however deeply it is chained (``insert(Order)
# .values(...)`` still matches, via ``_call_chain_root``) -- a plain
# unchained call to one of these three, or a ``text(...)`` literal starting
# with a write keyword, is handled by ``_is_write_via_execute``.
CORE_DML_CONSTRUCTS = frozenset({"insert", "update", "delete"})
# Grabbing a connection this way bypasses the session, so it never touches
# the session events the runtime guard is wired to.
SESSION_CONNECTION_METHODS = frozenset({"connection", "get_bind", "raw_connection"})
ENGINE_CONNECTION_METHODS = frozenset({"connect", "begin", "raw_connection"})

# AsyncSession methods that return a coroutine. Taken from the class itself
# (``inspect.iscoroutinefunction`` over ``dir(AsyncSession)`` on SQLAlchemy
# 2.0.51) rather than written from memory, then trimmed: the settle methods --
# commit, rollback, close, aclose, reset, invalidate, close_all -- are left
# out because rule 1 already owns that line, and ``connection`` because rule 5
# does. Hardcoded rather than imported: this checker parses source and must
# not import SQLAlchemy.
ASYNC_SESSION_COROUTINE_METHODS = frozenset(
    {
        "delete",
        "execute",
        "flush",
        "get",
        "get_one",
        "merge",
        "refresh",
        "run_sync",
        "scalar",
        "scalars",
        "stream",
        "stream_scalars",
    }
)

# Whether a receiver is a session or engine is judged by type and assignment
# origin, never by name -- name-substring matching is wrong in both
# directions. It flags ``self.db_client.close()`` as a session and misses
# ``s.commit()``.
# ``AsyncSession`` is the same thing as ``Session`` for every judgement this
# module makes -- both hold a connection the same way, and this rule's whole
# point is judging what an *async* boundary's session may be.
SESSION_ANNOTATIONS = frozenset({"Session", "AsyncSession"})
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

# The canonical names of both boundary decorators, whichever of the two
# modules they came from -- ``txbound`` and ``txbound.asyncio`` export the
# same two names. Every rule that matches against this set resolves an
# aliased import first (``index.decorator_aliases``/``decorator_shadows``,
# built by _decorator_name_bindings) so a decorator written under a renamed
# import is not mistaken for an undecorated function.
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
    "external-await-in-boundary": (
        "an async boundary awaits something other than its own session"
    ),
    "unawaited-session-call": "a session call whose await was forgotten",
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
# rules 1, 5, 6, 7 and 8. ``unresolved-receiver`` is reported by rules 1 and 5,
# so it runs whenever they do. Used to build the per-file record of which
# rules actually ran, which _apply_suppressions needs in order to tell a
# stale ignore from one whose rule was simply switched off here.
_CONFIG_FREE_RULE_IDS = frozenset(
    {
        "manual-session-control",
        "raw-connection",
        "unresolved-receiver",
        "swallow-in-boundary",
        "external-await-in-boundary",
        "unawaited-session-call",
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
# (1) also follows a module-level type alias one level -- ``AsyncDbSession =
# Annotated[AsyncSession, Depends(...)]``, FastAPI's own documented shape for
# a reusable dependency -- when the annotation's own root name is not
# otherwise recognised. See _module_level_type_aliases for the pre-pass this
# needs and its stated boundary (an alias this run never parses stays silent).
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
        # Names known specifically as ``AsyncSession`` (a subset of
        # ``kinds``' ``SESSION`` names) -- rule 8's own evidence; see
        # ``_is_async_session_annotation``.
        self.async_names: set[str] = set()


def _is_annotated(value: ast.expr) -> bool:
    """Is this the ``Annotated`` in ``Annotated[X, ...]``, spelled bare or as
    ``typing.Annotated``?

    ``Annotated`` is the only typing construct whose subject is guaranteed to
    be the first element of its tuple slice -- ``tuple[X, Y]`` and
    ``dict[X, Y]`` are ordinary generics where no element is privileged, so
    this check must hold before ``_annotation_root_name`` is allowed to index
    into one.
    """
    if isinstance(value, ast.Name):
        return value.id == "Annotated"
    if isinstance(value, ast.Attribute):
        return value.attr == "Annotated"
    return False


def _annotation_root_name(node: ast.expr) -> str | None:
    """Pull one representative name out of ``Model | None`` / ``list[Model]``."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        slice_ = node.slice
        if isinstance(slice_, ast.Tuple) and slice_.elts and _is_annotated(node.value):
            # ``Annotated[AsyncSession, Depends(...)]`` -- the subject is the
            # first element, not the whole tuple, which has no name of its own.
            return _annotation_root_name(slice_.elts[0]) or _annotation_root_name(
                node.value
            )
        return _annotation_root_name(slice_) or _annotation_root_name(node.value)
    if isinstance(node, ast.BinOp):
        return _annotation_root_name(node.left) or _annotation_root_name(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.strip("\"'").split("|")[0].strip() or None
    return None


def _annotation_qualifier(node: ast.expr) -> str | None:
    """The leading module name in a dotted annotation, e.g. ``requests`` in
    ``requests.Session``. ``None`` for a bare name -- there is nothing to
    disambiguate an unqualified ``Session`` with.

    Deliberately does **not** mirror ``_annotation_root_name``'s
    ``Annotated[...]``-unwrapping: every existing caller passes it either a
    bare annotation node or, from :func:`_module_level_type_aliases`, a value
    already unwrapped by that function's own ``_is_annotated`` check (see
    there). Adding the same unwrap here too would change what a *direct*,
    non-aliased ``Annotated[requests.Session, ...]`` parameter resolves to --
    a real pre-existing gap, but one outside what this round's two findings
    asked for, and changing it would cost the byte-identical non-alias
    regression comparison this feature is verified against.
    """
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return node.value.id
    if isinstance(node, ast.Subscript):
        return _annotation_qualifier(node.slice) or _annotation_qualifier(node.value)
    if isinstance(node, ast.BinOp):
        return _annotation_qualifier(node.left) or _annotation_qualifier(node.right)
    return None


def _resolve_alias_root_name(
    name: str | None, type_aliases: Mapping[str, str]
) -> str | None:
    """Follow a type-alias chain to its final root name, e.g.
    ``AsyncDbSession`` -> ``AsyncSession``.

    ``seen`` bounds the walk so a cycle (``A = B`` / ``B = A`` -- nothing in
    the AST forbids writing one, even though no sane codebase would) returns
    the last name seen rather than looping forever.
    """
    seen: set[str] = set()
    while name is not None and name in type_aliases and name not in seen:
        seen.add(name)
        name = type_aliases[name]
    return name


def _kind_from_annotation(
    node: ast.expr | None, type_aliases: Mapping[str, str] = MappingProxyType({})
) -> str | None:
    if node is None:
        return None
    name = _annotation_root_name(node)
    if name not in SESSION_ANNOTATIONS and name not in ENGINE_ANNOTATIONS:
        # Not a name this module recognises directly -- it may be a type
        # alias (``AsyncDbSession = Annotated[AsyncSession, Depends(...)]``,
        # FastAPI's own documented shape) rather than an unresolvable one.
        name = _resolve_alias_root_name(name, type_aliases)
    if name in SESSION_ANNOTATIONS:
        if _annotation_qualifier(node) in NON_DB_SESSION_MODULES:
            return None
        return SESSION
    if name in ENGINE_ANNOTATIONS:
        return ENGINE
    return None


def _is_async_session_annotation(
    node: ast.expr | None, type_aliases: Mapping[str, str] = MappingProxyType({})
) -> bool:
    """Is this annotation specifically ``AsyncSession``, not merely ``Session``?

    Every other judgement in this module treats the two as the same thing --
    both hold a connection the same way, and nothing else here needs to know
    which. Rule 8 is the one exception: a synchronous ``Session``'s
    ``delete``/``flush``/``refresh`` return ``None`` and have already run by
    the time the line finishes -- discarding that ``None`` is the normal way
    to write those lines, not a forgotten await. Only ``AsyncSession``'s
    methods return an unstarted coroutine when their result is discarded.
    """
    if node is None:
        return False
    name = _annotation_root_name(node)
    if name != "AsyncSession":
        name = _resolve_alias_root_name(name, type_aliases)
    if name != "AsyncSession":
        return False
    return _annotation_qualifier(node) not in NON_DB_SESSION_MODULES


def _kind_from_call(node: ast.Call, session_factories: frozenset[str]) -> str | None:
    func = node.func
    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
    if name in session_factories:
        return SESSION
    if name in ENGINE_FACTORIES:
        return ENGINE
    return None


def _module_level_type_aliases(body: list[ast.stmt]) -> dict[str, str]:
    """Module-level ``X = Annotated[AsyncSession, ...]`` / bare re-export
    ``X = AsyncSession`` aliases, read straight off the module's top-level
    statements.

    Read here rather than during :meth:`ModuleIndex._collect`'s walk on
    purpose: :func:`collect` must know every alias *before* any
    :class:`ModuleIndex` is built, because fill methods run once, inside the
    constructor, and decide a parameter's or attribute's kind from its raw
    annotation right then. Unlike ``inherited_attr_kinds``, there is no
    patching an alias in afterwards -- by the time collect() could merge one
    module's aliases into another's, the annotation that needed it has
    already been read and discarded.

    Only an annotation-shaped value counts -- a bare name, a dotted
    attribute, a subscript (covering ``Annotated[...]`` through the same
    root-name logic an ordinary annotation uses), or a ``|`` union. A call
    (``X = SessionLocal()``) is not an alias -- it creates a session, it does
    not name a type -- and neither is any other literal; both are excluded by
    checking the value's shape before ever asking ``_annotation_root_name``
    for its root, so ``X = Annotated[int, "meta"]`` resolves to ``"int"`` and
    nothing further, never to a session, the same way a directly-written
    ``x: int`` parameter would not.

    ``requests.Session``/``boto3.Session``/etc. are excluded the same way
    ``_kind_from_annotation`` excludes them for a direct annotation: the
    qualifier check against ``NON_DB_SESSION_MODULES`` has to happen *here*,
    at the alias's own definition, because storing only the bare root name
    (``"Session"``) would otherwise throw the qualifier away -- a use site
    referencing the alias by its bare name has no qualifier of its own left
    to check. Skipping the check here would make aliasing a
    ``requests.Session`` strictly worse than writing it out directly: the
    direct annotation is correctly ignored, and the alias would not be --
    ``requests.Session`` confused for SQLAlchemy's own type of the same
    unqualified name.

    The qualifier is read off whatever ``Annotated[...]`` wraps, not off
    ``Annotated`` itself, for both the root name and the qualifier -- unwrapped
    right here rather than by teaching ``_annotation_qualifier`` the same
    trick ``_annotation_root_name`` already knows. ``_annotation_qualifier``
    is also called on a *direct*, non-aliased annotation everywhere else in
    this module, and widening it there would change what
    ``Annotated[requests.Session, ...]`` resolves to when written out by
    hand -- a real, separate gap, but outside the two false positives this
    round exists to close.

    Gathered only from files this run actually parses. An alias imported
    from outside the scanned roots -- a third-party dependency, or a module
    this project excludes -- cannot be read, and every rule that would have
    used it (1, 2, 5, 7, 8) goes quiet on that one receiver rather than
    guessing; see the ``collect()`` call site for where this table is built,
    scoped per module, and handed to each :class:`ModuleIndex` before any
    check runs.
    """
    aliases: dict[str, str] = {}
    for stmt in body:
        if isinstance(stmt, ast.Assign):
            if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                continue
            target, value = stmt.targets[0], stmt.value
        elif isinstance(stmt, ast.AnnAssign):
            if not isinstance(stmt.target, ast.Name) or stmt.value is None:
                continue
            target, value = stmt.target, stmt.value
        else:
            continue
        if not isinstance(value, (ast.Name, ast.Attribute, ast.Subscript, ast.BinOp)):
            continue
        name = _annotation_root_name(value)
        if not name:
            continue
        # ``Annotated[requests.Session, Depends(...)]`` -- the qualifier
        # question is about the wrapped type, the tuple's first element, not
        # about ``Annotated`` or the tuple itself, which have none.
        qualified_value = value
        if isinstance(value, ast.Subscript) and _is_annotated(value.value):
            slice_ = value.slice
            if isinstance(slice_, ast.Tuple) and slice_.elts:
                qualified_value = slice_.elts[0]
        if name in SESSION_ANNOTATIONS and _annotation_qualifier(
            qualified_value
        ) in NON_DB_SESSION_MODULES:
            # e.g. ``HttpSession = Annotated[requests.Session, Depends(...)]``
            # -- not a database session, so this alias must not become one
            # just because its bare root name happens to match SQLAlchemy's.
            continue
        aliases[target.id] = name
    return aliases


def _imported_names(tree: ast.AST) -> dict[str, str]:
    """Map each name this module binds via ``import``, to the name it was
    originally defined under -- e.g. ``from .deps import AsyncDbSession as
    Db`` -> ``{"Db": "AsyncDbSession"}``; a plain ``from .deps import
    AsyncDbSession`` (no renaming) maps a name to itself. ``import a.b`` maps
    the bound top-level name ``a`` to itself -- there is no alias to look up
    under a dotted module name, only under a name imported *from* one.

    Used in :func:`collect` to decide which entries of the tree-wide merged
    alias table a given module may legitimately see: a module that defines
    its own ``class Ledger`` (or function, or ordinary assignment) never
    imports anything named ``Ledger``, so it is never in this map, and an
    unrelated module's ``Ledger`` alias can never reach it -- see the local-
    wins precedence this mirrors from ``ModuleIndex.is_async``.
    """
    imported: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name != "*":
                    imported[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported[alias.asname or alias.name.split(".")[0]] = alias.name
    return imported


# ``txbound`` and ``txbound.asyncio`` export the same two names
# (``transactional``, ``independent_transaction``), so any module that
# imports from both -- the mixed sync/async state this checker exists to
# support -- is forced to alias at least one of them. Every place that
# compares a decorator's *written* name against ``BOUNDARY_DECORATORS``
# needs to see through that alias, or the function reads as undecorated.
BOUNDARY_MODULES = frozenset({"txbound", "txbound.asyncio"})


def _decorator_name_bindings(tree: ast.AST) -> tuple[dict[str, str], frozenset[str]]:
    """This module's decorator aliases, and its decorator-name collisions --
    the same shape as :func:`_module_level_type_aliases` /
    :func:`_imported_names`, applied to ``@transactional`` /
    ``@independent_transaction`` instead of a type annotation.

    Unlike a type alias, a decorator is always resolved in the same file
    that imports it -- a decorator name is never re-exported and used
    through a second module the way ``AsyncDbSession`` is, so there is no
    cross-module chain to close here and no tree-wide merge needed. Only
    ``ast.ImportFrom`` is read; ``@tb.transactional`` (a module attribute)
    already resolves by its own attribute name, unaffected by any local
    import rename.

    Two dictionaries come back, and only one of them is a lookup table:

    * ``aliases`` -- local name -> canonical name, for a name genuinely
      imported from ``txbound``/``txbound.asyncio`` as ``transactional`` or
      ``independent_transaction`` (renamed or not; a plain, unaliased
      import maps a name to itself, which is harmless).
    * ``shadowed`` -- local names that must **not** fall back to a literal
      match against ``BOUNDARY_DECORATORS``, because this module's own
      import statement says outright they are something else entirely --
      ``from functools import wraps as transactional`` binds the spelling
      ``transactional`` to ``wraps``, not to this package's decorator. A
      module's own binding wins here the same way it does for a type
      alias: reusing a boundary decorator's name for an unrelated import is
      rare, but a checker that reports one write correctly and misses the
      next one right below it because of a shadowed name is worse than one
      that never chased aliases at all.

    A name imported from somewhere else *without* being renamed (e.g. a
    thin wrapper module doing ``from .decorators import transactional``, a
    plain pass-through) is deliberately left alone by both dictionaries --
    it keeps matching ``BOUNDARY_DECORATORS`` by its literal spelling, the
    same as before this function existed. Only an explicit rename
    (``as transactional``) onto a name that is not itself one of this
    package's two decorators counts as a collision; distinguishing "renamed
    from something else" from "re-exported under its own name" is what
    keeps this from also breaking that pass-through shape.
    """
    aliases: dict[str, str] = {}
    shadowed: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            if alias.name == "*":
                continue
            local = alias.asname or alias.name
            if node.module in BOUNDARY_MODULES and alias.name in BOUNDARY_DECORATORS:
                aliases[local] = alias.name
            elif (
                alias.asname is not None
                and local in BOUNDARY_DECORATORS
                and alias.name not in BOUNDARY_DECORATORS
            ):
                shadowed.add(local)
    return aliases, frozenset(shadowed)


def _resolve_decorator_name(
    node: ast.expr,
    aliases: Mapping[str, str] = MappingProxyType({}),
    shadowed: frozenset[str] = frozenset(),
) -> str | None:
    """The canonical name a single decorator expression denotes -- the
    decorator itself, already unwrapped from its call if it was written
    with arguments (``@transactional(read_only=True)`` passes in the
    ``transactional`` ``Name``/``Attribute``, not the ``Call``).

    A bare ``Name`` is resolved through ``aliases`` (falling back to its
    own spelling when it is not an alias at all -- the plain, unaliased
    case) unless it is in ``shadowed``, in which case this module's own
    import statement has already said it denotes something else, and no
    fallback is honoured. An ``Attribute`` (``@tb.transactional``) resolves
    by its attribute name alone -- see :func:`_decorator_name_bindings` for
    why a module-attribute decorator needs neither table.
    """
    if isinstance(node, ast.Name):
        if node.id in shadowed:
            return None
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _externally_imported_names(
    tree: ast.AST, project_packages: frozenset[str]
) -> frozenset[str]:
    """Local names this module binds via ``from ... import ...`` that are
    provably imported from outside the scanned tree -- ``from ext_lib
    import send``, when nothing this run scanned lives under ``ext_lib``.

    Used only by rule 7's bare-``Name`` exemption (see
    :func:`_names_a_declared_boundary`): a call to a name imported from
    somewhere this checker knows for certain is not the project's own code
    must never be exempted just because its spelling happens to match a
    boundary-carrying function elsewhere in the tree.

    A relative import (``from .audit import record_failure``, ``level >
    0``) can only resolve inside the project's own package structure, so it
    is never external -- and is left out of the returned set, the same as a
    same-package absolute import (``from app.audit import record_failure``
    when ``app`` is one of the packages this run scanned).

    This is a heuristic, not a real import resolver, and ``project_packages``
    is built from *every* directory segment of every scanned file's path
    (``collect()``'s own ``project_packages``, not just each file's leading
    segment) precisely so it stays imprecise in one direction only. A
    src-layout (``src/app/services/orders.py``) or a monorepo root
    (``backend/app/services/orders.py``) means the package an absolute
    import actually names (``app``) is not the scanned root's own leading
    path segment (``src``, ``backend``) -- take only the first segment and
    every intra-project absolute import in such a layout is judged external
    by mistake, which is exactly the false positive this function exists to
    prevent. Collecting every segment can only ever widen
    ``project_packages``, never narrow it, so the remaining imprecision is
    bounded to the safe side: a project that scans a directory sharing a
    name with an installed third-party package would have *that* import
    judged "not provably external" here, and the name falls back to
    matching by spelling like before this function existed. That is the
    safer direction to be wrong in -- this rule already accepts the
    collision risk of matching by bare name at all (see
    ``check_await_in_boundary``), so understating "external" only widens
    that same, already-accepted risk a little further, where overstating it
    would instead take away the cross-module composed-call shape (``from
    .audit import record_failure``) this function exists to keep working.
    """
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        if node.level > 0 or not node.module:
            continue
        if node.module.split(".", 1)[0] in project_packages:
            continue
        for alias in node.names:
            if alias.name != "*":
                names.add(alias.asname or alias.name)
    return frozenset(names)


class ModuleIndex:
    """A module's functions, and which names in each hold a session or engine."""

    def __init__(
        self,
        tree: ast.Module,
        session_factories: frozenset[str] = frozenset(),
        type_aliases: Mapping[str, str] = MappingProxyType({}),
    ) -> None:
        # A module-level type alias (``AsyncDbSession = Annotated[AsyncSession,
        # Depends(...)]``) resolved to its root name, merged across every
        # scanned module by collect() *before* any ModuleIndex is built --
        # unlike inherited_attr_kinds, this cannot be patched in afterwards.
        # Fill methods run inside this very constructor, in one pass; by the
        # time they finish, a parameter's kind has already been decided, and
        # there is no raw annotation left to go back and re-examine.
        self.type_aliases = type_aliases
        # Decorator aliasing, resolved once per module from this module's
        # own imports -- see _decorator_name_bindings for why this is a
        # single-hop, per-module table rather than a tree-wide merge the
        # way type_aliases is.
        self.decorator_aliases, self.decorator_shadows = _decorator_name_bindings(tree)
        # Local names this module imports from provably outside the scanned
        # tree (``from ext_lib import send``) -- used only by rule 7's
        # bare-``Name`` exemption. Empty until collect() computes the run's
        # scanned-package set and fills it in, the same deferred-fill shape
        # inherited_attr_kinds uses, because "which packages did this run
        # scan" is only known once every file is discovered, not while a
        # single module's own tree is being read.
        self.externally_imported_names: frozenset[str] = frozenset()
        self.functions: list[FunctionInfo] = []
        self.module_kinds: dict[str, str] = {}
        self.attr_kinds: dict[str, dict[str, str]] = {}
        # Self-attributes assigned a session/engine in *other* modules, e.g. a
        # base class's __init__. Empty until collect() merges every scanned
        # module's attr_kinds together and hands the result back here --
        # until then, a self-attribute this module doesn't itself assign
        # resolves to "unknown" rather than guessing.
        self.inherited_attr_kinds: dict[str, str] = {}
        # class qualname -> self-attributes known specifically as
        # ``AsyncSession``, mirroring attr_kinds/inherited_attr_kinds for
        # rule 8's narrower evidence. module_kinds gets the same treatment
        # for a module-level session.
        self.module_async_names: set[str] = set()
        self.attr_async_kinds: dict[str, set[str]] = {}
        self.inherited_async_attrs: set[str] = set()
        # class qualname -> self-attributes this class assigns the result of a
        # *call* to (``self.session = SessionLocal()``). That is what makes a
        # class the owner of its own session, and it is why closing it in
        # another method of the same class is not rule 1's business.
        self.attr_created: dict[str, set[str]] = {}
        # class qualname -> every ``self.X`` this class assigns anywhere in
        # its own body, regardless of whether X's kind resolved to anything
        # at all -- unlike ``attr_kinds``, which only ever holds an entry
        # once a kind *did* resolve. Used by ``kind_of`` to tell "this class
        # assigned self.X to something we could not identify" from "this
        # class never mentions X" -- only the second should ever fall
        # through to the tree-wide ``inherited_attr_kinds`` map. See
        # ``kind_of``'s own comment for why the flat merge needs this.
        self.attr_assigned: dict[str, set[str]] = {}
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
            kind = _kind_from_annotation(param.annotation, self.type_aliases)
            if kind:
                fn.kinds[param.arg] = kind
            if _is_async_session_annotation(param.annotation, self.type_aliases):
                fn.async_names.add(param.arg)

    def _fill_assignments(self, fn: FunctionInfo) -> None:
        for node in ast.walk(fn.node):
            if isinstance(node, ast.AnnAssign):
                ann_kind = _kind_from_annotation(node.annotation, self.type_aliases)
                if ann_kind:
                    # The annotation is authoritative and explicit -- a
                    # ``session: Session = ...`` must not inherit async-ness
                    # from whatever the right-hand side happens to be.
                    kind = ann_kind
                    is_async = _is_async_session_annotation(
                        node.annotation, self.type_aliases
                    )
                else:
                    kind = self._value_kind(node.value, fn)
                    is_async = self._is_async_value(node.value, fn)
                self._record(fn, node.target, kind)
                self._record_creation(fn, node.target, node.value)
                self._record_async(fn, node.target, is_async)
                self._record_attr_assigned(fn, node.target)
            elif isinstance(node, ast.Assign):
                kind = self._value_kind(node.value, fn)
                is_async = self._is_async_value(node.value, fn)
                for target in node.targets:
                    self._record(fn, target, kind)
                    self._record_creation(fn, target, node.value)
                    self._record_async(fn, target, is_async)
                    self._record_attr_assigned(fn, target)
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
                    self._record_attr_assigned(fn, item.optional_vars)
                    self._record_async(
                        fn,
                        item.optional_vars,
                        self._is_async_value(item.context_expr, fn),
                    )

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

    def _record_attr_assigned(self, fn: FunctionInfo, target: ast.expr) -> None:
        """Note ``self.X = <anything>`` as this class having assigned X at
        all -- unlike :meth:`_record`, called regardless of whether X's
        kind resolved to ``SESSION``/``ENGINE``/``None``.

        This is the minus-the-call-only-filter counterpart to
        :meth:`_record_creation`'s walk, feeding a different question:
        not "did this class create its own session" but "did this class
        even mention this attribute." A class that assigns ``self.db`` to
        something this checker cannot identify (``db: MongoClient``, or
        any other unresolvable value) has still answered ``kind_of``'s
        question for its own ``self.db`` -- the answer is "unknown" -- and
        that answer must not be overridden by an unrelated class elsewhere
        in the scanned tree whose own, differently-typed ``self.db``
        happens to share the attribute name. See ``kind_of``'s own
        precedence check.
        """
        if (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and fn.class_qualname
        ):
            self.attr_assigned.setdefault(fn.class_qualname, set()).add(target.attr)

    def _fill_class_attr(self, stmt: ast.stmt, class_qualname: str) -> None:
        """A class-body annotation, e.g. ``session: Session``."""
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            kind = _kind_from_annotation(stmt.annotation, self.type_aliases)
            if kind:
                self.attr_kinds.setdefault(class_qualname, {})[stmt.target.id] = kind
            if _is_async_session_annotation(stmt.annotation, self.type_aliases):
                self.attr_async_kinds.setdefault(class_qualname, set()).add(
                    stmt.target.id
                )

    def _fill_module_level(self, stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
            ann_kind = (
                _kind_from_annotation(stmt.annotation, self.type_aliases)
                if isinstance(stmt, ast.AnnAssign)
                else None
            )
            if ann_kind:
                kind = ann_kind
                is_async = _is_async_session_annotation(
                    stmt.annotation, self.type_aliases
                )
            else:
                kind = self._value_kind(stmt.value, None)
                is_async = self._is_async_value(stmt.value, None)
            if not kind:
                return
            for target in targets:
                if isinstance(target, ast.Name):
                    self.module_kinds[target.id] = kind
                    if is_async:
                        self.module_async_names.add(target.id)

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

    def _record_async(self, fn: FunctionInfo, target: ast.expr, is_async: bool) -> None:
        """Mirrors :meth:`_record` for rule 8's narrower ``AsyncSession``
        evidence -- only ever adds, never records a negative, since "not
        known async" and "known sync" both mean the same thing to rule 8:
        stay silent.
        """
        if not is_async:
            return
        if isinstance(target, ast.Name):
            fn.async_names.add(target.id)
        elif (
            isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and fn.class_qualname
        ):
            self.attr_async_kinds.setdefault(fn.class_qualname, set()).add(
                target.attr
            )

    def _value_kind(
        self, value: ast.expr | None, fn: FunctionInfo | None
    ) -> str | None:
        if value is None:
            return None
        if isinstance(value, ast.Call):
            return _kind_from_call(value, self._session_factories)
        return self.kind_of(value, fn)

    def _is_async_value(self, value: ast.expr | None, fn: FunctionInfo | None) -> bool:
        """Does this expression resolve to a name/attribute already known to
        be an ``AsyncSession``?

        A call is never async evidence here -- a factory name
        (``SessionLocal()``) says nothing about which flavour of session it
        builds, so ``self.session = SessionLocal()`` leaves async-ness
        unknown rather than guessed. That is the same "fails toward silence"
        posture rule 8 takes everywhere else.
        """
        if value is None or isinstance(value, ast.Call):
            return False
        return self.is_async(value, fn)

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
                    if expr.attr in self.attr_assigned.get(fn.class_qualname, ()):
                        # This class assigned self.X itself, just not to
                        # anything this checker could identify (an
                        # unannotated parameter, a call to an unknown
                        # factory, a MongoClient, ...) -- the question is
                        # already answered, "unknown," and an unrelated
                        # class elsewhere in the scanned tree that also
                        # happens to assign a session or engine to an
                        # attribute of the same name must not override
                        # that answer. Without this check, the flat merge
                        # below is not harmless: it is
                        # session-vs-not-a-session and
                        # engine-vs-not-an-engine cross-contamination, not
                        # merely Session-vs-AsyncSession, and annotating
                        # the true type does not escape it -- ``_record``
                        # only ever writes an ``attr_kinds`` entry when a
                        # kind resolves, so a resolved-to-nothing
                        # annotation leaves no local entry to win here
                        # either.
                        return None
                # A base class in another module may have assigned this,
                # and this class never mentions the attribute at all --
                # the one case inherited_attr_kinds exists for. Flat across
                # the whole scanned tree, so two unrelated base classes
                # sharing an attribute name are still indistinguishable
                # here, but that residual collision is the one the class
                # above this comment does not reach: neither side ever
                # assigns the attribute itself, so there is no local
                # answer for either to be overridden.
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

    def is_async(self, expr: ast.expr, fn: FunctionInfo | None) -> bool:
        """Is this expression known specifically to be an ``AsyncSession``?

        Narrower than :meth:`kind_of`, and one-directional: ``False`` covers
        both "known to be a synchronous ``Session``" and "unresolvable",
        which rule 8 treats identically -- see ``_record_async``.

        Mirrors :meth:`kind_of`'s precedence exactly: a name or attribute the
        local scope already has an answer for (present in ``fn.kinds`` /
        ``attr_kinds[class_qualname]``, sync or async) is answered from that
        local record, never from the flat, tree-wide ``module_async_names`` /
        ``inherited_async_attrs``. Skipping that step would let one class's
        synchronous ``self.session`` inherit "async" from an unrelated class
        elsewhere in the same run that happens to use the same attribute
        name -- the same false positive this rule exists to not repeat, one
        level removed.
        """
        if isinstance(expr, ast.Name):
            if fn and expr.id in fn.kinds:
                return expr.id in fn.async_names
            return expr.id in self.module_async_names
        if isinstance(expr, ast.Attribute):
            if isinstance(expr.value, ast.Name) and expr.value.id == "self":
                if fn and fn.class_qualname:
                    local_kinds = self.attr_kinds.get(fn.class_qualname, {})
                    if expr.attr in local_kinds:
                        return expr.attr in self.attr_async_kinds.get(
                            fn.class_qualname, ()
                        )
                # A base class in another module may have assigned this --
                # unlike the branch above, there is no local record here to
                # take precedence over it.
                return expr.attr in self.inherited_async_attrs
            return False
        return False

    def is_async_receiver(self, call: ast.Call) -> bool:
        """Is ``x`` in ``x.method()`` known specifically to be an
        ``AsyncSession``? ``False`` if this isn't a method call.
        """
        if not isinstance(call.func, ast.Attribute):
            return False
        return self.is_async(call.func.value, self.owner_of(call))


def _decorator_names(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, str] = MappingProxyType({}),
    shadowed: frozenset[str] = frozenset(),
) -> set[str]:
    """The canonical name each of this function's decorators denotes.

    ``aliases``/``shadowed`` (a module's own :class:`ModuleIndex`
    attributes, ``decorator_aliases``/``decorator_shadows``) let an aliased
    import of ``transactional``/``independent_transaction`` resolve back to
    its real name -- see :func:`_decorator_name_bindings`. Every caller
    here is deciding whether a function carries a boundary, so leaving
    either argument at its default (as the handful of call sites that
    cannot reach a ``ModuleIndex`` do) degrades to the pre-alias behaviour:
    matching by literal spelling only.
    """
    names = set()
    for deco in fn.decorator_list:
        node = deco.func if isinstance(deco, ast.Call) else deco
        name = _resolve_decorator_name(node, aliases, shadowed)
        if name is not None:
            names.add(name)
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


def _is_write_boundary(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: Mapping[str, str] = MappingProxyType({}),
    shadowed: frozenset[str] = frozenset(),
) -> bool:
    """Is this a write boundary (``read_only=True`` is excluded)?

    ``read_only=True`` means the same thing on both decorators: writes raise
    ``BoundaryError`` instead of committing, so there is no transaction here
    for a swallowed exception to poison.

    ``aliases``/``shadowed`` resolve an aliased import the same way
    :func:`_decorator_names` does -- see :func:`_decorator_name_bindings`.
    """
    for deco in fn.decorator_list:
        node = deco.func if isinstance(deco, ast.Call) else deco
        name = _resolve_decorator_name(node, aliases, shadowed)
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


def _uses_savepoint(node: ast.With | ast.AsyncWith) -> bool:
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

    Both an ``ast.With`` and an ``ast.AsyncWith`` count, in either shape.
    ``AsyncSession.begin_nested()`` returns an async context manager, so
    ``async with`` is not an alternative spelling in the async world -- it
    is the *only* one. Both READMEs document this exemption
    ("wraps an explicit ``session.begin_nested()``") and rule 6's own fix
    line tells the reader to add one; missing ``async with`` here would
    make that documented escape a dead end for every async caller, not an
    edge case.
    """
    guarded: set[int] = set()

    # (1) the try's protected block contains a savepoint.
    for node in ast.walk(fn):
        if not isinstance(node, ast.Try):
            continue
        if any(
            isinstance(inner, (ast.With, ast.AsyncWith)) and _uses_savepoint(inner)
            for stmt in node.body
            for inner in ast.walk(stmt)
        ):
            guarded.add(id(node))

    # (2) the try sits inside a savepoint block.
    for node in ast.walk(fn):
        if isinstance(node, (ast.With, ast.AsyncWith)) and _uses_savepoint(node):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Try):
                    guarded.add(id(inner))

    return guarded


def _tree_wide_swallow_safe_names(
    indexes: Mapping[str, ModuleIndex],
) -> frozenset[str]:
    """The bare ``def`` name of every function, anywhere in the scanned
    tree, that carries **either** boundary decorator as a **write**
    boundary -- ``@transactional`` or ``@independent_transaction``,
    excluding ``read_only=True``, resolved through the same alias tables
    every other tree-wide harvest in this file uses.

    Used only by rule 6's exemption (see
    ``_try_swallows_only_a_declared_boundary``). Both decorators earn a
    place here for the same underlying reason, by two different
    mechanisms: an ``@independent_transaction`` call runs on its own,
    separate connection, so a failure inside it cannot poison the caller's
    transaction at all; a joined ``@transactional`` call runs on the
    *same* connection but inside a SAVEPOINT the decorator opens
    automatically, so a failure inside it rolls back to that savepoint,
    leaving the caller's own transaction intact -- confirmed against the
    real runtime (not just read from the decorator's docstring): the outer
    boundary commits normally and only the inner's own write is rolled
    back, with no ``PendingRollbackError`` at commit. Either way, the
    caller's session was never put in a failed state by *that specific
    call*, which is exactly what makes swallowing it safe and what makes
    this rule's ordinary message (``PendingRollbackError`` at commit, wrap
    it in ``session.begin_nested()``) false for both shapes.

    **Gated on write boundaries, matching rule 7's own gate
    (:func:`_tree_wide_boundary_names`), and for the same reason: this is
    a bare-spelling match, not a resolved call to an actual boundary** --
    see :func:`_names_a_declared_boundary` and
    ``check_swallow_in_boundary``'s own docstring for the collision this
    accepts even after gating. Read-only accessors are the shape most
    likely, in an ordinary codebase, to be named ``get``/``list``/
    ``fetch`` -- exactly the spellings an unrelated call with nothing to
    do with any boundary (an HTTP client's ``.get(...)``) is also likely
    to use. Left ungated, a try whose only calls are that unrelated
    ``.get(...)`` and a direct write to the boundary's own session (a real
    hazard, savepoint-protected by nothing) was silenced entirely by the
    accident that some read-only accessor elsewhere in the tree happens to
    share the spelling ``get`` -- with no boundary call anywhere in the
    try and nothing savepoint-protected. Gating removes that specific,
    foreseeable collision at the cost of narrowing real coverage: a
    read-only joined inner call, however it is reached -- ``self.orders.
    count()`` on the README's own ``OrderService`` just as much as a bare
    name ten lines away in the same file -- now keeps the ordinary finding
    when swallowed on its own, where before this round it did not. Pinned
    in both directions --
    see ``test_rule6_read_only_boundary_does_not_widen_the_swallow_
    exemption`` and ``test_rule6_write_boundary_still_widens_the_swallow_
    exemption`` in ``tests/check/test_rules_no_config.py``.
    """
    names: set[str] = set()
    for index in indexes.values():
        for fn in index.functions:
            if _is_write_boundary(
                fn.node, index.decorator_aliases, index.decorator_shadows
            ):
                names.add(fn.node.name)
    return frozenset(names)


def _touches_own_session_directly(
    stmts: list[ast.stmt], index: ModuleIndex
) -> bool:
    """Does any statement in this list call **any** method on a receiver
    *this* module's index resolves to a session -- not only a write?

    The exemption this guards has one premise: the only failure a try's
    protected block can raise is the declared boundary call's own, which is
    isolated from the caller's transaction (a savepoint for a joined call,
    a separate connection for an independent one). A direct call on the
    boundary's own session anywhere in the same block breaks that premise
    outright, regardless of whether the method writes -- that call runs on
    the boundary's own, un-savepointed transaction, so *its* failure is not
    isolated from anything and is exactly the failure rule 6 exists to
    catch.

    This used to check only a write (``SESSION_WRITE_CALLS`` plus Core-DML
    ``execute``), which missed the read half of the same premise:
    ``self.session.flush()`` with nothing pending to flush, or
    ``self.session.execute(select(...))``, can each fail and leave the
    outer transaction dead just as surely as a write can -- rule 6's
    message (``PendingRollbackError`` at commit) is literally true for
    both, and neither was previously enough to keep the exemption from
    firing. Narrowing the check to "was this call the boundary's own
    session, at all" removes that gap by construction: it no longer
    depends on enumerating which methods count.

    A second gap remains, in resolution rather than method: when
    ``index.kind_of_receiver`` cannot show a call's receiver to be the
    session at all -- an unannotated parameter, an untyped attribute
    reached through another attribute -- this function answers "no
    own-session call" and the exemption above may still fire, the same
    fail-toward-silence posture every unresolved receiver gets throughout
    this file. The escape is the same one those other cases already have:
    annotate the receiver, or add a suppression comment.
    """
    for stmt in stmts:
        for node in ast.walk(stmt):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            if index.kind_of_receiver(node) == SESSION:
                return True
    return False


def _try_swallows_only_a_declared_boundary(
    try_node: ast.Try, index: ModuleIndex, swallow_safe_names: frozenset[str]
) -> bool:
    """Is the failure this ``try`` protects against provably a call to a
    declared boundary -- joined or independent -- with no direct call on
    the boundary's own session anywhere in the same protected block?

    The premise: the only failure this try's protected block can raise is
    the declared boundary call's own, isolated from the caller's
    transaction by a savepoint (joined) or a separate connection
    (independent) -- either decorator makes the ordinary message false for
    this shape, since there is no ``PendingRollbackError`` waiting at
    commit for either, and ``session.begin_nested()`` around either call is
    redundant (the independent case never touches ``session`` at all; the
    joined case already has its own savepoint). See
    :func:`_tree_wide_swallow_safe_names` for the mechanism each decorator
    relies on.

    Both conditions are required, because either one on its own breaks the
    premise above: a try that calls a declared boundary *and* separately
    calls the boundary's own session directly -- read or write, it does not
    matter which -- is not made safe by the former. That direct call runs
    outside any savepoint, so its own failure is not isolated from
    anything and is exactly the hazard this rule exists to catch,
    regardless of what else the block happens to call. See
    :func:`_touches_own_session_directly`.
    """
    calls_a_boundary = any(
        isinstance(node, ast.Call)
        and _names_a_declared_boundary(
            node, swallow_safe_names, index.externally_imported_names
        )
        for stmt in try_node.body
        for node in ast.walk(stmt)
    )
    if not calls_a_boundary:
        return False
    return not _touches_own_session_directly(try_node.body, index)


def check_swallow_in_boundary(
    rel: str,
    tree: ast.AST,
    index: ModuleIndex,
    settings: Settings,
    swallow_safe_names: frozenset[str] = frozenset(),
) -> list[Violation]:
    """Rule 6 -- do not swallow a DB exception inside a write boundary.

    The catcher believes it moved past the failure quietly, but a failed
    transaction cannot be committed -- the moment the boundary tries to
    commit, it comes back to life as ``PendingRollbackError`` and climbs up to
    the caller. The place to swallow it is outside the boundary, in a public
    method.

    Two exemptions. ``with session.begin_nested():`` is the first -- a
    savepoint rolls the failure back to its own scope, leaving the session
    usable again.

    The second: a try block whose only call on its own session is *through*
    a **declared boundary** -- either decorator, and no other direct call
    on that session anywhere in the same block (see
    ``_try_swallows_only_a_declared_boundary``). This covers two distinct
    shapes with the same outcome:

    * ``@independent_transaction`` -- a separate connection, so a failure
      inside it never touches the boundary's own session at all.
    * a **joined inner** ``@transactional`` call -- the same connection,
      but inside a SAVEPOINT the decorator opens automatically, so a caught
      failure rolls back to that savepoint and leaves the caller's own
      transaction intact. This was the acceptance report's own claim
      ("the rule correctly exempts swallowing around a joined inner
      boundary"), and it turned out to describe a real outcome by the wrong
      mechanism: the report's own fixture happened to use a *narrow*
      ``except`` clause (e.g. a domain-specific exception), which
      ``_is_broad_handler`` already excludes for reasons unrelated to
      savepoints. Change that one fixture to ``except Exception`` (or any
      name in ``BROAD_EXCEPTION_NAMES`` -- ``SQLAlchemyError``,
      ``IntegrityError``, ``OperationalError`` are exactly what someone
      catching a failing inner service reaches for) and, before this fix,
      it fired -- on the README's own *Composing services* pattern.
      Confirmed against the real runtime, not just the decorator's
      documented behaviour: the outer boundary commits normally and only
      the inner's own write is rolled back, with no ``PendingRollbackError``
      at commit.

    For both shapes, the two things this rule's ordinary message asserts
    are false: the failure does **not** come back as ``PendingRollbackError``
    (there is no shared transaction left in a failed state for either
    mechanism to leave behind), and wrapping the call in
    ``session.begin_nested()`` would be redundant (the independent case
    never touches ``session`` at all; the joined case already has its own
    savepoint, opened by the decorator before this rule's advice could add
    a second one). Silence -- not a differently-worded finding -- is the
    honest answer for both: there is no version of this rule's warning that
    is true here, unlike an unresolved receiver (rules 1, 5, 7), where at
    least *one* reading of an ambiguous call might be the hazard.

    A try that swallows a declared boundary's failure *and* also calls its
    own session directly in the same block -- read or write, it makes no
    difference -- keeps the ordinary finding: that direct call runs outside
    any savepoint, so its own failure is exactly the hazard this rule
    exists to catch, unrelated to what else the block happens to call.

    **Matched by bare callee spelling, the same way rule 7's third
    exemption is** (see :func:`_names_a_declared_boundary`, shared by
    both): the call being swallowed is not known to be a boundary, only to
    share a name with one somewhere in the scanned tree. A local,
    undecorated ``def inner_write`` that happens to share a name with an
    unrelated boundary elsewhere, or an unresolvable receiver
    (``client.grant(...)``), reads as "safe to swallow" by this exemption
    even though neither is savepoint-protected or on a separate
    connection -- the same collision risk rule 7 accepts and documents at
    length, inherited here rather than re-argued. ``swallow_safe_names``
    is narrowed to write boundaries specifically (see
    :func:`_tree_wide_swallow_safe_names`) to remove the single highest-
    probability source of that collision -- a read-only accessor sharing a
    spelling with an unrelated call that has nothing to do with a
    boundary at all.
    """
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_write_boundary(
            fn, index.decorator_aliases, index.decorator_shadows
        ):
            continue

        guarded = _savepoint_guarded_tries(fn)
        for node in ast.walk(fn):
            if not isinstance(node, ast.Try) or id(node) in guarded:
                continue
            if _try_swallows_only_a_declared_boundary(
                node, index, swallow_safe_names
            ):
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


def _tree_wide_boundary_names(indexes: Mapping[str, ModuleIndex]) -> frozenset[str]:
    """The bare ``def`` name of every function, anywhere in the scanned
    tree, that carries a **write** boundary decorator -- ``@transactional``
    or ``@independent_transaction`` without ``read_only=True`` -- each
    module's own decorator aliases resolved first, the same way every other
    boundary-decorator check in this file does.

    Used only by rule 7's third exemption (see ``check_await_in_boundary``),
    for a receiver this checker cannot resolve to a type at all --
    ``self.orders.place(...)``, or ``AuditLog.record_failure(...)`` reached
    from a class this module never defines. Matched by bare name, not by
    qualname or a resolved receiver type, because a name is genuinely all an
    arbitrary injected attribute gives up to static analysis here: this
    checker traces a session and an engine by annotation and factory origin
    specifically, and building a second, parallel type-inference pass for
    "what class is ``self.orders``" would be a much larger feature than one
    rule's exemption justifies. See ``check_await_in_boundary`` for the
    collision risk this trade accepts and why it is accepted anyway.

    **Gated on ``_is_write_boundary``, not merely ``BOUNDARY_DECORATORS``,
    on purpose.** A ``read_only=True`` accessor is the shape most likely in
    an ordinary codebase to be named ``get``/``list``/``fetch`` -- exactly
    the spellings a genuinely external call (``await client.get(...)``) is
    also likely to use, so a read-only accessor is the highest-probability
    source of the collision this rule already accepts as a cost. Excluding
    it removes that specific, foreseeable class of collision at essentially
    no cost to the two README shapes this exemption exists for -- both
    ``OrderService.place`` and ``AuditLog.record_failure`` are writes.

    The trade is real, not free: a project that awaits a read-only boundary
    through an attribute this checker cannot type
    (``await self.readonly_repo.get(id)`` where ``get`` carries
    ``@transactional(read_only=True)`` on an unrelated class) will now see
    that call reported, where before this change it was silently exempt.
    Read-only or not, that call is still the boundary's own database work,
    not an external round trip -- so this is a real, if narrow, coverage
    loss, not merely a missed convenience. It was accepted anyway because
    the collision it closes off is common (any repository's read accessor)
    and the shape it newly flags is rare (a read-only boundary reached
    through an unresolvable receiver specifically); the escape for that
    rarer shape is the same one every other unresolved case here already
    has -- annotate the receiver, or a suppression comment.
    """
    names: set[str] = set()
    for index in indexes.values():
        for fn in index.functions:
            if not isinstance(fn.node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if _is_write_boundary(
                fn.node, index.decorator_aliases, index.decorator_shadows
            ):
                names.add(fn.node.name)
    return frozenset(names)


def _names_a_declared_boundary(
    call: ast.Call,
    boundary_names: frozenset[str],
    externally_imported_names: frozenset[str],
) -> bool:
    """Does this call's callee spelling match a write-boundary function
    somewhere in the scanned tree -- see :func:`_tree_wide_boundary_names`.

    An ``Attribute`` callee (``self.orders.place``, ``AuditLog.record_
    failure``) is matched purely by spelling -- the receiver's type is not
    knowable here at all, so bare-name matching is the only signal that
    exists (see ``check_await_in_boundary``'s docstring for the accepted
    collision risk that comes with it).

    A ``Name`` callee is different: unlike an arbitrary attribute chain, a
    bare name a module calls is either defined in that same module (already
    covered by the caller-nested/``self.<attr>``/module-level exemption in
    ``_same_module_helper``, which runs first) or brought in by an explicit
    import this checker can actually read. So a ``Name`` provably imported
    from outside the scanned tree (``externally_imported_names``, see
    :func:`_externally_imported_names`) is refused here even when its
    spelling matches -- this checker *knows* that name is not one of the
    project's own functions, so honouring the collision anyway would be
    strictly worse than the attribute case's unavoidable guess. A cross-
    module import this checker cannot rule out as external (a relative
    import, or an absolute one under a package this run scanned --
    ``from .audit import record_failure``) still matches by spelling, the
    same as an attribute -- that is a legitimate composed-call shape this
    exemption is meant to keep covering, not a gap.
    """
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr in boundary_names
    if isinstance(func, ast.Name):
        if func.id in externally_imported_names:
            return False
        return func.id in boundary_names
    return False


# Methods called on the boundary's own session whose awaited return value
# is an object with *its own* async methods, awaited again through a local
# variable (or inline) before this rule ever sees the second await:
#
# * ``stream()`` / ``stream_scalars()`` return an ``AsyncResult`` /
#   ``AsyncScalarResult`` -- SQLAlchemy's own idiom for reading a large
#   result set without loading it into memory at once, with async
#   ``.all()``/``.first()``/``.one()``/... on the returned object. This is
#   the boundary's own database work, not an external round trip.
# * ``connection()`` returns an ``AsyncConnection``, with an async
#   ``.execute()`` of its own. This *is* a hazard -- it bypasses the
#   session events the runtime guard is wired to -- but rule 5
#   (``raw-connection``) already names it correctly; a second finding here,
#   with rule 7's wrong explanation ("move the awaited call outside the
#   boundary"), is noise on the same line.
_SESSION_DERIVED_AWAIT_METHODS = frozenset({"stream", "stream_scalars", "connection"})


def _is_own_session_derived_call(
    call: ast.Call, index: ModuleIndex, methods: frozenset[str]
) -> bool:
    """Is ``call`` one of ``methods``, invoked on a receiver that resolves
    to the boundary's own session?
    """
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr in methods
        and index.kind_of_receiver(call) == SESSION
    )


def _own_session_derived_names(fn: FunctionInfo, index: ModuleIndex) -> frozenset[str]:
    """Local names bound to the awaited result of a call in
    ``_SESSION_DERIVED_AWAIT_METHODS`` on the boundary's own session --
    e.g. ``result = await self.session.stream(...)``.

    A later ``await result.all()`` cannot be judged by ``result``'s own
    *kind* -- an ``AsyncResult`` is not a session, so
    ``kind_of_receiver`` answers unresolved, not ``SESSION`` -- only by
    *where it came from*. Computed once per function here, as a one-hop
    taint local to rule 7's own question ("is this call the boundary's own
    database work"), rather than folded into :meth:`ModuleIndex.kind_of`:
    it must not change what any other rule believes ``result``'s type is
    -- ``result.close()``, if ever written, must still not become a
    ``manual-session-control`` finding, since ``result`` is not a session
    and closing it is not rule 1's business.

    Both ``ast.Assign`` (``result = await ...``) and ``ast.AnnAssign``
    (``result: AsyncResult = await ...``) count -- an explicit type
    annotation on the local is exactly what a reader reaches for to
    silence a false positive elsewhere in this file, and it must not be a
    dead end here: the annotation names ``AsyncResult``, not a session, so
    it could never have resolved through the ordinary session-annotation
    path regardless.
    """
    names: set[str] = set()
    for node in ast.walk(fn.node):
        if isinstance(node, ast.Assign):
            if index.owner_of(node) is not fn or len(node.targets) != 1:
                continue
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign):
            if index.owner_of(node) is not fn:
                continue
            target, value = node.target, node.value
        else:
            continue
        if not isinstance(target, ast.Name):
            continue
        if (
            isinstance(value, ast.Await)
            and isinstance(value.value, ast.Call)
            and _is_own_session_derived_call(
                value.value, index, _SESSION_DERIVED_AWAIT_METHODS
            )
        ):
            names.add(target.id)
    return frozenset(names)


def _is_own_session_derived_receiver(
    receiver: ast.expr, index: ModuleIndex, derived_names: frozenset[str]
) -> bool:
    """Is ``receiver`` -- the object an awaited call's method is invoked
    on -- either a local name already shown to come from the boundary's
    own session (``derived_names``, see :func:`_own_session_derived_names`),
    or the same shape written inline with no intermediate variable at all
    (``await (await self.session.stream_scalars(...)).all()``)?
    """
    if isinstance(receiver, ast.Name):
        return receiver.id in derived_names
    if isinstance(receiver, ast.Await) and isinstance(receiver.value, ast.Call):
        return _is_own_session_derived_call(
            receiver.value, index, _SESSION_DERIVED_AWAIT_METHODS
        )
    return False


def check_await_in_boundary(
    rel: str,
    tree: ast.AST,
    index: ModuleIndex,
    settings: Settings,
    boundary_names: frozenset[str] = frozenset(),
) -> list[Violation]:
    """Rule 7 -- inside an async boundary, only the boundary's own session may
    be awaited.

    A boundary holds a database connection for as long as it is open. Awaiting
    something else inside it -- an HTTP call, a queue publish, another
    service's coroutine -- holds that connection for the duration of the round
    trip. Under load the connection pool is exhausted by boundaries that are
    doing no database work at all.

    Until 1.0.0 this rule matched the *syntax* (@transactional on an
    ``async def``) because async was unsupported, so the proxy and the hazard
    coincided. They no longer do: the flagship feature of this release would be
    flagged out of the box. The rationale survives unchanged, so the rule is
    aimed at the hazard directly.

    Four exemptions. Two reuse machinery that already exists:

    * the boundary's own session -- ``kind_of_receiver()`` resolves it
    * a same-module helper reachable from a boundary --
      ``_qualnames_called_within_boundaries()``, the same exemption rule 2 uses

    The third is new, and it is what makes both of the README's own
    composition examples pass: **an awaited call whose callee name matches a
    function carrying a boundary decorator anywhere in the scanned tree** --
    a module-level function in another file, a method on an unrelated class,
    a ``@staticmethod``. ``await self.orders.place(...)`` (*Composing
    services*, the package's headline feature) and ``await
    AuditLog.record_failure(...)`` (a ``@staticmethod`` carrying
    ``@independent_transaction``) both resolve this way. Neither receiver's
    type is knowable here: ``self.orders`` was constructed and injected
    somewhere this checker never traces, and ``AuditLog`` is a class name
    this rule has no annotation or factory call to resolve, the way it does
    for a session.

    Matching by bare callee spelling rather than a resolved receiver type is
    deliberately coarse, and what it trades away is **per spelling and
    tree-wide, not per call site**: the moment any one function anywhere in
    the scanned tree carries a write boundary and is named, say, ``get``,
    *every* ``await *.get(...)`` inside *every* boundary in the whole
    project stops being reported by this exemption -- not only the one call
    that happens to reach that specific function. A project that also has a
    genuinely external ``client.get(...)`` call somewhere would see that
    call go unreported too, project-wide, for as long as the unrelated
    ``get`` boundary exists under either name. That collision only costs
    something once a real hazard and a headline feature share a spelling --
    and the alternative is the false-positive class this fix exists to end:
    one finding per composed service call and per ``@staticmethod`` audit
    writer, on every project that writes services as classes, which is
    exactly the shape the README teaches. ``_tree_wide_boundary_names``
    narrows the harvest to *write* boundaries specifically (excluding
    ``read_only=True``) to remove the single highest-probability source of
    this collision -- a read-only accessor is the shape most likely to be
    named ``get``/``list``/``fetch`` -- without touching either README
    shape, both of which are writes; see that function's own docstring for
    the coverage this costs and why it was accepted.

    The callee-name match itself also treats an ``ast.Attribute`` receiver
    (``self.orders.place``, ``AuditLog.record_failure`` -- a type this
    checker cannot resolve at all) differently from a bare ``ast.Name``
    receiver, which *is* resolvable: a same-module name is already handled
    by the second exemption above, and a name imported from provably
    outside the scanned tree (``from ext_lib import send``, see
    :func:`_externally_imported_names`) is refused even when its spelling
    collides, because this checker knows for certain that name is not one
    of the project's own functions. Only a name this checker cannot rule
    out as external -- a relative import, or an absolute one under a
    package this run scanned -- keeps matching by spelling; see
    :func:`_names_a_declared_boundary` for the full breakdown.

    The fourth covers a shape none of the above can see at all:
    ``result = await self.session.stream(select(Order))`` followed by
    ``await result.all()``. The first await's receiver is the session and
    is already exempt by the first bullet above; the second await's
    receiver, ``result``, is an ``AsyncResult`` -- not a session, so
    nothing in this file's normal receiver resolution can show it is safe.
    ``_own_session_derived_names()`` tracks it by *origin* instead of
    *kind*: a local bound to the awaited return of ``stream()``/
    ``stream_scalars()``/``connection()`` on the boundary's own session,
    resolved the same way whether written through an intermediate variable
    or chained inline (``await (await self.session.stream_scalars(...))
    .all()``). ``stream``/``stream_scalars`` are this rule's own database
    work -- SQLAlchemy's documented idiom for reading a large result set
    -- and ``connection()`` is exempted from *this* rule specifically
    because rule 5 (``raw-connection``) already names that hazard
    correctly; a second finding here, with this rule's wrong advice
    ("move the awaited call outside the boundary"), would be noise on the
    same line. Before this exemption existed, an async boundary that read
    a large result set the documented way -- until 1.0.0 the only async
    boundaries that existed were unusable by construction, so nobody
    could reach this -- was reported on the streaming read itself, with no
    annotation able to silence it, since the receiver is never the session
    to begin with.

    **What this fourth exemption does not reach.** A single-argument
    awaitable wrapper around a session call written inline --
    ``await asyncio.wait_for(session.execute(...), timeout=5)`` -- is a
    different shape: the outer call's own receiver is ``asyncio``, not the
    session, and the session call is unawaited *inside* the wrapper's
    argument list rather than awaited-and-reassigned. Recognising it would
    mean inspecting a call's arguments for a nested, unawaited session
    call under a fixed set of wrapper names (``wait_for``, ``shield``,
    ...) -- a materially different check, not a natural extension of the
    origin-tracking above -- so it is left unreported, same as before this
    exemption existed. Rare in practice, and defensible either way; noted
    rather than silently dropped.

    An await whose callee name matches *nothing* declared as a boundary
    anywhere in the scanned tree is unaffected by any of this and is still
    one finding, including when its receiver does not resolve at all
    otherwise. It is tempting to route that to ``unresolved-receiver``
    instead, the way rules 1 and 5 do, but the two cases are the same shape
    here: ``await httpx.post(url)`` and ``await other.call()`` are both
    ``Name.attr()``, and only a human -- or this rule's own tree-wide
    boundary-name check -- knows which is which. One finding whose advice
    covers both readings -- move it out, or annotate the receiver if it
    really is the session -- is honest about what the checker knows, and it
    still reports rather than misses on everything the new exemption does
    not reach.

    ``unresolved_allowlist`` is deliberately **not** consulted. An entry there
    means "confirmed not a session", which for this rule confirms the
    violation rather than excusing it. The escape for a genuine false
    positive is ``# txbound: ignore[external-await-in-boundary]``, written
    with the rule name glued directly to ``ignore`` and no line break
    between them -- a wrapped copy that turns the break into a space (or a
    second line) parses as a bare ``ignore`` naming no rule, which itself
    becomes a second finding (``unused-ignore``) on top of the one it
    failed to suppress.

    **What this does not cover.** A *synchronous* call inside an async boundary
    blocks the event loop, and the design that introduced this rule listed it
    as the same hazard. It is not reported here, because nothing in the AST
    distinguishes a blocking HTTP client from ``len(items)`` -- flagging every
    non-session synchronous call would report ordinary computation on nearly
    every line of every boundary. The decidable half of that hazard, a session
    call whose ``await`` was forgotten, is rule 8.
    """
    helpers = _qualnames_called_within_boundaries(index)
    out: list[Violation] = []
    for fn in index.functions:
        if not isinstance(fn.node, ast.AsyncFunctionDef):
            continue
        if not (
            BOUNDARY_DECORATORS
            & _decorator_names(
                fn.node, index.decorator_aliases, index.decorator_shadows
            )
        ):
            continue
        derived_names = _own_session_derived_names(fn, index)
        for node in ast.walk(fn.node):
            if not isinstance(node, ast.Await) or index.owner_of(node) is not fn:
                continue
            violation = _judge_await(
                rel, node, fn, index, helpers, boundary_names, derived_names
            )
            if violation is not None:
                out.append(violation)
    return out


def _judge_await(
    rel: str,
    node: ast.Await,
    fn: FunctionInfo,
    index: ModuleIndex,
    helpers: set[str],
    boundary_names: frozenset[str],
    derived_names: frozenset[str] = frozenset(),
) -> Violation | None:
    call = node.value
    # ``await some_coroutine_object`` has no receiver at all, so it cannot be
    # shown to be the session and is judged like any other unresolved await.
    if isinstance(call, ast.Call):
        if index.kind_of_receiver(call) == SESSION:
            return None
        if _same_module_helper(call, fn, index, helpers) is not None:
            return None
        if _names_a_declared_boundary(
            call, boundary_names, index.externally_imported_names
        ):
            return None
        if isinstance(
            call.func, ast.Attribute
        ) and _is_own_session_derived_receiver(
            call.func.value, index, derived_names
        ):
            return None
    # The callee alone, not the whole call -- the arguments are noise in a
    # one-line finding, and ``httpx.post`` is what the reader has to act on.
    awaited = _receiver_text(call.func if isinstance(call, ast.Call) else call)
    return Violation(
        rel,
        node.lineno,
        "external-await-in-boundary",
        f"{fn.qualname}() awaits {awaited}, which is not its own session, "
        "inside a boundary. The database connection is held open for the whole "
        "round trip.",
        "move the awaited call outside the boundary and pass its result in.",
        "if it is database work, do it through the boundary's session.",
        f"if {awaited} *is* the boundary's session, annotate it (e.g. "
        "session: AsyncSession) so this check can tell.",
    )


def _unawaited_session_call_problem(method: str) -> str:
    """The ``problem`` line for a discarded ``AsyncSession`` coroutine --
    ``flush()`` gets its own wording because its actual failure mode is not
    the one every other method in ``ASYNC_SESSION_COROUTINE_METHODS`` has.

    For ``execute()``, ``delete()``, ``merge()``, a ``get``/``scalar``/
    ``stream`` read, or ``run_sync()``, this call is the *only* path to
    whatever it does -- an unawaited coroutine's body never runs at all
    (that is what makes a coroutine a coroutine), so no SQL is emitted for
    that call and nothing it would have done happens. "The write is lost"
    is exactly true there.

    ``flush()`` is different: measured empirically (``scenarios/s9_final.py``
    in the acceptance run -- ``HTTP 200 {'id': -1}``, but the row *was* in
    the database), an unawaited ``flush()`` still lets the write through,
    because ``session.add()``/``session.delete()`` already queued the
    pending state *synchronously*, before this call, and the boundary's own
    commit flushes whatever is still pending regardless of whether this
    specific ``flush()`` ever ran. What actually breaks is this call's own
    job -- assigning a generated primary key, or raising a flush-time error
    here instead of at commit -- not the row landing in the table. Reusing
    the other methods' wording here would send the reader hunting for a
    missing row that is right there, so this one names the real failure
    instead: the value the function returns, or an error surfacing later
    than expected, not a lost write.
    """
    if method == "flush":
        return (
            "session.flush() is missing its await, so this specific call "
            "never runs. If a write was already queued through "
            "session.add()/session.delete() earlier in this boundary, the "
            "boundary's own commit still flushes and saves it -- what is "
            "lost is this call's own job: a generated primary key not "
            "being back yet, or a flush-time error surfacing at commit "
            "instead of here."
        )
    return (
        f"session.{method}() is missing its await, so it never runs. No "
        "SQL is emitted, nothing raises, and the write is lost while the "
        "caller sees success."
    )


def check_unawaited_session_call(
    rel: str, tree: ast.AST, index: ModuleIndex, settings: Settings
) -> list[Violation]:
    """Rule 8 -- a session call inside an async function whose await was
    forgotten.

    ``AsyncSession.execute()`` returns a coroutine. Without ``await`` no SQL is
    emitted, no event fires, the boundary commits an empty transaction and the
    caller sees success. The runtime guard cannot see this: there is no
    statement for it to observe. It is the same silent-write-loss shape as a
    boundary on an ``async def``, and static analysis is the only place it can
    be caught.

    Three conditions, all required. The call must sit inside an ``async def``
    -- in a synchronous function the same line is an ordinary call that runs.
    Its receiver must resolve **specifically to an ``AsyncSession``**, not
    merely a session: a synchronous ``Session``'s ``delete``/``flush``/
    ``refresh`` return ``None`` and have already run, so an unawaited call on
    one is the normal way to write that line, and every other rule's
    deliberate ``Session``/``AsyncSession`` conflation would misreport it as
    this defect if reused here (see :func:`_is_async_session_annotation`).
    And its result must be **discarded** -- an expression statement, not
    awaited (an awaited call is an ``Await`` node, never an ``Expr`` holding a
    ``Call``) and not assigned, since binding a coroutine to a name to await
    it later is deliberate.

    Unlike rules 1 and 5, which report an unresolved receiver
    (``unresolved-receiver``) rather than let it pass unchecked, this one
    fails toward silence: a receiver the index cannot show to be specifically
    an ``AsyncSession`` -- whether it is unresolvable, or is confidently a
    synchronous ``Session`` -- produces no finding rather than a false one.
    The alternative -- flagging every discarded call in the codebase -- is
    not a check anyone would keep switched on.

    **What this does not cover.** A session opened straight from a factory
    call -- ``db = AsyncSessionLocal()`` or ``async with AsyncSessionLocal()
    as db:`` -- is invisible to this rule: :meth:`ModuleIndex._is_async_value`
    never treats a call's return value as async evidence, because a factory
    name alone (``SessionLocal``, ``AsyncSessionLocal``, or anything listed in
    ``settings.session_factories``) says nothing about which flavour of
    session it builds. This is not a regression -- before this narrowing
    existed, that same factory-created receiver was flagged indiscriminately,
    including when the factory was synchronous, which is exactly the false
    positive this rule now avoids elsewhere. It is a real gap in coverage,
    not merely a cosmetic one, and it is left open on purpose rather than
    grown into a second configuration surface (e.g. an
    ``async_session_factories`` setting) inside a fix.
    """
    out: list[Violation] = []
    for fn in index.functions:
        if not isinstance(fn.node, ast.AsyncFunctionDef):
            continue
        for node in ast.walk(fn.node):
            if not isinstance(node, ast.Expr) or index.owner_of(node) is not fn:
                continue
            call = node.value
            if not isinstance(call, ast.Call) or not isinstance(
                call.func, ast.Attribute
            ):
                continue
            method = call.func.attr
            if method not in ASYNC_SESSION_COROUTINE_METHODS:
                continue
            if index.kind_of_receiver(call) != SESSION or not index.is_async_receiver(
                call
            ):
                continue
            out.append(
                Violation(
                    rel,
                    call.lineno,
                    "unawaited-session-call",
                    _unawaited_session_call_problem(method),
                    f"add await: await session.{method}(...).",
                    "the runtime guard cannot catch this -- there is no "
                    "statement for it to observe.",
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
    5, 6, 7, 8), not just the write-boundary check this originally guarded.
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


def _call_chain_root(call: ast.expr) -> ast.Call | None:
    """Walk down through chained ``.method()`` calls to the innermost call
    whose own ``func`` is a bare name -- e.g. ``insert(Order).values(id=1)
    .returning(Order.id)`` -> the ``insert(Order)`` call.

    Method chaining (``.values()``, ``.where()``, ``.returning()``, ...) is
    the normal way to write a Core construct or a ``text()`` statement, and
    every one of those chained calls is itself an ``ast.Call`` whose own
    ``func`` is an ``ast.Attribute``, not the construct's name -- reading
    only the outermost call's ``func.attr`` finds ``"values"``, not
    ``"insert"``. A bare, unchained call (``delete(Order)``) already has its
    own name at the top and returns unchanged.
    """
    while isinstance(call, ast.Call):
        func = call.func
        if isinstance(func, ast.Name):
            return call
        if isinstance(func, ast.Attribute):
            call = func.value
            continue
        return None
    return None


# Leading keywords that make a hand-written ``text()`` statement a write.
# The *set* is shared with ``txbound._guard.is_text_write``'s own
# ``_TEXT_WRITE_KEYWORDS`` -- duplicated rather than imported, since this
# checker must not import SQLAlchemy (and importing ``_guard`` would pull it
# in transitively) -- but the classification built on top of it is not the
# same. The runtime guard's *primary* classifier is the opposite test,
# ``head not in _TEXT_READ_KEYWORDS`` (unknown counts as a write); this set
# is consulted there only inside that function's dedicated ``WITH`` branch,
# to decide whether a common table expression is data-modifying. This
# module's own classifier (:func:`_is_text_write_literal`) uses this same
# set the other way around, as its *only* test -- a leading keyword *in*
# this set is a write, everything else, including an unrecognised one, is
# silent. See that function's docstring for why the direction is
# deliberately inverted here.
_TEXT_WRITE_KEYWORDS = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE"})


def _is_text_write_literal(call: ast.Call) -> bool:
    """Is this ``text(...)`` call's first argument a string literal whose
    leading keyword is a write?

    Only a plain string literal (``ast.Constant``) is inspected -- an
    f-string, a variable, or a concatenation assembles the SQL at runtime
    and is invisible to static analysis, the same "can't see past a
    non-literal" limit ``insert()``/``update()``'s own table argument
    already has for this rule. That gap is silent, not reported, which
    matches this rule's existing posture everywhere else it cannot see
    through a non-literal value.

    Deliberately narrower than the runtime guard, in the opposite
    direction: ``txbound._guard.is_text_write``'s primary classifier treats
    an unrecognised leading keyword as a write (``head not in
    _TEXT_READ_KEYWORDS``), because with the whole statement in hand at run
    time, the cost of a miss is silent data loss, and that risk is worth
    eating some false positives to avoid. A static check has the opposite
    balance -- there is no data at stake in a miss here, only a finding,
    and the runtime guard remains the backstop for every text statement
    this rule does not recognise -- so this function inverts the test
    entirely: only a keyword *in* ``_TEXT_WRITE_KEYWORDS`` is a write, and
    everything else is silent, to avoid breaking CI on an ordinary read
    (``SHOW``, ``VACUUM``) this list has not been taught.

    A leading ``WITH`` is a **known write shape**, not a read this
    function is silent on by accident -- a data-modifying CTE
    (``WITH x AS (...) INSERT ...``) is exactly what the runtime guard's own
    dedicated ``WITH`` branch exists to catch, by scanning the whole
    statement for a write keyword rather than just its first word. This
    function does not attempt that: reading only the leading keyword would
    call every ``WITH`` a non-write, missing an unambiguous case, and this
    checker chose not to duplicate the guard's whole-statement scan for one
    keyword. The gap is deliberately left to the runtime guard, which
    already handles it correctly; it is named here as a known write shape
    this rule does not see, not filed alongside genuinely ambiguous
    keywords this list simply has not learned yet.

    One more gap in the same direction, also left to the runtime guard:
    this function does not strip leading SQL comments the way
    ``txbound._guard._strip_leading_noise`` does, so
    ``text("-- note\\nINSERT INTO orders ...")`` reads its leading "word"
    as ``--``, not ``INSERT``, and is silent where the guard still fires.
    """
    if not call.args:
        return False
    first = call.args[0]
    if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
        return False
    sql = first.value.strip()
    if not sql:
        return False
    head = sql.split(None, 1)[0].upper().lstrip("(")
    return head in _TEXT_WRITE_KEYWORDS


def _is_write_via_execute(call: ast.Call) -> bool:
    """Is ``call`` a ``session.execute(...)`` given a write as its
    argument -- a Core ``insert()``/``update()``/``delete()`` construct,
    however it is chained (``insert(Order).values(...)``), or a ``text(...)``
    call whose literal SQL leads with a write keyword?
    """
    if not call.args:
        return False
    root = _call_chain_root(call.args[0])
    if root is None:
        return False
    name = root.func.id  # type: ignore[union-attr]  # guaranteed ast.Name
    if name in CORE_DML_CONSTRUCTS:
        return True
    if name == "text":
        return _is_text_write_literal(root)
    return False


def _same_module_helper(
    call: ast.Call,
    fn: FunctionInfo,
    index: ModuleIndex,
    helpers: set[str],
) -> str | None:
    """Resolve a same-module call's target -- a bare name matched against a
    function nested in the caller itself or a module-level function,
    ``self.<attr>`` matched against a method of this call's own class -- and
    return its qualname if it is a member of ``helpers``, else ``None``.

    A bare name checks the caller-nested qualname first, then the
    module-level one: ``async def _inner(): ...`` followed by ``await
    _inner()`` inside the same boundary is real Python scoping (the nested
    def shadows any module-level function of the same name), and this rule
    would otherwise report an inline helper's own database work as an
    external await.

    ``index`` is not consulted here (class membership comes from ``fn``
    alone); it is threaded through because both call sites already hold it
    and passing it keeps the signature stable if a future resolution needs it.

    One copy shared by two callers that used to each resolve this inline:
    :func:`_qualnames_called_within_boundaries` calls it with every qualname
    the module defines, to build the call graph in the first place; rule 7's
    ``_judge_await`` calls it with the reachable-from-a-boundary subset of
    that graph, to decide its helper exemption. Two copies of "how does a
    same-module call resolve" is exactly the kind of thing that drifts.
    """
    func = call.func
    if isinstance(func, ast.Name):
        candidates = [f"{fn.qualname}.{func.id}", func.id]
    elif (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "self"
        and fn.class_qualname
    ):
        candidates = [f"{fn.class_qualname}.{func.attr}"]
    else:
        return None
    return next((c for c in candidates if c in helpers), None)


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
    # Every qualname the module defines -- a bare name only ever matches a
    # module-level function or one nested in the caller itself (both of which
    # _same_module_helper tries), a ``self.<attr>`` only ever matches a method
    # of the caller's own class, so passing the unfiltered set here costs
    # nothing extra: no other qualname shape could equal either candidate.
    all_qualnames = set(by_qualname)

    def targets(fn: FunctionInfo) -> set[str]:
        found: set[str] = set()
        for node in ast.walk(fn.node):
            if not isinstance(node, ast.Call) or index.owner_of(node) is not fn:
                continue
            candidate = _same_module_helper(node, fn, index, all_qualnames)
            if candidate is not None:
                found.add(candidate)
        return found

    calls = {fn.qualname: targets(fn) for fn in index.functions}

    frontier: set[str] = set()
    for fn in index.functions:
        names = _decorator_names(
            fn.node, index.decorator_aliases, index.decorator_shadows
        )
        if BOUNDARY_DECORATORS & names:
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
        names = _decorator_names(
            fn.node, index.decorator_aliases, index.decorator_shadows
        )
        if BOUNDARY_DECORATORS & names:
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

    Decorator resolution goes through ``index.decorator_aliases`` /
    ``decorator_shadows`` the same as every other rule that looks for
    ``BOUNDARY_DECORATORS`` -- an aliased import
    (``from txbound.asyncio import independent_transaction as
    aio_independent``) must not hide a real hazard behind the rename that
    made rule 2's false positive on the same function go away.
    """
    model_names = _orm_model_names(settings)
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        names = _decorator_names(
            fn, index.decorator_aliases, index.decorator_shadows
        )
        if "independent_transaction" not in names:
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

    The five rules that need no configuration (1, 5, 6, 7 and 8) run over every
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
    any rule sees a path -- so it suppresses every rule (1 through 8), not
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

    # Type aliases are gathered across every parsed module before any
    # ModuleIndex is built -- see _module_level_type_aliases for why this
    # cannot wait until after construction the way inherited_attr_kinds does.
    # The README's own layout defines an alias in one file (deps.py) and uses
    # it in another (routes.py), so a same-module-only table would fix
    # nothing for the shape that prompted this.
    #
    # But the merged table is not handed to every module as-is: each module
    # only gets the entries for names it actually imports (via
    # _imported_names), plus its own locally-defined aliases. A module that
    # binds a name itself -- a class, a function, an ordinary assignment --
    # never imports anything under that name, so it is never eligible to
    # receive the merged table's unrelated entry for the same name from some
    # other module it has never heard of. This is the same local-wins
    # precedence ModuleIndex.is_async needed two rounds before this one,
    # applied to a tree-wide table one step earlier, before construction
    # rather than at lookup time.
    #
    # A residual collision remains: two modules defining a type alias under
    # the same name resolve, for every *importer* of that name, to whichever
    # definition sorts last in file order -- scoping only stops the alias
    # from reaching a module that never imported it at all, not from picking
    # the wrong one of two colliding definitions a module legitimately did
    # import. The two colliding definitions need not even agree on SESSION
    # vs ENGINE: ``X = AsyncSession`` in one module and ``X = Engine`` in
    # another give different, and differently wrong, answers depending on
    # file-sort order alone. Real per-origin resolution would mean tracing
    # which import statement brought a name in back to the specific module
    # that defined it, which this checker does not attempt; an alias name
    # reused across unrelated modules for genuinely different types is left
    # as a known limitation.
    #
    # A second, narrower limitation: ``import app.deps`` followed by
    # ``db: app.deps.AsyncDbSession`` (a dotted attribute, not a name this
    # import statement binds) does not resolve, for the reason
    # ``_imported_names`` states directly -- ``import a.b`` binds the
    # top-level name ``a``, and there is no alias to look up under a dotted
    # module path, only under a name a ``from ... import`` actually brought
    # in. This degrades to silence, consistent with the rest of this
    # feature's posture, and is a known gap rather than a bug.
    # Every directory path segment of every scanned file -- e.g. {"src",
    # "app", "services"} for "src/app/services/orders.py" -- used by
    # _externally_imported_names as a heuristic for "is this absolute
    # import's top-level component part of the project this run scanned".
    # Computed here, once, from the files collect() actually parsed, rather
    # than from settings.scan_roots/entrypoint_roots directly: a root can
    # itself be a nested path (a src-layout, or a sub-package), and this
    # run's real evidence for "what did we scan" is the parsed file set,
    # not the configured root strings.
    #
    # Every segment, not just the first: a src-layout ("src/app/services/
    # orders.py") or a monorepo root ("backend/app/services/orders.py")
    # means the package an absolute import actually names ("app") is not
    # the scanned root's own leading segment ("src", "backend") at all.
    # Taking only the first segment made every intra-project absolute
    # import in such a layout read as external -- overstating "external",
    # which is the one direction this heuristic's own docstring says must
    # not happen, since it takes away the cross-module composed-call shape
    # this machinery exists to keep working. Collecting every segment can
    # only ever add names to this set, never remove one -- so it can only
    # move a judgement from "external" towards "not provably external",
    # the safe direction, never the other way.
    project_packages = frozenset(
        part for rel in parsed for part in rel.split("/")[:-1]
    )

    own_aliases: dict[str, dict[str, str]] = {}
    imports: dict[str, dict[str, str]] = {}
    merged_aliases: dict[str, str] = {}
    for rel, tree in parsed.items():
        own_aliases[rel] = _module_level_type_aliases(tree.body)
        imports[rel] = _imported_names(tree)
        merged_aliases.update(own_aliases[rel])

    for rel, tree in parsed.items():
        scoped_aliases = {
            local: merged_aliases[origin]
            for local, origin in imports[rel].items()
            if origin in merged_aliases
        }
        scoped_aliases.update(own_aliases[rel])
        # Close each entry's *value* transitively over the tree-wide table --
        # a chain crossing three files (``ChainTwo -> ChainOne ->
        # AsyncSession``, defined in three different modules) must resolve in
        # full. Scoping above only pulled ``ChainOne`` in as this module's
        # value for ``ChainTwo``; ``ChainOne`` itself is never a name this
        # module imported, so it must never become a key here -- only the
        # value ``ChainTwo`` maps to is followed further, through the full,
        # unscoped ``merged_aliases``, using the same cycle-guarded walk
        # ``_resolve_alias_root_name`` already does for a same-module chain.
        scoped_aliases = {
            local: _resolve_alias_root_name(value, merged_aliases)
            for local, value in scoped_aliases.items()
        }
        indexes[rel] = ModuleIndex(tree, settings.session_factories, scoped_aliases)
        indexes[rel].externally_imported_names = _externally_imported_names(
            tree, project_packages
        )

    # A self-attribute's session/engine may be assigned by a base class
    # living in another module. Merge every scanned module's attr_kinds into
    # one map, then hand it back to each index before running the checks
    # below -- gathered across the whole scanned tree, not just the file
    # currently being checked.
    inherited: dict[str, str] = {}
    for index in indexes.values():
        for attrs in index.attr_kinds.values():
            inherited.update(attrs)
    # Same merge for rule 8's narrower evidence -- without it, a base class's
    # ``self.session: AsyncSession`` assigned in one module would leave a
    # subclass in another module unable to tell its inherited session is
    # async, and rule 8 would go silent on it for a reason that has nothing
    # to do with the receiver actually being unknown.
    inherited_async: set[str] = set()
    for index in indexes.values():
        for attrs in index.attr_async_kinds.values():
            inherited_async.update(attrs)
    for index in indexes.values():
        index.inherited_attr_kinds = inherited
        index.inherited_async_attrs = inherited_async

    # Rule 7's third exemption (see check_await_in_boundary) needs to know
    # which bare names carry a boundary decorator anywhere in the scanned
    # tree, not just the module currently being checked -- a composed
    # service's class, or a @staticmethod audit writer, routinely lives in
    # a different file from the boundary that awaits it.
    boundary_names = _tree_wide_boundary_names(indexes)
    # Rule 6's swallow exemption needs the same reach -- the boundary being
    # swallowed, joined or independent, routinely lives in its own module.
    swallow_safe_names = _tree_wide_swallow_safe_names(indexes)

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
        out.extend(
            check_swallow_in_boundary(
                rel, tree, index, settings, swallow_safe_names
            )
        )
        out.extend(
            check_await_in_boundary(rel, tree, index, settings, boundary_names)
        )
        # Rule 8 needs no boundary at all -- a discarded coroutine is just as
        # lost in a plain function as in one carrying @transactional (see
        # test_it_fires_outside_a_boundary_too), so scoping it to scan_roots
        # would be even less defensible than it would be for 6 and 7.
        out.extend(check_unawaited_session_call(rel, tree, index, settings))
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
