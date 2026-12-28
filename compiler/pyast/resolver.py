from __future__ import annotations

from enum import Enum
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace

import codegen.param as cg_p
import codegen.ops as cg_o

import pyast.statement as s
import pyast.typespec as t
from parsing.parselib import Error


@dataclass(frozen=True)
class Findings[T]:
    """A found set plus whether that set is COMPLETE — whether the search saw
    everything it needed to. Every `find` over a resolver returns one of these,
    and a name is only ever committed to a candidate from a *complete* bag: an
    incomplete one may still be missing the candidate that should win, once the
    thing that blocked the search (a NamedSpec
    encountered anywhere along the way) resolves on a later compile pass.

    Combining bags with `+` unions the items and ANDs completeness — a result is
    complete only when every part that fed it was. This is also the value type
    of the `Statements` by-name index. Two shared empties cover the common ends:
    `EMPTY` (nothing found, and that is the whole story) and `INCOMPLETE`
    (nothing found *yet* — the search was blocked, so absence proves nothing)."""
    items: tuple[T, ...] = ()
    complete: bool = True

    def __add__(self, other: "Findings[T] | Iterable[T]") -> "Findings[T]":
        if isinstance(other, Findings):
            return Findings(self.items + other.items, self.complete and other.complete)
        return Findings(self.items + tuple(other), self.complete)

    def __radd__(self, other: "Iterable[T]") -> "Findings[T]":
        return Findings(tuple(other) + self.items, self.complete)

    def __iter__(self): return iter(self.items)
    def __len__(self) -> int: return len(self.items)
    def __getitem__(self, index): return self.items[index]
    def __bool__(self) -> bool: return bool(self.items)


# A Findings is a sequence of its items (with completeness riding alongside), so the
# many `match resolver.find_*(): case [x]:` sites treat it exactly as they did
# the old list. Registering it keeps those sequence patterns working.
Sequence.register(Findings)


# The shared empties (see Findings): found-nothing-and-that's-final vs found-nothing-
# -yet-because-blocked. Everything else is built by `+`-ing bags together.
EMPTY: Findings = Findings((), True)
INCOMPLETE: Findings = Findings((), False)


@dataclass(frozen=True)
class OperationBundle:
    stack_vars: tuple[cg_p.StackVariable, ...] = ()
    operations: tuple[cg_o.Operation, ...] = ()
    result_var: cg_p.RValue|None = None
    # `[tail]`-loop back-edges produced while generating this subtree: each is
    # `(recur-exit label, per-parameter phi-input vars)`, flowing up to the
    # enclosing LoopExpression which consumes them to build its head Phi. The
    # referenced names embed the mangled ('@'-bearing) function name, so they
    # are path-immune (with_prefix leaves them alone) and need no renaming.
    recur_sources: tuple[tuple[str, tuple[cg_p.RValue, ...]], ...] = ()
    # `return`-statement block exits produced while generating this subtree:
    # each is `(exit label, value)` for one ReturnStatement, flowing up to the
    # enclosing BlockExpression which consumes them into its end Phi. The names
    # embed the block's '@'-bearing tag, so they are path-immune exactly like
    # recur_sources. `value` is None for a `return` in a unit-typed block.
    exit_sources: tuple[tuple[str, cg_p.RValue | None], ...] = ()

    def with_prefix(self, prefix: str|int) -> OperationBundle:
        """Mark this bundle as living at structural path component `prefix`
        relative to the surrounding bundle. Every internal StackVariable and
        Label name gets `{prefix}/` prepended; externally-qualified names
        (containing '@') and `this` are left alone.

        The prefix is a *position*, not a counter. The same AST shape
        composed the same way produces the same names — no monotonic
        counter threads through generation. Integer prefixes are accepted
        for backward compatibility with call sites that previously passed
        position-as-int; they are rendered without further decoration.
        """
        if isinstance(prefix, int):
            prefix = str(prefix)
        if not prefix:
            # Empty prefix is a no-op: callers that previously passed "" to
            # collapse path structure into a flat `uvar_N` sequence are now
            # explicitly opting out of any structural mark.
            return self

        def attach(name: str) -> str:
            if "@" in name or name == "this":
                return name
            return f"{prefix}/{name}"

        var_renames = {sv.name: attach(sv.name) for sv in self.stack_vars}
        label_renames = {op.name: attach(op.name) for op in self.operations if isinstance(op, cg_o.Label)}
        renames = var_renames | label_renames
        if not renames:
            return self
        return OperationBundle(
            stack_vars=tuple(sv.rename_vars(renames) for sv in self.stack_vars),
            operations=tuple(op.rename_vars(renames) for op in self.operations),
            result_var=self.result_var and self.result_var.rename_vars(renames),
            recur_sources=self.recur_sources,   # path-immune; carried through
            exit_sources=self.exit_sources)     # path-immune; carried through

    def __add__(self, other: OperationBundle) -> OperationBundle:
        return OperationBundle(
            self.stack_vars + other.stack_vars,
            self.operations + other.operations,
            other.result_var,
            self.recur_sources + other.recur_sources,
            self.exit_sources + other.exit_sources)


class ResolvedScope(Enum):
    GLOBAL = 1
    MEMBER = 2
    LOCAL  = 3
    TRAIT  = 4   # Found an interface member that must be treated as a trait reference during lowering


@dataclass(frozen=True)
class Resolved[T]:
    unique_name: str
    statement: T
    scope: ResolvedScope
    trait_scope: t.TypeSpec|None = None     # We need this for mapping local types to target class types
    owner_class: s.ClassStatement|None = None    # We need this for the generic type declarations
    # Placeholder names owned by the GENERIC `[ambient]` instance whose
    # interface pattern produced this candidate (the instance's T in
    # Sized<List<T>>). The use site may bind them, from the argument or the
    # expected type — the same rule as a generic function candidate's own
    # type params. Empty for every other provenance; caller placeholders
    # reaching a candidate through trait_scope stay strict.
    instance_params: tuple[str, ...] = ()


class Resolver:
    def find_type(self, name: str) -> "Findings[Resolved[s.TypeStatement]]":
        return EMPTY

    def find_enum(self, root_name: str) -> "s.EnumStatement | None":
        """The enum declaration `root_name` names, or None when it does not
        name exactly one enum."""
        found = self.find_type(root_name)
        if len(found) == 1 and isinstance(found[0].statement, s.EnumStatement):
            return found[0].statement
        return None

    def is_complex_root(self, root_name: str) -> bool:
        # DERIVED is_complex (identity vs state): overridden by ResolverRoot
        # with the lazily-computed breaker analysis; an empty resolver has no
        # enum graph, so nothing is complex.
        return False

    def is_boxed_leaf(self, root_name: str, leaf_name: str) -> bool:
        # DERIVED per-leaf threshold decision (the enum-encoding principle):
        # overridden by ResolverRoot; an empty resolver boxes nothing.
        return False

    def derives_equality(self, enum_name: str) -> bool:
        # Whole-program derived-equality analysis: overridden by ResolverRoot;
        # an empty resolver has no program, so nothing derives.
        return False

    def merged_members(self, class_name: str):
        # Overridden by ResolverRoot with the per-pass merged member table;
        # an empty resolver resolves no classes (None = incomplete).
        return None

    def find_data(self, name: str) -> "Findings[Resolved[s.DataStatement]]":
        return EMPTY

    # The root's scope-filtered bare-name answers (see Statements._bare_*):
    # what querying "ns::bare" for each in-scope namespace produced, without
    # the per-namespace root round trips. Scope layers call this instead of
    # looping; only the root has anything to say.
    def find_type_under(self, bare: str, scopes: tuple) -> "Findings":
        return EMPTY

    def find_data_under(self, bare: str, scopes: tuple) -> "Findings":
        return EMPTY

    def get_traits(self) -> list[s.LetStatement]:
        return []

    # The `where` constraints in scope — every enclosing declaration's: what
    # a use inside it may assume holds.
    def get_where_clauses(self) -> "list[t.TypeSpec]":
        return []

    # PRE-LOWERING trait instances (first-class TraitInstanceStatements) —
    # constraint discharge and droppability read these before
    # lowering/instances.py turns them into `[trait]` record lets.
    def get_trait_instances(self) -> "list[s.TraitInstanceStatement]":
        return []

    # The in-scope `instance [ambient]` PATTERNS: (interface spec,
    # instance-owned placeholder names) pairs plus a blocked flag, pure
    # AVAILABILITY, import-scope filtered. Precomputed once per pass on the
    # root — rebuilding witness lookups per QUERY made resolution cost scale
    # with the instance count (self-compile 18→47 min before the memo).
    def get_ambient_patterns(self, scopes: set[str] | None = None
                             ) -> "tuple[list[tuple[t.ClassSpec, tuple[str, ...]]], bool]":
        return ([], False)

    def get_discriminators(self) -> dict[str, int]:
        return {}

    def get_optimization_level(self) -> int:
        return 0

    # The innermost in-progress [tail] loop's frame (read-only context for a
    # nested RecurExpression), or None outside any loop. Opaque here — only the
    # loop/recur expression nodes interpret it.
    def get_loop_frame(self) -> object | None:
        return None

    # The innermost in-progress BlockExpression's frame (read-only context for
    # a nested ReturnStatement, which branches to the block's end), or None
    # outside any block. Opaque here — only block/return nodes interpret it.
    def get_block_frame(self) -> object | None:
        return None

    # The read under way of types nothing has stored yet (read_inferred), or None
    # outside any.
    def reading(self) -> "Reading | None":
        return None

    # The program, beneath every scope entered since.
    def root(self) -> "Resolver":
        return self

    # The types this pass has already read for declarations with none stored
    # (read_inferred), kept by the root. None where there is no root.
    def inferred_results(self) -> "dict[str, t.TypeSpec | None] | None":
        return None

    # The namespace whose code is being resolved, or None where no statement's
    # scope is in force. Private names (#17) are seen from here.
    def viewer_namespace(self) -> str | None:
        return None

    # The private candidates for a WRITTEN name that the viewer cannot see:
    # what find_type/find_data left out. Only a diagnostic reads these, to say
    # why a name did not resolve.
    def find_hidden_type(self, name: str) -> "Findings[Resolved[s.TypeStatement]]":
        return EMPTY

    def find_hidden_data(self, name: str) -> "Findings[Resolved[s.DataStatement]]":
        return EMPTY


class DelegatingResolver(Resolver):
    """A resolver layered over a `parent`, forwarding every query to it by
    default. Each scope a compilation enters (a set of imports, a function's
    type params, a block's locals, the active loop/block frame) adds one such
    layer that overrides only the single aspect it changes — see the subclasses
    below. Centralising the pass-through here keeps each layer's intent visible:
    what it declares is exactly what it does."""
    _parent: Resolver

    def __init__(self, parent: Resolver):
        self._parent = parent

    def is_complex_root(self, root_name: str) -> bool:
        return self._parent.is_complex_root(root_name)

    def derives_equality(self, enum_name: str) -> bool:
        return self._parent.derives_equality(enum_name)

    def is_boxed_leaf(self, root_name: str, leaf_name: str) -> bool:
        return self._parent.is_boxed_leaf(root_name, leaf_name)

    def merged_members(self, class_name: str):
        return self._parent.merged_members(class_name)

    def find_type(self, name: str) -> list[Resolved[s.TypeStatement]]:
        return self._parent.find_type(name)

    def find_data(self, name: str) -> list[Resolved[s.DataStatement]]:
        return self._parent.find_data(name)

    def get_traits(self) -> list[s.LetStatement]:
        return self._parent.get_traits()

    def get_where_clauses(self) -> "list[t.TypeSpec]":
        return self._parent.get_where_clauses()

    def get_trait_instances(self) -> "list[s.TraitInstanceStatement]":
        return self._parent.get_trait_instances()

    def get_ambient_patterns(self, scopes: set[str] | None = None
                             ) -> "tuple[list[tuple[t.ClassSpec, tuple[str, ...]]], bool]":
        return self._parent.get_ambient_patterns(scopes)

    def find_type_under(self, bare: str, scopes: tuple) -> "Findings":
        return self._parent.find_type_under(bare, scopes)

    def find_data_under(self, bare: str, scopes: tuple) -> "Findings":
        return self._parent.find_data_under(bare, scopes)

    def get_discriminators(self) -> dict[str, int]:
        return self._parent.get_discriminators()

    def get_optimization_level(self) -> int:
        return self._parent.get_optimization_level()

    def get_loop_frame(self) -> object | None:
        return self._parent.get_loop_frame()

    def get_block_frame(self) -> object | None:
        return self._parent.get_block_frame()

    def root(self) -> "Resolver":
        return self._parent.root()

    def reading(self) -> "Reading | None":
        return self._parent.reading()

    def inferred_results(self) -> "dict[str, t.TypeSpec | None] | None":
        return self._parent.inferred_results()

    def viewer_namespace(self) -> str | None:
        return self._parent.viewer_namespace()

    def find_hidden_type(self, name: str) -> "Findings[Resolved[s.TypeStatement]]":
        return self._parent.find_hidden_type(name)

    def find_hidden_data(self, name: str) -> "Findings[Resolved[s.DataStatement]]":
        return self._parent.find_hidden_data(name)


def simple_name(name: str) -> str:
    return name.rpartition('@')[0] or name

def bare_name(name: str) -> str:
    """The unqualified simple name: `@`-hash suffix and namespace path both
    stripped. What diagnostics print and `_`-prefix conventions test against."""
    return simple_name(name).rpartition("::")[2]

def match_name(left: str, right: str) -> bool:
    return simple_name(left) == simple_name(right)

def member_name(name: str) -> str:
    """A class member's DECLARED name: everything before its first `@`. A
    member is `name@hash`, and a generic class's specialised member gains a
    second `@type-signature` suffix (generics.py), which may itself contain
    `@` — so simple_name's last-`@` split would leave `name@hash` and no
    longer match the member it overrides."""
    return name.partition('@')[0]

def match_member_name(left: str, right: str) -> bool:
    return member_name(left) == member_name(right)

# Match a candidate statement name (`candidate`) against a single lookup
# `query` — true if they're identical, or if `candidate` is a fully-qualified
# variant of `query` (i.e. starts with `query@`).
def name_matches(candidate: str, query: str) -> bool:
    return candidate == query or candidate.startswith(query + '@')


def namespace_of(name: str) -> str:
    """"Lib::Inner" from "Lib::Inner::_deep@3TivX6"; "" for a name in no
    namespace."""
    return simple_name(name).rpartition("::")[0]


def is_private(name: str) -> bool:
    """A name that starts with `_` is private to its namespace (#17)."""
    return bare_name(name).startswith("_")


def namespaces_related(a: str, b: str) -> bool:
    """The same namespace, or one inside the other: `Lib` and `Lib::Inner`,
    never `Lib` and `Library`."""
    return a == b or a.startswith(b + "::") or b.startswith(a + "::")


def can_see(viewer: str | None, owner_namespace: str, name: str) -> bool:
    """Whether code in `viewer` may name `name`, declared in `owner_namespace`:
    a public name always, a private one from its own namespace, the ones
    inside it and the ones it is inside. Every statement has a namespace
    (`Main` by default); no viewer means no statement's scope is in force —
    a lookup of already-resolved names — and sees everything."""
    return viewer is None or not is_private(name) or namespaces_related(viewer, owner_namespace)


def private_error(line_ref, name: str, owner_namespace: str) -> Error:
    return Error(line_ref, f"'{bare_name(name)}' is private to namespace {owner_namespace}")


def _name_prefixes(name: str) -> list[str]:
    parts = name.split('@')
    return ['@'.join(parts[:i+1]) for i in range(len(parts))]






class Statements:
    """An ordered collection of top-level statements that carries its own
    by-name lookup index, built once at construction.

    Iterates like a list of statements (top-level, in order); subscripts and
    `.get()` like a dict of name -> tuple of statements sharing that name. The
    index is keyed by every name PREFIX (`_name_prefixes`), so a resolver's
    prefix-match lookup is a plain dict hit — the index that `ResolverRoot`
    used to rebuild on every construction lives here and is built once per
    collection. Nested enum variants are indexed too (so a variant name
    resolves) but are not part of iteration. `traits` — the other
    collection-wide scan the resolver needs — is precomputed.

    A changed statement set is a *new* `Statements` built from the new
    contents, so there is never a stale index to reason about across passes.

    A program is indexed file by file (#253), each file on its own, and the
    files' indexes merged in file order (`merge_indexes`): the merge is the
    index one walk over every statement would build.
    """
    __slots__ = ("_ordered", "_index", "_types_index", "_data_index",
                 "_bare_types", "_bare_data", "traits", "instances")

    def __init__(self, statements: "Iterable[s.Statement]") -> None:
        ordered = tuple(statements)
        index: dict[str, list[s.Statement]] = {}
        traits: list[s.LetStatement] = []
        instances: list[s.TraitInstanceStatement] = []
        for st in ordered:
            # Only named statements are indexed; structural statements (imports,
            # namespace markers) carry no name — matching the old ResolverRoot,
            # which indexed only Type/Data statements.
            if not isinstance(st, s.NamedStatement):
                continue
            for key in _name_prefixes(st.name):
                index.setdefault(key, []).append(st)
            if isinstance(st, s.EnumStatement):
                Statements.__index_variants(st.variants, index)
            elif isinstance(st, s.LetStatement) and 'trait' in st.attributes:
                traits.append(st)
            elif isinstance(st, s.TraitInstanceStatement):
                instances.append(st)
        self._ordered: tuple[s.Statement, ...] = ordered
        self._index: dict[str, tuple[s.Statement, ...]] = {k: tuple(v) for k, v in index.items()}
        self.traits: tuple[s.LetStatement, ...] = tuple(traits)
        self.instances: tuple[s.TraitInstanceStatement, ...] = tuple(instances)
        # The root's find_type/find_data answers, PREBUILT once per collection:
        # the same bucket walk they used to do per query (profile: ~176M root
        # queries per self-compile, each allocating its Resolved wrappers —
        # the wrappers are frozen, so sharing them across queries is free).
        # Bucket order is preserved, so candidates and their order are
        # byte-identical to the per-query construction. Empty kinds are
        # omitted; misses resolve to the shared EMPTY.
        self._types_index: dict[str, Findings] = {}
        self._data_index: dict[str, Findings] = {}
        for key, sts in self._index.items():
            types = tuple(Resolved(st.name, st, ResolvedScope.GLOBAL)
                          for st in sts if isinstance(st, s.TypeStatement))
            if types:
                self._types_index[key] = Findings(types)
            data = tuple(Resolved(st.name, st, ResolvedScope.GLOBAL)
                         for st in sts if isinstance(st, s.DataStatement))
            if data:
                self._data_index[key] = Findings(data)
        # The bare-name view of the same answers: bare -> namespace -> the
        # SAME Findings the "ns::bare" key holds, so an in-scope lookup is
        # two dict hits instead of one root query per namespace retried.
        # Keys carrying an @hash are not retried by scope resolution, so only
        # the unhashed spellings are viewed.
        self._bare_types: dict[str, dict[str, Findings]] = {}
        self._bare_data: dict[str, dict[str, Findings]] = {}
        for kind_index, bare_index in ((self._types_index, self._bare_types),
                                       (self._data_index, self._bare_data)):
            for key, found in kind_index.items():
                if "@" in key:
                    continue
                ns, _, bare = key.rpartition("::")
                bare_index.setdefault(bare, {})[ns] = found

    @staticmethod
    def __index_variants(variants: "list[s.EnumStatement]", index: dict) -> None:
        for v in variants:
            for key in _name_prefixes(v.name):
                index.setdefault(key, []).append(v)
            Statements.__index_variants(v.variants, index)

    def __iter__(self): return iter(self._ordered)
    def __len__(self) -> int: return len(self._ordered)
    def __bool__(self) -> bool: return bool(self._ordered)
    # The by-name index is exhaustive over this collection, so a lookup is
    # always a COMPLETE bag — incompleteness only ever enters via the trait
    # finder meeting an unresolved alias, never from a plain name miss here.
    def __getitem__(self, name: str) -> "Findings[s.Statement]": return Findings(self._index.get(name, ()))
    def get(self, name: str) -> "Findings[s.Statement]": return Findings(self._index.get(name, ()))
    # The prebuilt root answers (see __init__); one dict hit, zero construction.
    def find_type_global(self, name: str) -> "Findings[Resolved[s.TypeStatement]]":
        return self._types_index.get(name, EMPTY)
    def find_data_global(self, name: str) -> "Findings[Resolved[s.DataStatement]]":
        return self._data_index.get(name, EMPTY)
    # The scope-filtered bare answers: exactly what querying "ns::bare" per
    # in-scope namespace produced, in the same namespace-then-declaration
    # order, sharing the same Findings objects.
    def find_type_under(self, bare: str, scopes: tuple) -> "Findings":
        return _under(self._bare_types.get(bare), scopes)
    def find_data_under(self, bare: str, scopes: tuple) -> "Findings":
        return _under(self._bare_data.get(bare), scopes)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Statements):
            return self._ordered == other._ordered
        return NotImplemented

    __hash__ = None  # ordered contents are the identity; not hashable

    @staticmethod
    def merged(into: "Statements", index: "Statements") -> "Statements":
        """`into` then `index`, assembled from the two indexes' tables, not
        walked again: the index one walk over both their statements builds. A
        bucket lists its declarations in statement order, so the merged bucket
        is the two buckets one after the other; every other table is keyed by
        name."""
        def buckets(one: tuple, other: tuple) -> tuple:
            return one + other

        def bare_views(one: dict, other: dict) -> dict:
            return _merged_table(one, other, _join)

        joined = object.__new__(Statements)
        joined._ordered = into._ordered + index._ordered
        joined._index = _merged_table(into._index, index._index, buckets)
        joined.traits = into.traits + index.traits
        joined.instances = into.instances + index.instances
        joined._types_index = _merged_table(into._types_index, index._types_index, _join)
        joined._data_index = _merged_table(into._data_index, index._data_index, _join)
        joined._bare_types = _merged_table(into._bare_types, index._bare_types, bare_views)
        joined._bare_data = _merged_table(into._bare_data, index._bare_data, bare_views)
        return joined

    def __add__(self, other: "Iterable[s.Statement]") -> "Statements":
        return Statements(self._ordered + tuple(other))


def index_statements(statements: "Iterable[s.Statement]") -> Statements:
    """One file's index."""
    return Statements(statements)


def merge_indexes(indexes: "Sequence[Statements]") -> Statements:
    """Files' indexes as one, in file order: the index one walk over all their
    statements builds."""
    if not indexes:
        return Statements(())
    result = indexes[0]
    for index in indexes[1:]:
        result = Statements.merged(result, index)
    return result


def _merged_table(into: dict, more: dict, combine: Callable) -> dict:
    """`into` with `more`'s entries added; a key both hold keeps `combine` of
    the two, `into`'s first. Statements.merged's alone, but top-level as the
    port's must be: only a global declaration may be generic (declare `<V>`)."""
    table = dict(into)
    for key, value in more.items():
        table[key] = combine(table[key], value) if key in table else value
    return table


def _under(by_ns: "dict[str, Findings] | None", scopes: tuple) -> "Findings":
    """Sum the per-namespace bags for the in-scope namespaces, in scope order.
    The single-hit case (overwhelmingly common) returns the shared bag."""
    if not by_ns:
        return EMPTY
    result = EMPTY
    for scope in scopes:
        found = by_ns.get(scope)
        if found is not None:
            result = found if result is EMPTY else result + found
    return result


def _join(a: "Findings", b: "Findings") -> "Findings":
    """`a + b`, returning a side unchanged when the other is a complete empty
    — the overwhelmingly common shape when combining layers."""
    if a is EMPTY:
        return b
    if b is EMPTY:
        return a
    return a + b


def as_statements(statements: "Iterable[s.Statement] | Statements") -> Statements:
    """Wrap a plain iterable in `Statements`, or pass a `Statements` through —
    so a collection is indexed at most once as it flows through the pipeline."""
    return statements if isinstance(statements, Statements) else Statements(statements)


class ResolverRoot(Resolver):
    """The global scope: every top-level statement of the program.

    A root may sit on a BASE root (#136): the base holds the libraries
    beneath this layer, already converged, and is never rebuilt. Every answer
    is the base's answer followed by this layer's own — exactly the order one
    root over `base statements + own statements` gives, because a merged
    index bucket lists declarations in statement order and the libraries
    come first. Whole-program analyses read `all_statements()`, the same
    combined list. With no base, every query takes the single-layer path it
    always did."""

    def __init__(self, statements: "Iterable[s.Statement] | Statements",
                 base: "ResolverRoot | None" = None) -> None:
        # The collection carries its own index; wrapping a `Statements` reuses
        # it, wrapping a list builds it once here.
        self.__statements = as_statements(statements)
        self.__base = base
        # Per-pass memo for read_inferred (roots are per-pass).
        self.__inferred_results: "dict[str, t.TypeSpec | None]" = {}
        # Lazy per-pass memo for get_ambient_patterns (roots are per-pass).
        self.__ambient = None
        # Lazy breaker analysis (derived is_complex) — computed once per
        # resolver from its own statements, the same lifetime as every other
        # per-pass cache. The port computes it when the root is built: reading
        # a `[lazy]` there may suspend, which costs more than the analysis
        # (resolver.yafl's _rootResolver).
        self.__breakers = None
        # Lazy per-leaf threshold analysis (derived is_boxed_leaf) — same
        # lifetime and safety argument as the breaker set it builds on.
        self.__boxed_leaves = None
        # Lazy derived-equality analysis (lowering/derive_eq.derivable_enums):
        # a whole-program fact, so computed once per pass from this root's
        # own statements; each enum's compile asks it for its own name.
        self.__derivable = None
        # Lazy per-pass merged member tables: find_in_class's per-query
        # parent-chain walk, precomputed once per class. See merged_members.
        self.__merged_members: dict = {}

    def inferred_results(self) -> "dict[str, t.TypeSpec | None] | None":
        return self.__inferred_results

    def is_complex_root(self, root_name: str) -> bool:
        if self.__breakers is None:
            from lowering.complex_enums import compute_breakers
            self.__breakers = compute_breakers(self.all_statements())
        return root_name in self.__breakers

    def derives_equality(self, enum_name: str) -> bool:
        if self.__derivable is None:
            from lowering.derive_eq import derivable_enums
            self.__derivable = derivable_enums(self.all_statements(), self)
        return enum_name in self.__derivable

    def is_boxed_leaf(self, root_name: str, leaf_name: str) -> bool:
        if self.__boxed_leaves is None:
            from lowering.complex_enums import compute_boxed_leaves, compute_breakers
            if self.__breakers is None:
                self.__breakers = compute_breakers(self.all_statements())
            self.__boxed_leaves = compute_boxed_leaves(
                self.all_statements(), self.__breakers)
        return (root_name, leaf_name) in self.__boxed_leaves

    def merged_members(self, class_name: str):
        """The class's member rows with its whole parent chain baked in —
        what find_in_class derived by walking parents per query, computed
        once per pass per class. Returns (rows, absent_incomplete, n_gens)
        or None while the name does not resolve to exactly one class.

        rows: {query-key: (entries, complete)} where every member registers
        under each of its @-prefix forms (the name_matches contract) and an
        entry is (stmt, owner_cls, pattern) — pattern None for the class's
        own members (the queried spec serves as-is) or the ancestor
        instantiation expressed in THIS class's type params. Shadowing is
        per inheritance path (a level's hit stops that path's deeper
        search; sibling paths still contribute), and completeness is per
        name: a parent not known yet at some level infects every name merged
        through that level, exactly as the per-query walk behaved. (One that
        is an error is no parent: classtools.known_parents.)
        absent_incomplete answers queries that miss every row."""
        if class_name not in self.__merged_members:
            self.__merged_members[class_name] = self.__build_merged_members(class_name)
        return self.__merged_members[class_name]

    def __build_merged_members(self, class_name: str):
        from pyast.classtools import known_parents
        from pyast.statement.classdef import ClassStatement
        import pyast.typespec as t
        found = [rs.statement for rs in self.find_type(class_name)]
        if len(found) != 1 or not isinstance(found[0], ClassStatement):
            return None                     # unresolved: queries answer INCOMPLETE
        cls = found[0]
        rows: dict = {}
        own_keys: set = set()
        for statement in cls.parameters.flatten() + cls.statements:
            n = getattr(statement, "name", None)
            if not n:
                continue
            for key in _name_prefixes(n):
                own_keys.add(key)
                entries, comp = rows.get(key, ((), True))
                rows[key] = (entries + ((statement, cls, None),), comp)
        parents = known_parents(cls, self)
        level_broken = parents is None      # a parent not known yet at THIS level
        absent_incomplete = False
        for parent, declaration in parents or []:
            if any(isinstance(argument, t.NamedSpec) for argument in parent.type_params):
                level_broken = True
                continue
            sub_rows, sub_absent, parameter_count = self.merged_members(parent.name)
            if len(parent.type_params) != parameter_count:
                continue                    # arity mismatch: EMPTY, complete
            absent_incomplete = absent_incomplete or sub_absent
            mapping = {parameter.name: argument
                       for parameter, argument in zip(declaration.type_params, parent.type_params)}
            for key, (entries, comp) in sub_rows.items():
                if key in own_keys:
                    continue                # own hit shadows this path
                composed = tuple(
                    (statement, owner,
                     parent if pattern is None
                     else (t.substitute_placeholders(pattern, mapping, self)
                           if mapping else pattern))
                    for statement, owner, pattern in entries)
                prev_entries, prev_comp = rows.get(key, ((), True))
                rows[key] = (prev_entries + composed, prev_comp and comp)
        if level_broken:
            # A broken parent means every non-own answer may be missing
            # candidates: mark the merged rows and the absent default.
            absent_incomplete = True
            rows = {key: (entries, comp and key in own_keys)
                    for key, (entries, comp) in rows.items()}
        return (rows, absent_incomplete, len(cls.type_params))

    def all_statements(self) -> list[s.Statement]:
        """Every layer's statements, the base's first: the program a single
        root over the whole would hold."""
        own = list(self.__statements)
        return own if self.__base is None else self.__base.all_statements() + own

    def find_type(self, name: str) -> "Findings[Resolved[s.TypeStatement]]":
        own = self.__statements.find_type_global(name)
        return own if self.__base is None else _join(self.__base.find_type(name), own)

    def find_data(self, name: str) -> "Findings[Resolved[s.DataStatement]]":
        own = self.__statements.find_data_global(name)
        return own if self.__base is None else _join(self.__base.find_data(name), own)

    # Scope order outranks layer order: the merged answer lists namespace by
    # namespace, and within each the base's declarations precede this
    # layer's.
    def find_type_under(self, bare: str, scopes: tuple) -> "Findings":
        if self.__base is None:
            return self.__statements.find_type_under(bare, scopes)
        result = EMPTY
        for scope in scopes:
            one = (scope,)
            result = _join(result, _join(self.__base.find_type_under(bare, one),
                                         self.__statements.find_type_under(bare, one)))
        return result

    def find_data_under(self, bare: str, scopes: tuple) -> "Findings":
        if self.__base is None:
            return self.__statements.find_data_under(bare, scopes)
        result = EMPTY
        for scope in scopes:
            one = (scope,)
            result = _join(result, _join(self.__base.find_data_under(bare, one),
                                         self.__statements.find_data_under(bare, one)))
        return result

    def get_traits(self) -> list[s.LetStatement]:
        own = list(self.__statements.traits)
        return own if self.__base is None else self.__base.get_traits() + own

    def get_trait_instances(self) -> "list[s.TraitInstanceStatement]":
        own = list(self.__statements.instances)
        return own if self.__base is None else self.__base.get_trait_instances() + own

    def get_ambient_patterns(self, scopes: set[str] | None = None
                             ) -> "tuple[list[tuple[t.ClassSpec, tuple[str, ...]]], bool]":
        if not scopes:
            return ([], False)
        if self.__ambient is None:
            self.__ambient = self.__build_ambient_patterns()
        entries, blocked = self.__ambient
        return ([(p, own) for ns, p, own in entries if ns in scopes], blocked)

    def __build_ambient_patterns(self):
        """(namespace, interface pattern, instance-owned names) per ambient
        instance, plus whether any pattern is still unresolved (blocked ⇒
        the member search stays INCOMPLETE this pass). First-class
        TraitInstanceStatements carry the pattern DIRECTLY — no witness
        lookup, no parent substitution."""
        entries: list[tuple[str, t.ClassSpec, tuple[str, ...]]] = []
        blocked = False
        for inst in self.get_trait_instances():
            if not inst.ambient:
                continue
            ns = inst.name.rpartition('::')[0]
            pat = inst.pattern
            if isinstance(pat, t.NamedSpec) or (
                    isinstance(pat, t.ClassSpec) and any(
                        isinstance(a, t.NamedSpec) for a in pat.type_params)):
                blocked = True
            elif isinstance(pat, t.ClassSpec):
                own = tuple(p.name for p in inst.type_params)
                entries.append((ns, pat, own))
        return entries, blocked


def root_resolver_of_indexes(indexes: "Sequence[Statements]", base: "ResolverRoot | None" = None) -> "ResolverRoot":
    """The root over a program indexed file by file (#253): the files'
    indexes, in file order."""
    return ResolverRoot(merge_indexes(indexes), base)


class AddScopeResolution(DelegatingResolver):
    __scopes: tuple[str, ...]
    # Result caches — short-lived (this resolver lives for one statement-scope
    # walk) but a single walk does ~1k–10k lookups, most of them repeats.
    __type_cache: dict[str, list[Resolved[s.TypeStatement]]]
    __data_cache: dict[str, list[Resolved[s.DataStatement]]]

    def __init__(self, parent: Resolver, scopes: set[str] | s.ImportGroup | None,
                 viewer: str | None = None):
        super().__init__(parent)
        self.__viewer = viewer
        if scopes is None:
            self.__scopes = ()
        elif isinstance(scopes, s.ImportGroup):
            self.__scopes = tuple(x.path for x in scopes.imports)
        else:
            self.__scopes = tuple(scopes)
        self.__type_cache = {}
        self.__data_cache = {}

    def find_type(self, name: str) -> list[Resolved[s.TypeStatement]]:
        cached = self.__type_cache.get(name)
        if cached is not None:
            return cached
        result = self.__visible(name, self.__all_types(name))
        self.__type_cache[name] = result
        return result

    def find_data(self, name: str) -> list[Resolved[s.DataStatement]]:
        cached = self.__data_cache.get(name)
        if cached is not None:
            return cached
        result = self.__visible(name, self.__all_data(name))
        self.__data_cache[name] = result
        return result

    def __all_types(self, name: str) -> "Findings":
        result = self._parent.find_type(name)
        if "::" not in name and "@" not in name:
            # One filtered bare-index lookup at the root replaces the
            # per-namespace "scope::name" root round trips; same bags, same
            # namespace-then-declaration order (Statements._bare_*).
            result = result + self._parent.find_type_under(name, self.__scopes)
        return result

    def __all_data(self, name: str) -> "Findings":
        result = self._parent.find_data(name)
        if "::" not in name and "@" not in name:
            result = result + self._parent.find_data_under(name, self.__scopes)
        return result

    def __visible(self, name: str, found: "Findings") -> "Findings":
        """Only a name AS WRITTEN is subject to privacy: a resolved unique name
        (it carries `@`) is an identity already checked where it was written."""
        if "@" in name or not any(not self.__sees(x) for x in found):
            return found
        return Findings(tuple(x for x in found if self.__sees(x)), found.complete)

    def __sees(self, x: "Resolved") -> bool:
        return can_see(self.__viewer, namespace_of(x.unique_name), x.unique_name)

    def viewer_namespace(self) -> str | None:
        return self.__viewer if self.__viewer is not None else self._parent.viewer_namespace()

    def find_hidden_type(self, name: str) -> "Findings":
        if "@" in name:
            return EMPTY
        return Findings(tuple(x for x in self.__all_types(name) if not self.__sees(x)))

    def find_hidden_data(self, name: str) -> "Findings":
        if "@" in name:
            return EMPTY
        return Findings(tuple(x for x in self.__all_data(name) if not self.__sees(x)))

    def get_ambient_patterns(self, scopes: set[str] | None = None
                             ) -> "tuple[list[tuple[t.ClassSpec, tuple[str, ...]]], bool]":
        own = set(self.__scopes)
        merged = own if scopes is None else (own | scopes)
        return self._parent.get_ambient_patterns(merged)


class ResolverType(DelegatingResolver):
    """A declaration's generic type params, and the `where` constraints it
    states over them: inside the declaration — its signature as much as its
    body — a use may assume they hold."""
    __find: Callable[[str], list[Resolved[s.TypeStatement]]]
    __where: "tuple[t.TypeSpec, ...]"
    __cache: dict[str, list[Resolved[s.TypeStatement]]]

    def __init__(self, parent: Resolver, find: Callable[[str], list[Resolved[s.TypeStatement]]],
                 where: "Sequence[t.TypeSpec]" = ()):
        super().__init__(parent)
        self.__find = find
        self.__where = tuple(where)
        self.__cache = {}

    def get_where_clauses(self) -> "list[t.TypeSpec]":
        return list(self.__where) + self._parent.get_where_clauses()

    def find_type(self, name: str) -> "Findings[Resolved[s.TypeStatement]]":
        cached = self.__cache.get(name)
        if cached is not None:
            return cached
        found = self.__find(name)
        result = self._parent.find_type(name) + (found if isinstance(found, Findings) else Findings(tuple(found)))
        self.__cache[name] = result
        return result


class ResolverData(DelegatingResolver):
    __find: Callable[[str], list[Resolved[s.DataStatement]]]
    __cache: dict[str, list[Resolved[s.DataStatement]]]

    def __init__(self, parent: Resolver, find: Callable[[str], list[Resolved[s.DataStatement]]]):
        super().__init__(parent)
        self.__find = find
        self.__cache = {}

    def find_data(self, name: str) -> list[Resolved[s.DataStatement]]:
        cached = self.__cache.get(name)
        if cached is not None:
            return cached
        # Lexical shadowing: a name bound at this scope hides the same name
        # in any enclosing scope. Without this, a lambda parameter named `io`
        # inside a function with a parameter also named `io` triggers an
        # ambiguity error ("Resolved too many io") instead of shadowing.
        # A scope that cannot say yet whether it binds the name hides it too.
        own = self.__find(name)
        own = own if isinstance(own, Findings) else Findings(tuple(own))
        result = own if own or not own.complete else self._parent.find_data(name)
        self.__cache[name] = result
        return result


class ResolverTraitData(DelegatingResolver):
    """Adds the in-scope trait / interface operators as ADDITIONAL data
    candidates — they JOIN the enclosing scope, never shadow it (only a local
    binding shadows), so a free `+` and the built-in `+` resolve together and
    are told apart by argument type. Established once, at a top-level function
    or let (see _initialiser_resolver); an inner function carries no `where` and
    never adds its own, inheriting this scope lexically from its owner, so a name
    resolves to the same operators whether used at top level or nested."""
    __find_trait: Callable[[Resolver, str], "Findings[Resolved[s.DataStatement]]"]
    __cache: dict[str, "Findings[Resolved[s.DataStatement]]"]

    def __init__(self, parent: Resolver, find_trait: Callable[[Resolver, str], "Findings[Resolved[s.DataStatement]]"]):
        super().__init__(parent)
        self.__find_trait = find_trait
        self.__cache = {}

    def find_data(self, name: str) -> "Findings[Resolved[s.DataStatement]]":
        cached = self.__cache.get(name)
        if cached is not None:
            return cached
        result = self._parent.find_data(name) + self.__find_trait(self._parent, name)
        self.__cache[name] = result
        return result


class ResolverDiscriminators(DelegatingResolver):
    __discriminators: dict[str, int]
    __optimization_level: int

    def __init__(self, parent: Resolver, discriminators: dict[str, int], optimization_level: int = 0):
        super().__init__(parent)
        self.__discriminators = discriminators
        self.__optimization_level = optimization_level

    def get_discriminators(self) -> dict[str, int]:
        return self.__discriminators

    def get_optimization_level(self) -> int:
        return self.__optimization_level


class ResolverLoop(DelegatingResolver):
    """Carries the innermost in-progress `[tail]` loop's (immutable) frame so a
    nested RecurExpression can find its loop head and parameter ctypes. Replaces
    a former module-level generation stack — no mutable cross-call state."""
    __frame: object

    def __init__(self, parent: Resolver, frame: object):
        super().__init__(parent)
        self.__frame = frame

    def get_loop_frame(self) -> object | None:
        return self.__frame


class ResolverBlock(DelegatingResolver):
    """Carries the innermost in-progress BlockExpression's (immutable) frame so a
    nested ReturnStatement can find the block's end label and result type and
    branch there. The block-exit analogue of ResolverLoop: the frame flows
    *down* (read-only), the exit phi-sources flow *up* via
    OperationBundle.exit_sources, so no mutable state crosses calls. A nested
    block shadows an outer one, so `return` always targets the nearest block."""
    __frame: object

    def __init__(self, parent: Resolver, frame: object):
        super().__init__(parent)
        self.__frame = frame

    def get_block_frame(self) -> object | None:
        return self.__frame


@dataclass(frozen=True)
class Reading:
    """How a read of types nothing has stored yet got to where it is.
    `junctions`: those it is in, each a match, a ternary or a `??`, with the
    branch taken. `recursed`: whether it has come back to one of them. `names`:
    those it has followed since the last."""
    junctions: "tuple[tuple[e.Expression, int], ...]" = ()
    recursed: bool = False
    names: tuple[str, ...] = ()

    def branches_taken(self, junction: "e.Expression") -> set[int]:
        # The position does not say which junction it is: `a ?? b ?? c` and
        # made-up code (a derived `==`) nest several at one. The whole expression
        # does, as none is equal to a part of itself.
        return {branch for entered, branch in self.junctions
                if entered is junction or (entered.line_ref == junction.line_ref and entered == junction)}


class ResolverReading(DelegatingResolver):
    """The scope `parent`, seen by the read `reading`."""
    def __init__(self, parent: Resolver, reading: Reading):
        super().__init__(parent)
        self.__reading = reading

    def reading(self) -> Reading | None:
        return self.__reading


def read_inferred(reader: Resolver, name: str, scope: Resolver, value: "e.Expression",
                  is_local: bool) -> "t.TypeSpec | None":
    """The type of `name`, which has none stored yet, from its `value`, which
    sees `scope`. A read started here depends on nothing before it, so its answer
    is kept for the pass, unless `name` `is_local` and so may change within one.
    Following a name back to itself with no junction in between says nothing."""
    results = None if is_local else reader.inferred_results()
    if results is not None and name in results:
        return results[name]
    outer = reader.reading()
    reading = outer or Reading()
    if name in reading.names:
        return None
    found = value.get_type(ResolverReading(scope, replace(reading, names=reading.names + (name,))))
    if outer is None and results is not None:
        results[name] = found
    return found
