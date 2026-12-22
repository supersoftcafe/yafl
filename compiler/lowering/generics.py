from __future__ import annotations

import dataclasses
import pyast.enum_tree as enum_tree
import pyast.rewrite as rw
from typing import Callable

import pyast.statement as s
import pyast.expression as e

import pyast.resolver as g
from pyast.source_files import (SourceFile, each_file, each_file_with, program_statements, root_resolver_of_files,
                                scan_each_file)
import pyast.typespec as t

from langtools import checked_cast
from pyast.statement import ImportGroup
from pyast.typespec.identity import TypeId, spelling_of, serialise

# An instantiation request, deduplicated BY IDENTITY (the ruling: identity =
# name + ALL type arguments, as TypeIds). The value keeps the argument SPECS —
# instantiation needs the full descriptions to substitute into the template;
# they just no longer serve as the key.
InstanceRefs = dict[tuple[str, tuple[TypeId, ...]], tuple[str, tuple["t.TypeSpec", ...]]]


def __instance_key(name: str, type_args: tuple[t.TypeSpec, ...]) -> tuple[str, tuple[TypeId, ...]]:
    """The identity key of an instantiation request. Callers gate on
    __is_concrete_type_args first, where the total spelling IS the identity
    (identity_of returns the same TypeId for a complete spec); keying by the
    spelling keeps two hypothetical ungated incomplete requests distinct
    rather than collapsing them onto None — and matches the port's mkGRef."""
    return (name, tuple(spelling_of(tp) for tp in type_args))


def __merge_refs(base: InstanceRefs, extra: InstanceRefs) -> InstanceRefs:
    """First-wins merge: an identity already requested keeps its original
    request, exactly as the old set.add was a no-op for a member already
    present — and as the port's addOnce folds keep the first."""
    merged = dict(base)
    for k, v in extra.items():
        merged.setdefault(k, v)
    return merged


def __create_unique_name(base_name: str, type_args: tuple[t.TypeSpec, ...]) -> str:
    """Create a unique mangled name for a monomorphized generic."""
    if not type_args:
        return base_name

    # Generate type signature string
    type_sig = "_".join(tp.as_unique_id_str() or "unknown" for tp in type_args)
    return f"{base_name}$generic${type_sig}"


def __deep_id(spec) -> str:
    """The TOTAL spelling of a spec, for the instantiation sort's tie-break:
    as_unique_id_str collapses id-less specs to None/"unknown", so structurally
    DIFFERENT argument lists can share a sort key — and the tie then falls to
    set-iteration order, which the bootstrap port cannot reproduce. This is now
    just the serialised TypeId spelling — ONE identity spelling, defined in
    pyast/typespec/identity.py and mirrored by the port's ast/identity.yafl."""
    return serialise(spelling_of(spec))


def __is_concrete_type_args(type_args: tuple[t.TypeSpec, ...]) -> bool:
    """Check if all type arguments are concrete AND ready to name an
    instantiation. A bare GenericPlaceholderSpec is obviously not; neither is
    a spec still carrying its own type_params (e.g. the EnumSpec for _N<T> —
    or _N<Int> before ITS redirect has landed): its unique-id ignores the
    pending arguments, so using it would name the instantiation after the raw
    template (List$generic$enum(_N) for every _N<...>, colliding them all and
    feeding templates back in as arguments — observed as a runaway
    _N$generic$enum(_N$generic$enum(...)) cascade). Such an argument becomes
    usable on a later iteration, once its own specialisation is redirected
    and its type_params are cleared."""
    return all(not isinstance(tp, t.GenericPlaceholderSpec)
               and not __awaits_redirect(tp)
               # ANY COMPOSITE argument holding a placeholder is NOT concrete
               # — specialising it produces a `…_unknown` instantiation. The
               # bare-placeholder check above misses it (the arg is the
               # composite, not the placeholder itself), and `is_concrete()` is
               # no help because GenericPlaceholderSpec.is_concrete() returns
               # True.
               #
               # This was originally a union-only check (`E | JsonParseError`
               # while E is abstract). A TUPLE behaves identically: the pattern
               # of `instance <A,B> BasicEquality<(:A,:B)>` mangled to
               # `BasicEquality$generic$unknown`, so no concrete demand could
               # ever unify against it and the instance was silently never
               # selected — the whole reason a tuple could not be a Dict key.
               and not __contains_placeholder(tp)
               for tp in type_args)


def __awaits_redirect(spec: t.TypeSpec) -> bool:
    """True if `spec` holds, at ANY depth, a generic reference still carrying
    its type arguments — one whose own specialisation has not been redirected
    yet. Naming an instantiation after it spells the argument as it is NOW;
    once the nested reference is redirected the same argument spells
    differently, the instantiation is made again under the new spelling, and
    each copy's self-calls name the other (a [tail] function then finds no
    self-call at all). Nested positions count exactly as the top one does:
    `(String, Dict<String, List<Int>>)` waits for `List<Int>` and then
    `Dict<…>` to land, as a bare `Dict<String, List<Int>>` always has."""
    if isinstance(spec, (t.EnumSpec, t.ClassSpec, t.NamedSpec)) and spec.type_params:
        return True
    if isinstance(spec, t.CombinationSpec):
        return any(__awaits_redirect(m) for m in spec.types)
    if isinstance(spec, t.TupleSpec):
        return any(en.type is not None and __awaits_redirect(en.type) for en in spec.entries)
    if isinstance(spec, t.CallableSpec):
        return (__awaits_redirect(spec.parameters)
                or (spec.result is not None and __awaits_redirect(spec.result)))
    return False


def __contains_placeholder(spec: t.TypeSpec) -> bool:
    """True if `spec` holds a GenericPlaceholderSpec anywhere — used to spot a
    not-yet-concrete union member like `E | JsonParseError` and refuse to treat
    it as a concrete type argument.

    `is_concrete()` is no help: GenericPlaceholderSpec.is_concrete() returns True
    (a placeholder is a fully-formed type, just an unbound one). By the time this
    pass runs, name resolution has converged, so every surviving generic
    reference is a GenericPlaceholderSpec — an unresolved NamedSpec would already
    have failed compilation (compiler.py rejects any leftover NamedSpec before
    generics run), which is why there is no NamedSpec case below."""
    if isinstance(spec, t.GenericPlaceholderSpec):
        return True
    if isinstance(spec, t.CombinationSpec):
        return any(__contains_placeholder(m) for m in spec.types)
    if isinstance(spec, t.ClassSpec):
        return any(__contains_placeholder(tp) for tp in spec.type_params)
    if isinstance(spec, t.TupleSpec):
        return any(en.type is not None and __contains_placeholder(en.type) for en in spec.entries)
    if isinstance(spec, t.EnumSpec) and spec.type_params:
        return any(__contains_placeholder(tp) for tp in spec.type_params)
    return False


def __appears_outside_union(spec: t.TypeSpec, name: str, in_union: bool = False) -> bool:
    """True if type parameter `name` is used anywhere in `spec` that is NOT
    inside a union.

    This is how __generic_instance_refs decides what to do with a parameter the
    interface match left unbound:
      - Used ONLY inside unions (E in `E | Bool`): unification genuinely can't
        pin it — once widened, E=Never, E=Bool, ... all give the same union. A
        benign, expected gap; leave the `where` clause to bind it.
      - Used OUTSIDE any union (S in `Grow<S>`): unification SHOULD have pinned
        it. If it didn't, the interface match never really named this instance,
        and where-solving would bind from an unrelated one — so the caller bails
        rather than rescue a bogus match.

    The recursion mirrors the type structure; descending into a union member
    sets in_union, and only a bare placeholder reached with in_union False
    counts. (No NamedSpec case — see __contains_placeholder: none survive here.)"""
    if isinstance(spec, t.GenericPlaceholderSpec):
        return spec.name == name and not in_union
    if isinstance(spec, t.CombinationSpec):
        return any(__appears_outside_union(m, name, True) for m in spec.types)
    if isinstance(spec, t.ClassSpec):
        return any(__appears_outside_union(tp, name, in_union) for tp in spec.type_params)
    if isinstance(spec, t.TupleSpec):
        return any(en.type is not None and __appears_outside_union(en.type, name, in_union)
                   for en in spec.entries)
    if isinstance(spec, t.EnumSpec) and spec.type_params:
        return any(__appears_outside_union(tp, name, in_union) for tp in spec.type_params)
    return False


def __find_concrete_instantiations(
    statements: list[s.Statement]
) -> tuple[InstanceRefs, InstanceRefs]:
    """
    Find all concrete instantiations of generics.
    Returns (data_references, type_references) keyed by instantiation identity
    (name + argument TypeIds), each holding its (name, type_args) request.
    Only includes instantiations where type_args are concrete (not GenericPlaceholderSpec).
    """
    data_refs: InstanceRefs = {}
    type_refs: InstanceRefs = {}

    def find_instantiations(resolver: g.Resolver, thing):
        # Find NamedExpression with concrete type_params (e.g., doNothing<Int>(x))
        if isinstance(thing, e.NamedExpression) and thing.type_params:
            if __is_concrete_type_args(thing.type_params):
                data_refs.setdefault(__instance_key(thing.name, thing.type_params), (thing.name, thing.type_params))

        # Find NewEnumExpression with concrete type_params (e.g., DictEmpty<Int,Str>())
        if isinstance(thing, e.NewEnumExpression) and thing.type_params:
            if __is_concrete_type_args(thing.type_params):
                data_refs.setdefault(__instance_key(thing.root_spec_name, thing.type_params), (thing.root_spec_name, thing.type_params))

        # Find ClassSpec with concrete type_params (e.g., List<Int>)
        if isinstance(thing, t.ClassSpec) and thing.type_params:
            if __is_concrete_type_args(thing.type_params):
                type_refs.setdefault(__instance_key(thing.name, thing.type_params), (thing.name, thing.type_params))

        # Find EnumSpec with concrete type_params (from return type annotations)
        if isinstance(thing, t.EnumSpec) and thing.type_params:
            if __is_concrete_type_args(thing.type_params):
                data_refs.setdefault(__instance_key(thing.root_name, thing.type_params), (thing.root_name, thing.type_params))

        # Find NamedSpec with concrete type_params (e.g., Dict<Int,Str> in type annotations)
        if isinstance(thing, t.NamedSpec) and thing.type_params:
            if __is_concrete_type_args(thing.type_params):
                data_refs.setdefault(__instance_key(thing.name, thing.type_params), (thing.name, thing.type_params))

        return rw.UNCHANGED

    # Scan all statements for concrete generic instantiations
    for statement in statements:
        statement.search_and_replace(g.ResolverRoot([]), find_instantiations)

    return data_refs, type_refs


def __joined_refs(found: list[tuple[InstanceRefs, InstanceRefs]]) -> tuple[InstanceRefs, InstanceRefs]:
    """The data and the type references found in each file, joined in file
    order."""
    data_refs: InstanceRefs = {}
    type_refs: InstanceRefs = {}
    for data, types in found:
        data_refs, type_refs = __merge_refs(data_refs, data), __merge_refs(type_refs, types)
    return data_refs, type_refs


def __substitute_type_params(
    node: s.Statement | e.Expression | t.TypeSpec,
    type_param_map: dict[t.TypeSpec, t.TypeSpec],
    template_formals: dict[str, tuple] | None = None,
) -> s.Statement | e.Expression | t.TypeSpec:
    """Replace generic type parameters with concrete types throughout a node.

    Substitutes GenericPlaceholderSpec entries inside EnumSpec.all_fields too.
    EnumSpec.search_and_replace deliberately skips `all_fields` (to avoid
    infinite loops on self-referential enums), so those GPs aren't reachable
    through normal traversal. We do a bounded recursion here with a per-call
    visited set keyed by root_name. Match by bare placeholder name (before
    `@hash`) because the GP inside an enum's `all_fields` carries the *enum's*
    T scope hash while `type_param_map` is keyed by the *function's* T scope
    hash; both come from the same source-level identifier so a bare-name match
    is correct within a single specialization. Boxing's field-type lookups
    via `EnumSpec.all_fields` need these to be concrete.
    """
    name_map: dict[str, t.TypeSpec] = {}
    for k, v in type_param_map.items():
        if isinstance(k, t.GenericPlaceholderSpec):
            bare = k.name.rpartition("@")[0] or k.name
            name_map[bare] = v
    # The bare-name match is for ENUM-template placeholders only — the ones
    # all_fields and identity completion carry under the enum's own scope hash.
    # Any other unmatched placeholder (a callee's own param left unbound at a
    # call site) is not this specialisation's to guess: binding it by name to
    # whichever host param shares the letter was a silent miscompile. Left in
    # place, report_unresolved_generic_calls reports it at the use site.
    enum_formals = {f.name for formals in (template_formals or {}).values()
                    for f in formals if isinstance(f, t.GenericPlaceholderSpec)}

    def _resolve_gp(gp: t.GenericPlaceholderSpec) -> t.TypeSpec:
        direct = type_param_map.get(gp)
        if direct is not None:
            return direct
        if gp.name not in enum_formals:
            return gp
        bare = gp.name.rpartition("@")[0] or gp.name
        return name_map.get(bare, gp)

    def _substitute_enum(es: t.EnumSpec, visited: frozenset[str]) -> t.TypeSpec:
        # Substitute the spec's own type_params as well as its all_fields.
        # Without this, an EnumSpec embedded as a type ARGUMENT of another
        # generic (e.g. the _N<T> inside List<_N<T>>) keeps placeholder
        # type_params after T is bound: __find_concrete_instantiations never
        # sees a concrete (root_name, params) pair, no specialisation or
        # redirect happens, and the generic TEMPLATE spec — placeholder
        # fields, self-reference and all — leaks into codegen.
        if es.type_params:
            new_tp = tuple(_substitute_in_field(tp, visited) for tp in es.type_params)
            if any(n is not o for n, o in zip(new_tp, es.type_params)):
                es = dataclasses.replace(es, type_params=new_tp)
        elif template_formals is not None:
            # IDENTITY COMPLETION (identity-vs-state ruling): a bare
            # template-rooted spec inside a specialisation is an incomplete
            # identity. The stored-fields walk used to bake the function's
            # placeholder bindings into each copy; with fields DERIVED, the
            # spec must carry its full type arguments so that
            # substitution-on-read can reconstruct the instance view.
            formals = template_formals.get(es.root_name)
            if formals:
                es = dataclasses.replace(
                    es, type_params=tuple(_resolve_gp(f) for f in formals))
        # Fields are DERIVED from the instance statement (which carries
        # substituted variant params); there is no stored copy to walk.
        return es

    def _substitute_in_field(ft: t.TypeSpec, visited: frozenset[str]) -> t.TypeSpec:
        if isinstance(ft, t.GenericPlaceholderSpec):
            return _resolve_gp(ft)
        if isinstance(ft, t.NamedSpec) and ft.type_params:
            new_tp = tuple(_substitute_in_field(tp, visited) for tp in ft.type_params)
            if any(n is not o for n, o in zip(new_tp, ft.type_params)):
                if __is_concrete_type_args(new_tp):
                    # Inline the redirect: NamedSpec.search_and_replace doesn't
                    # reach inside an EnumSpec's all_fields, so the redirect
                    # pass would miss this and leave a non-redirected NamedSpec.
                    new_name = __create_unique_name(ft.name, new_tp)
                    return dataclasses.replace(ft, name=new_name, type_params=())
                return dataclasses.replace(ft, type_params=new_tp)
        if isinstance(ft, t.EnumSpec):
            return _substitute_enum(ft, visited)
        return ft

    def substitute(resolver: g.Resolver, thing):
        if isinstance(thing, t.GenericPlaceholderSpec):
            return _resolve_gp(thing)
        if isinstance(thing, t.EnumSpec):
            return _substitute_enum(thing, frozenset())
        return rw.UNCHANGED

    # Use search_and_replace to recursively substitute throughout the tree
    return rw.resolved(node.search_and_replace(g.ResolverRoot([]), substitute), node)


def __create_specialized_version(
    stmt: s.NamedStatement,
    type_args: tuple[t.TypeSpec, ...],
    template_formals: dict[str, tuple] | None = None,
) -> s.NamedStatement:
    """Create a concrete specialized version of a generic statement with specific type arguments."""

    if not stmt.type_params or not type_args:
        return stmt

    # Build mapping from type parameter names to concrete types
    type_param_map: dict[t.TypeSpec, t.TypeSpec] = {}
    for type_param, type_arg in zip(stmt.type_params, type_args):
        type_param_map[type_param.get_type()] = type_arg

    # Create new unique name
    new_name = __create_unique_name(stmt.name, type_args)

    # Substitute type parameters in the statement body
    new_stmt = __substitute_type_params(stmt, type_param_map, template_formals)

    # Remove type_params from the specialized version and update name
    new_stmt = dataclasses.replace(
        new_stmt,
        name=new_name,
        type_params=()  # Specialized versions have no type params
    )

    # A generic class's concrete methods become top-level C functions named by
    # the method name. Two instantiations (e.g. Array$int32 and Array$str) would
    # otherwise emit the same symbol and collide — the last one wins, silently
    # corrupting calls into the others. Suffix each own method (and its matching
    # vtable slot) with the type signature so every instantiation is distinct.
    # The '@' separator keeps the suffixed name `name_matches`-compatible, so
    # DotExpression member lookup on the specialised class still resolves it by
    # the original query name.
    if isinstance(new_stmt, s.ClassStatement):
        type_sig = "_".join(tp.as_unique_id_str() or "unknown" for tp in type_args)
        renamed: dict[str, str] = {}
        new_members: list[s.Statement] = []
        for m in new_stmt.statements:
            if isinstance(m, s.FunctionStatement) and m.body is not None:
                renamed[m.name] = f"{m.name}@{type_sig}"
                new_members.append(dataclasses.replace(m, name=renamed[m.name]))
            else:
                new_members.append(m)
        if renamed:
            new_slots = None if new_stmt._all_slots is None else [
                dataclasses.replace(slot,
                    name=renamed.get(slot.name, slot.name),
                    provides={renamed.get(p, p) for p in slot.provides})
                for slot in new_stmt._all_slots]
            new_stmt = dataclasses.replace(new_stmt, statements=new_members, _all_slots=new_slots)

    return checked_cast(s.NamedStatement, new_stmt)


def __rename_variant_tree(stmt: s.EnumStatement, type_args: tuple) -> s.EnumStatement:
    """Suffix every variant statement's name (all nesting depths) with the
    specialisation signature, exactly as __create_unique_name mangles the
    corresponding leaf-name strings inside redirected EnumSpecs."""
    new_variants = [
        dataclasses.replace(__rename_variant_tree(v, type_args),
                            name=__create_unique_name(v.name, type_args))
        for v in stmt.variants]
    return dataclasses.replace(stmt, variants=new_variants)


def __rebuild_enum_spec(statement: s.EnumStatement) -> s.EnumStatement:
    """Rebuild _enum_spec for a specialized EnumStatement from its (now-concrete) variants."""
    root_name = statement.name
    all_leaf_names = tuple(enum_tree.leaf_names(statement))
    final_variants = [v._assign_specs(root_name, all_leaf_names, ()) for v in statement.variants]
    my_leaves = frozenset(all_leaf_names)
    my_spec = t.EnumSpec(statement.line_ref, root_name, my_leaves, all_leaf_names)
    return dataclasses.replace(statement, variants=final_variants, _root_name=root_name, _enum_spec=my_spec)


def __create_specialized_statements(
    files: list[SourceFile],
    data_refs: InstanceRefs,
    type_refs: InstanceRefs
) -> list[list[s.Statement]]:
    """
    Create specialized versions for all NamedStatements that match the concrete instantiations.
    Keep original generic statements (they'll be pruned later). Each file's
    specialisations, in file order: a specialisation belongs to its generic's
    file.
    """
    statements = program_statements(files)
    # Template formals for identity completion: root -> the declaration's
    # formal placeholder specs, in order.
    template_formals = {statement.name: tuple(parameter.get_type() for parameter in statement.type_params)
                        for statement in statements
                        if isinstance(statement, s.EnumStatement) and statement.type_params}
    # Tie-break beyond the uid spelling with the DEEP structural spelling:
    # uid collapses id-less specs, and a hash-order tie is unreproducible in
    # the bootstrap port (the last source of whole-compiler C divergence).
    # data | type: one request per identity survives the merge.
    all_refs = sorted(__merge_refs(data_refs, type_refs).values(),
                      key=lambda item: (item[0],
                                        tuple(tp.as_unique_id_str() or "" for tp in item[1]),
                                        tuple(__deep_id(tp) for tp in item[1])))
    # Each generic's requests, found by its name, in the sorted order.
    requests: dict[str, list] = {}
    for name, type_args in all_refs:
        requests.setdefault(name, []).append(type_args)
    # Dedup by (specialised name, statement kind), not name alone: a class and
    # its synthesised constructor share a name, so both want the same specialised
    # name and must each be produced. (Simple classes hide this — they're
    # flattened away later — but an array class is never flattened, so its
    # constructor would otherwise be dropped and the call resolve to nothing.)
    existing = {(statement.name, type(statement).__name__) for statement in statements}

    def specialized_in(file_statements: list[s.Statement]) -> list[s.Statement]:
        """The specialisations of the generics among one file's statements."""
        existing_keys = set(existing)
        specialized: list[s.Statement] = []
        for statement in file_statements:
            if not (isinstance(statement, s.NamedStatement) and statement.type_params):
                continue
            # Every concrete instantiation of this generic
            for type_args in requests.get(statement.name, ()):
                new_name = __create_unique_name(statement.name, type_args)
                key = (new_name, type(statement).__name__)
                if key in existing_keys:
                    continue  # already specialized in a prior iteration
                specialisation = __create_specialized_version(statement, type_args,
                                                              template_formals)
                # For enum statements, rename the cloned VARIANT tree with
                # the same $generic$ suffix — the redirect pass mangles
                # leaf names inside every EnumSpec it visits, so the
                # statements those names refer to must match, and
                # _collect_leaf_names (which every _enum_spec rebuild
                # calls) reads the variant statement names. Leaving them
                # un-mangled baked ORIGINAL leaf names under the MANGLED
                # root, and that stale spec (served by
                # NewEnumExpression.get_type) failed assignability against
                # the correctly-mangled view — a specialised enum value
                # silently skipped its union boxing at emit.
                if isinstance(specialisation, s.EnumStatement):
                    specialisation = __rename_variant_tree(specialisation, type_args)
                    specialisation = __rebuild_enum_spec(specialisation)
                specialized.append(specialisation)
                existing_keys.add(key)  # prevent duplicate in the same iteration

        return specialized

    return [specialized_in(file.statements) for file in files]


def __replace_concrete_references(
    statements: list[s.Statement],
    data_refs: InstanceRefs,
    type_refs: InstanceRefs
) -> list[s.Statement]:
    """Replace all concrete generic references with references to specialized versions.

    The five node kinds that carry `type_params` (NamedExpression, NewEnumExpression,
    ClassSpec, EnumSpec, NamedSpec) all redirect identically: if the (current_name,
    type_params) tuple appears in the right refs set, replace current_name with the
    mangled specialised name and clear type_params. Only EnumSpec also propagates
    the rename into its leaf-name fields. The dispatch table below encodes those
    five rules and the helper applies them uniformly.
    """
    # (matcher class, name attribute, refs source, extra-field rewrites)
    redirect_table: tuple = (
        (e.NamedExpression,    "name",           data_refs, ()),
        (e.NewEnumExpression,  "root_spec_name", data_refs, (
            ("leaf_name", lambda v, tp: __create_unique_name(v, tp)),
        )),
        (t.ClassSpec,          "name",           type_refs, ()),
        (t.EnumSpec,           "root_name",      data_refs, (
            ("valid_leaf_names", lambda v, tp: frozenset(__create_unique_name(ln, tp) for ln in v)),
            ("all_leaf_names",   lambda v, tp: tuple(__create_unique_name(ln, tp) for ln in v)),
            ("path",             lambda v, tp: tuple(__create_unique_name(ln, tp) for ln in v)),
        )),
        (t.NamedSpec,          "name",           data_refs, ()),
    )

    def maybe_redirect(thing, name_attr, refs, extras):
        if not thing.type_params or not __is_concrete_type_args(thing.type_params):
            return None
        current_name = getattr(thing, name_attr)
        if __instance_key(current_name, thing.type_params) not in refs:
            return None
        new_name = __create_unique_name(current_name, thing.type_params)
        new_fields = {name_attr: new_name, "type_params": ()}
        for attr, rewrite in extras:
            new_fields[attr] = rewrite(getattr(thing, attr), thing.type_params)
        return dataclasses.replace(thing, **new_fields)

    def redirect_reference(resolver: g.Resolver, thing):
        for cls, name_attr, refs, extras in redirect_table:
            if isinstance(thing, cls):
                replacement = maybe_redirect(thing, name_attr, refs, extras)
                if replacement is not None:
                    return replacement
                break  # matched class but no redirect — no other rule applies
        return rw.UNCHANGED

    def redirect_slots(statement):
        # A class's cached slot table holds TYPES too, and the traversal
        # deliberately never visits it: it is derived data, rebuilt by every
        # compile. But the first compile after this pass reads a PARENT's table
        # before the parent has rebuilt it, so a cached slot still naming a
        # template this pass removed (`Array<Node>`, not its specialisation)
        # cannot be compared with anything. Redirect the table here, by the
        # same rules, so the cache never names what no longer exists.
        if not isinstance(statement, s.ClassStatement) or not statement._all_slots:
            return statement
        changed = False
        slots = []
        for slot in statement._all_slots:
            new_type = (rw.UNCHANGED if slot.type is None
                        else slot.type.search_and_replace(g.ResolverRoot([]), redirect_reference))
            changed = changed or new_type is not rw.UNCHANGED
            slots.append(slot if new_type is rw.UNCHANGED else dataclasses.replace(slot, type=new_type))
        return dataclasses.replace(statement, _all_slots=slots) if changed else statement

    return [redirect_slots(rw.resolved(statement.search_and_replace(g.ResolverRoot([]), redirect_reference), statement))
            for statement in statements]


def __prune_unused_generics(statements: list[s.Statement]) -> list[s.Statement]:
    """Remove generic statements that still have type_params (never instantiated with concrete types)."""
    return [statement for statement in statements if not (isinstance(statement, s.NamedStatement) and statement.type_params)]


def __finalize_specialized_enum_specs(statements: list[s.Statement], specialized_names: set[str]) -> list[s.Statement]:
    """After the redirect pass, rebuild _enum_spec for specialized enum statements AND
    for non-generic enums that reference generic types.

    The redirect pass updates variant parameter types (via search_and_replace on variants),
    but _enum_spec.all_fields was built before redirect and still has stale references.
    Rebuilding collects all_fields from the now-correct variant parameters.

    Non-generic enums (type_params=()) like JsonValue may contain fields whose types are
    generic (e.g. elements: List<JsonValue>). After __replace_concrete_references, their
    variant parameter declared_types are updated to the concrete specialized form, but
    _enum_spec.all_fields is not (EnumSpec.search_and_replace never recurses into all_fields).
    Rebuilding here ensures their all_fields reflects the redirected types."""
    result = []
    for statement in statements:
        if isinstance(statement, s.EnumStatement) and statement._root_name == statement.name:
            if statement.name in specialized_names or not statement.type_params:
                statement = __rebuild_enum_spec(statement)
        result.append(statement)
    return result


def __generic_instance_providers(
    statements: list[s.Statement], resolver: g.Resolver
) -> list[tuple[s.LetStatement, t.ClassSpec]]:
    """Generic trait INSTANCES, each paired with the trait pattern it implements
    expressed over the witness LET's placeholders.

    A generic instance — `let [trait] _w<S,T>: _W<S,T> where Box<S,T>`, whose
    witness class `_W<S,T>` implements `Box<Wrap<S,T>,T>` — is never *referenced*
    with explicit type params, so __find_concrete_instantiations never sees it.
    It is selected by constraint discharge: when some monomorphised `where`-clause
    needs `Box<Wrap<Leaf,Int>,Int>`, unifying it against the pattern recovers
    S=Leaf/T=Int (see __generic_instance_refs)."""
    providers: list[tuple[s.LetStatement, t.ClassSpec]] = []
    for st in statements:
        if not (isinstance(st, s.LetStatement) and st.type_params and 'trait' in st.attributes):
            continue
        dt = st.declared_type
        if not isinstance(dt, t.ClassSpec):
            continue
        found = resolver.find_type(dt.name)
        if len(found) != 1 or not isinstance(found[0].statement, s.ClassStatement):
            continue
        cls = found[0].statement
        if cls._all_parents is None:
            continue
        # The class declares its parents over its OWN placeholders; the let passes
        # its placeholders as the class's args, so remap class→let placeholders.
        remap = ({p.name: c for p, c in zip(cls.type_params, dt.type_params)}
                 if cls.type_params and len(cls.type_params) == len(dt.type_params) else {})
        for parent in cls._all_parents:
            if not isinstance(parent, t.ClassSpec):
                continue
            pattern = t.substitute_placeholders(parent, remap, resolver) if remap else parent
            if isinstance(pattern, t.ClassSpec):
                providers.append((st, pattern))
    return providers


def __collect_concrete_constraints(statements: list[s.Statement]) -> dict[TypeId, t.ClassSpec]:
    """Every concrete trait constraint appearing in a `where` clause anywhere in
    `statements` (top-level functions and nested method bodies alike). Inner types
    may be in either structural (`Box<Wrap<Leaf,Int>,Int>`) or already-mangled
    (`Box<Wrap$generic$Leaf_Int,Int>`) form depending on how far redirection has
    progressed; __generic_instance_refs re-inflates the latter before unifying.
    Keyed by the constraint's TOTAL spelling (not identity_of — is_concrete()
    deliberately counts a bare placeholder as concrete, so a constraint may
    carry one and must still be kept distinct, not collapsed onto None)."""
    found: dict[TypeId, t.ClassSpec] = {}
    def collect(_, thing):
        if isinstance(thing, s.NamedStatement):
            for tp in thing.trait_params:
                if isinstance(tp, t.ClassSpec) and tp.is_concrete():
                    found.setdefault(spelling_of(tp), tp)
        # An AMBIENT instance member call records its demand on the use, not
        # in any `where` clause: the solved scope (Sized<List<Int>>) committed
        # by NamedExpression.compile is a concrete constraint to discharge.
        if (isinstance(thing, e.NamedExpression)
                and isinstance(thing.resolved_trait_scope, t.ClassSpec)
                and thing.resolved_trait_scope.is_concrete()):
            found.setdefault(spelling_of(thing.resolved_trait_scope), thing.resolved_trait_scope)
        return rw.UNCHANGED
    # Nothing is resolved by name, so the walk needs no resolver of the program.
    for statement in statements:
        statement.search_and_replace(g.ResolverRoot([]), collect)
    return found


def __spec_from_mangled(spec: t.TypeSpec, mono_map: dict[str, tuple[str, tuple[t.TypeSpec, ...]]]) -> t.TypeSpec:
    """Undo monomorphisation name-mangling structurally: a bare `Wrap$generic$Leaf`
    ClassSpec becomes `Wrap<Leaf>` again (recursively). The constraint we must
    discharge only ever exists with its inner types already mangled — the
    concreteness gate specialises `Wrap<Leaf,Int>` to its opaque name *before*
    the wrapping `useBox`/instance is even instantiable — so we rebuild the
    structure a pattern match needs from the (name, type_args) of each specialisation."""
    if isinstance(spec, t.ClassSpec):
        if not spec.type_params and spec.name in mono_map:
            base_name, base_args = mono_map[spec.name]
            return dataclasses.replace(
                spec, name=base_name,
                type_params=tuple(__spec_from_mangled(a, mono_map) for a in base_args))
        if spec.type_params:
            return dataclasses.replace(
                spec, type_params=tuple(__spec_from_mangled(a, mono_map) for a in spec.type_params))
    # A mangled ENUM inner type (`Sized<List$generic$bigint>` demanded against
    # the pattern `Sized<List<T>>`): restore the root, the type params and the
    # leaves (`ListFull$generic$bigint` is the view's `ListFull`) — a merge
    # compares views.
    if isinstance(spec, t.EnumSpec):
        if not spec.type_params and spec.root_name in mono_map:
            base_name, base_args = mono_map[spec.root_name]
            def leaf(name: str) -> str:
                return name.split("$generic$", 1)[0]
            return dataclasses.replace(
                spec, root_name=base_name,
                valid_leaf_names=frozenset(leaf(n) for n in spec.valid_leaf_names),
                all_leaf_names=tuple(leaf(n) for n in spec.all_leaf_names),
                path=tuple(leaf(n) for n in spec.path),
                type_params=tuple(__spec_from_mangled(a, mono_map) for a in base_args))
        if spec.type_params:
            return dataclasses.replace(
                spec, type_params=tuple(__spec_from_mangled(a, mono_map) for a in spec.type_params))
    return spec


def __mangled_from_spec(spec: t.TypeSpec) -> t.TypeSpec:
    """Inverse of __spec_from_mangled: a structural `Wrap<Leaf,Int>` recovered by the
    unifier becomes the bare monomorphic name `Wrap$generic$Leaf_Int` (no type
    params). The witness must be specialised against that bare name — the form
    __is_concrete_type_args accepts and the form its already-monomorphised class
    actually has."""
    if isinstance(spec, t.ClassSpec) and spec.type_params:
        arguments = tuple(__mangled_from_spec(a) for a in spec.type_params)
        return dataclasses.replace(spec, name=__create_unique_name(spec.name, arguments), type_params=())
    return spec


def __concrete_instance_interfaces(statements: list[s.Statement], resolver: g.Resolver) -> list[t.ClassSpec]:
    """The concrete interface(s) implemented by each NON-generic `[trait]`
    instance — e.g. `let [trait] _one: _OneStream` implements
    `Stream<One, Int, Never>`.

    These are the known, fully-concrete facts that __bind_where_params matches a
    generic instance's `where` constraints against, to pin down a type parameter
    the interface match alone left unbound. Only non-generic instances are
    collected; a generic one has nothing concrete to offer yet."""
    out: list[t.ClassSpec] = []
    for st in statements:
        if not (isinstance(st, s.LetStatement) and 'trait' in st.attributes and not st.type_params):
            continue
        dt = st.declared_type
        if not isinstance(dt, t.ClassSpec):
            continue
        found = resolver.find_type(dt.name)
        if len(found) != 1 or not isinstance(found[0].statement, s.ClassStatement):
            continue
        cls = found[0].statement
        if cls._all_parents is None:
            continue
        remap = ({p.name: c for p, c in zip(cls.type_params, dt.type_params)}
                 if cls.type_params and len(cls.type_params) == len(dt.type_params) else {})
        for parent in cls._all_parents:
            if not isinstance(parent, t.ClassSpec):
                continue
            iface = t.substitute_placeholders(parent, remap, resolver) if remap else parent
            if isinstance(iface, t.ClassSpec) and iface.is_concrete():
                out.append(iface)
    return out


def __bind_where_params(st: s.LetStatement, mapping: dict[str, t.TypeSpec],
                        instance_ifaces: list[t.ClassSpec],
                        mono_map: dict[str, tuple[str, tuple[t.TypeSpec, ...]]]) -> dict[str, t.TypeSpec]:
    """Fill in instance type parameters that the interface match left unbound, by
    solving the instance's own `where` constraints against the concrete instances
    we already know about.

    Worked example — the error-growing combinator

        _Grow<S, E> : Stream<Grow<S>, Int, E | Bool>  where Stream<S, Int, E>

    has E only in its output union `E | Bool`. Matching that against a concrete
    `Bool` is ambiguous (E=Never, E=Bool, ... all widen to the same union), so E
    comes back unbound. But the `where Stream<S, Int, E>` pins it: with S already
    known to be One, `Stream<One, Int, E>` matched against the known concrete
    instance `Stream<One, Int, Never>` gives E = Never. This only fills what the
    interface match left out; error-preserving combinators bind every parameter
    up front, so for them it does nothing.

    The match is strict and positional (bind_from_constraint_match): a
    concrete anchor position MUST equal the instance's exactly; a target
    placeholder is bound; anything else (e.g. an anchor that is itself still an
    unbound placeholder) rejects the match. Binding a target from an unrelated
    instance would cascade into runaway Map<Map<...>> instantiation.

    This is the MONO-TIME where-discharge; its call-site (pre-monomorphisation)
    counterpart is typespec/algebra.py::solve_trait_constraint. The two are
    deliberately separate — this one consumes `mono_map`, the instantiation
    facts the surrounding worklist loop itself produces, which do not exist at
    the call-site phase — see the design note in docs/compiler-internals.md §3."""
    resolver = g.ResolverRoot([])
    targets = {p.name for p in st.type_params if p.name not in mapping}
    for wc in st.trait_params:
        if not targets:
            break
        wc_sub = t.substitute_placeholders(wc, mapping, resolver)
        if not isinstance(wc_sub, t.ClassSpec):
            continue
        for raw_iface in instance_ifaces:
            # Concrete-instance interfaces come back name-MANGLED (e.g.
            # `Stream$generic$One_bigint_Never`, no structural type params), but
            # the where-constraint is structural — re-inflate to compare.
            iface = __spec_from_mangled(raw_iface, mono_map)
            if not isinstance(iface, t.ClassSpec):
                continue
            binding = t.bind_from_constraint_match(wc_sub, iface, targets)
            if binding:
                mapping = {**mapping, **binding}
                targets = {p.name for p in st.type_params if p.name not in mapping}
                break
    return mapping


def __generic_instance_refs(
    providers: list[tuple[s.LetStatement, t.ClassSpec]],
    constraints: dict[TypeId, t.ClassSpec],
    mono_refs: InstanceRefs,
    instance_ifaces: list[t.ClassSpec],
) -> InstanceRefs:
    """Witness-let instantiations (name, type_args) needed to satisfy `constraints`
    via the generic `providers`. The witness's own `where` becomes a fresh, more
    concrete constraint that a later loop iteration discharges — so nested wrappers
    resolve by recursion."""
    # The mono_map key is a mangled NAME: after redirect an instantiation's
    # identity IS its name alone (type params baked in, then cleared), and the
    # same name serves ClassSpec and EnumSpec reference forms alike — a
    # name-identity lookup, legitimate under the identity ruling.
    mono_map = {__create_unique_name(n, ta): (n, ta) for n, ta in mono_refs.values() if ta}
    extra: InstanceRefs = {}
    for st, pattern in providers:
        names = {p.name for p in st.type_params}
        for constraint in constraints.values():
            if pattern.name != constraint.name:
                continue
            inflated = __spec_from_mangled(constraint, mono_map)
            mapping = t.pattern_binding(pattern, inflated, names, g.ResolverRoot([]))
            if mapping is None:
                continue
            # Interface unification can leave a param undetermined when it only
            # appears in an output union (error-growing combinators); solve the
            # let's `where` constraints to bind it — but ONLY when the interface
            # match genuinely named this instance: it bound something, and every
            # still-unbound param lives solely in a union position (otherwise the
            # constraint isn't really for this instance and where-solving would
            # cascade across unrelated instances).
            unbound = [p for p in st.type_params if p.name not in mapping]
            if (unbound and mapping
                    and all(not __appears_outside_union(pattern, p.name) for p in unbound)):
                mapping = __bind_where_params(st, mapping, instance_ifaces, mono_map)
            if not all(p.name in mapping for p in st.type_params):
                continue
            type_args = tuple(__mangled_from_spec(mapping[p.name]) for p in st.type_params)
            if __is_concrete_type_args(type_args):
                extra.setdefault(__instance_key(st.name, type_args), (st.name, type_args))
    return extra


# Monomorphisation-round bound: legitimate transitive instantiation chains
# stabilise in a handful of rounds; a loop still minting new instantiations
# after this many is deepening without bound (mutual polymorphic recursion —
# the direct case is caught structurally, see the detector in the loop).
_MAX_MONO_ROUNDS = 64


def __convert_generics_iterative(files: list[SourceFile]) -> "tuple[list[SourceFile], list]":
    """
    Iteratively convert generics to concrete specialized versions.
    Keeps iterating until no new specialized statements are created — or until
    an instantiation's type arguments exceed _MAX_TYPE_ARG_DEPTH, which means
    polymorphic recursion is minting ever-deeper instantiations (returned as
    compile errors, second element).
    """
    from parsing.parselib import Error
    from parsing.tokenizer import LineRef
    # Track ALL specialized enum names across all iterations so that
    # __finalize_specialized_enum_specs can rebuild their _enum_spec after
    # every redirect pass.  A specialized enum's all_fields may reference
    # another specialized enum (e.g. Dict's DictNode.bucket: _DictBucket<K,V>)
    # that was created in a later iteration; rebuilding on every iteration
    # ensures all_fields stays current as new redirections become available,
    # which is critical for mark_complex_enums to detect recursive cycles.
    all_specialized_enum_names: set[str] = set()
    # Concrete `where` constraints seen so far, accumulated across iterations so a
    # generic instance can be discharged once its constraint first appears.
    seen_constraints: dict[TypeId, t.ClassSpec] = {}
    # Every (generic-name, concrete type_args) ever specialised, so a mangled
    # name in a constraint can be re-inflated to the structure the unifier needs.
    seen_mono_refs: InstanceRefs = {}

    for _round in range(_MAX_MONO_ROUNDS):
        # The requests are the program's as the round began: each file's
        # found on its own, and joined in file order. Each file then makes its
        # own specialisations and redirects its own references.
        # Step 1: Find all concrete instantiations
        data_refs, type_refs = __joined_refs(scan_each_file(files, __find_concrete_instantiations))
        seen_mono_refs = __merge_refs(seen_mono_refs, __merge_refs(data_refs, type_refs))

        # Step 1b: Generic trait instances are selected by constraint discharge,
        # not by an explicit type-param reference. Discharge the constraints seen
        # so far against the generic instances, seeding witness-let refs.
        resolver = root_resolver_of_files(files)
        for constraints in scan_each_file(files, __collect_concrete_constraints):
            for key, constraint in constraints.items():
                seen_constraints.setdefault(key, constraint)
        providers = [provider for found in scan_each_file(
                         files, lambda statements: __generic_instance_providers(statements, resolver))
                     for provider in found]
        interfaces = [interface for found in scan_each_file(
                          files, lambda statements: __concrete_instance_interfaces(statements, resolver))
                      for interface in found]
        data_refs = __merge_refs(data_refs, __generic_instance_refs(providers, seen_constraints, seen_mono_refs,
                                                                    interfaces))

        if not data_refs and not type_refs:
            # No concrete instantiations found - we're done iterating
            break

        # Step 2: Create specialized versions for matching NamedStatements,
        # each file's.
        made = __create_specialized_statements(files, data_refs, type_refs)
        specialized = [statement for specialisations in made for statement in specialisations]

        # Step 2b: Scan newly-created specialized statements for extra concrete refs
        # that arose from type substitution.  Example: when get$generic$bigint_bigint is
        # created, substituting K→bigint transforms EnumSpec('Dict@...', type_params=(K,V))
        # in a match arm's type_spec to EnumSpec('Dict@...', type_params=(bigint,bigint)).
        # That concrete ref was NOT in data_refs (all pre-existing stmts had it redirected
        # in an earlier iteration), so __replace_concrete_references would miss it.
        # Fix: collect those refs from `specialized`, but only if their specialized target
        # already exists (created in a prior iteration) to avoid premature creation.
        if specialized:
            extra_data, extra_type = __joined_refs([__find_concrete_instantiations(specialisations)
                                                    for specialisations in made])
            existing_names = {statement.name for statement in program_statements(files)}
            extra_data = {k: (n, tp) for k, (n, tp) in extra_data.items()
                          if __create_unique_name(n, tp) in existing_names}
            extra_type = {k: (n, tp) for k, (n, tp) in extra_type.items()
                          if __create_unique_name(n, tp) in existing_names}
            if extra_data or extra_type:
                data_refs = __merge_refs(data_refs, extra_data)
                type_refs = __merge_refs(type_refs, extra_type)

        new_enum_names = {statement.name for statement in specialized if isinstance(statement, s.EnumStatement)}
        all_specialized_enum_names |= new_enum_names

        # Step 3: Replace concrete references with specialized names in ALL of
        # a file's statements (including its newly specialized ones).  We do
        # this even when `specialized` is empty because a specialized statement
        # created in the *previous* iteration may carry un-redirected refs (e.g.
        # ClassSpec<bigint> in trait_params that only became concrete after K
        # was substituted).  The redirect is cheap; skipping it causes
        # LookupError in __resolve_trait_references.
        # Step 4: Rebuild _enum_spec for ALL specialized enum statements now that
        # variant parameter types may have been redirected to concrete names.
        # We rebuild every known specialized enum (not just this iteration's new
        # ones) so that cross-enum field references (e.g. Dict.bucket pointing
        # to _DictBucket$generic$…) get updated as soon as the redirect lands.
        def redirected(file: SourceFile, specialisations: list[s.Statement]) -> SourceFile:
            rewritten = __replace_concrete_references(file.statements + specialisations, data_refs, type_refs)
            if all_specialized_enum_names:
                rewritten = __finalize_specialized_enum_specs(rewritten, all_specialized_enum_names)
            return dataclasses.replace(file, statements=rewritten)

        files = each_file_with(files, made, redirected)

        if not specialized:
            # No new specialisations were needed; refs have been redirected.
            break

    else:
        # Still minting new instantiations after every allowed round: the
        # instantiation graph is deepening without bound — polymorphic
        # recursion (`depth<T>` calling `depth<Wrap<T>>` needs a fresh
        # `depth<Wrap<Wrap<...>>>` per round, so its per-generic instantiation
        # count is about the round cap; legitimate generics sit far below).
        # Blame the generics with runaway counts, at their declarations.
        from collections import Counter
        counts = Counter(n for n, _ in seen_mono_refs)
        offenders = sorted(n for n, cnt in counts.items() if cnt >= _MAX_MONO_ROUNDS // 2)
        by_name = {statement.name: statement for statement in program_statements(files)}
        if offenders:
            return files, [Error(
                by_name[n].line_ref if n in by_name else LineRef.synthetic("$generics", 1, 1),
                f"polymorphic recursion: `{g.simple_name(g.bare_name(n))}` is "
                f"instantiated at ever-deeper type arguments ({counts[n]} distinct "
                f"instantiations without stabilising) — a recursive call must use "
                f"the function's own type parameters, not a compound of them "
                f"(e.g. Wrap<T>)") for n in offenders]
        return files, [Error(LineRef.synthetic("$generics", 1, 1),
            f"generic instantiation did not stabilise after {_MAX_MONO_ROUNDS} "
            f"rounds — likely polymorphic recursion through mutually recursive "
            f"generics; recursive calls must use the functions' own type "
            f"parameters")]

    # After iterations are stable, prune unused generics
    return each_file(files, __prune_unused_generics), []


def __implements_trait(resolver: g.Resolver, tr: s.LetStatement,
                       trait_spec: t.ClassSpec) -> bool:
    """Does this `[trait]` record let provide `trait_spec`?"""
    if not isinstance(tr.declared_type, t.ClassSpec):
        return False
    classes = resolver.find_type(tr.declared_type.name)
    if len(classes) != 1 or not isinstance(classes[0].statement, s.ClassStatement):
        return False
    cls = classes[0].statement
    if cls._all_parents is None:
        return False
    # A monomorphised witness declares its parents with MANGLED inner
    # names (Sized<List$generic$Int>) while the demanded scope is
    # structural (Sized<List<Int>>): compare against both spellings.
    mangled_args = tuple(__mangled_from_spec(a) for a in trait_spec.type_params)
    return any(isinstance(p, t.ClassSpec) and p.name == trait_spec.name
               and (not trait_spec.type_params
                    or p.type_params == trait_spec.type_params
                    or p.type_params == mangled_args)
               for p in cls._all_parents)


def __trait_display(spec: t.ClassSpec) -> str:
    """`BasicEquality<(bigint,bigint)>` rather than the dataclass repr.

    Post-monomorphisation a trait's arguments live in its MANGLED name
    (`System::BasicEquality@LvjUpB$generic$(bigint,bigint)`), not in
    type_params — bare_name would throw them away, and they are the whole
    point of the message."""
    head, sep, args = spec.name.partition("$generic$")
    base = g.bare_name(head)
    if sep:
        return f"{base}<{args}>"
    # No `$generic$` means the trait was never monomorphised (nothing demanded
    # it concretely). Show the bare name only — rendering placeholder params
    # adds nothing and would have to be mirrored spec-for-spec in the port.
    return base


def report_undischarged_traits(files: list[SourceFile]) -> "list":
    """Post-monomorphisation guard, the counterpart of
    report_unresolved_generic_calls for TRAIT scope.

    A reference that still resolves to TRAIT scope after
    __resolve_trait_references has run found no single provider for its
    constraint — nothing implements it, or several things do. Codegen has no
    representation for that and dies with
    `Reference to ResolvedScope.TRAIT ... not implemented yet`, pointing at
    the trait METHOD rather than at the constraint that went unsatisfied.

    Report it at the use site, naming the constraint. Run AFTER the redirect,
    so anything legitimately rewritten is already gone and what remains is
    exactly what would have crashed."""
    from parsing.parselib import Error
    resolver = root_resolver_of_files(files)
    traits = resolver.get_traits()

    def undischarged_in(statements: list[s.Statement]) -> dict[str, Error]:
        """One file's unsatisfied constraints, each with the error at its first
        use."""
        errors: dict[str, Error] = {}

        def scan(scope: g.Resolver, thing):
            if not isinstance(thing, e.NamedExpression):
                return rw.UNCHANGED
            trait_spec = thing.resolved_trait_scope
            if trait_spec is None:
                found = scope.find_data(thing.name)
                if len(found) != 1 or found[0].scope != g.ResolvedScope.TRAIT:
                    return rw.UNCHANGED
                trait_spec = found[0].trait_scope
            if not isinstance(trait_spec, t.ClassSpec):
                return rw.UNCHANGED
            providers = [provider for provider in traits if __implements_trait(resolver, provider, trait_spec)]
            if len(providers) == 1:
                return rw.UNCHANGED
            shown = __trait_display(trait_spec)
            method = g.simple_name(g.bare_name(thing.name))
            errors.setdefault(shown, Error(
                thing.line_ref,
                (f"no instance of {shown} (needed by `{method}`)" if not providers
                 else f"{len(providers)} instances of {shown} are in scope "
                      f"(needed by `{method}`) — the choice is ambiguous")))
            return rw.UNCHANGED

        for statement in statements:
            if getattr(statement, "type_params", None):
                continue  # a surviving generic template: its TRAIT refs are legitimately
                          # unbound, exactly as report_unresolved_generic_calls assumes
            statement.search_and_replace(resolver, scan)
        return errors

    # One error per unsatisfied CONSTRAINT, not per reference: a single
    # missing instance otherwise reports once per `==`/`hashOf` call inside
    # the monomorphised container.
    errors: dict[str, Error] = {}
    for found in scan_each_file(files, undischarged_in):
        for shown, error in found.items():
            errors.setdefault(shown, error)
    return list(errors.values())


def __resolve_trait_references(files: list[SourceFile]) -> list[SourceFile]:
    """
    After monomorphization, replace TRAIT-scope function references with DotExpressions
    on the concrete [trait] provider instance.

    When a specialized function like testIt$generic$Int has a `where Add<Int>` clause,
    calls to `+` inside the body resolve to TRAIT scope via _find_trait_data.  This
    pass finds the [trait] let statement whose declared type is assignment-compatible
    with the required trait spec (e.g. AddInt implements Add<Int>) and rewrites the
    NamedExpression as DotExpression(provider, method), so codegen sees a normal
    method call.  discover_global_function_calls then optimises the vtable dispatch to
    a direct call where only one implementation exists.
    """
    resolver = root_resolver_of_files(files)
    traits = resolver.get_traits()

    def implements_trait(tr: s.LetStatement, trait_spec: t.ClassSpec) -> bool:
        return __implements_trait(resolver, tr, trait_spec)

    def redirect(r: g.Resolver, thing):
        if not isinstance(thing, e.NamedExpression):
            return rw.UNCHANGED

        # Use the trait_scope recorded during compilation if available, otherwise derive it.
        if thing.resolved_trait_scope is not None:
            trait_spec = thing.resolved_trait_scope
        else:
            datas = r.find_data(thing.name)
            if len(datas) != 1 or datas[0].scope != g.ResolvedScope.TRAIT:
                return rw.UNCHANGED
            trait_spec = datas[0].trait_scope
            if not isinstance(trait_spec, t.ClassSpec):
                return rw.UNCHANGED

        providers = [tr for tr in traits if implements_trait(tr, trait_spec)]
        if len(providers) != 1:
            return rw.UNCHANGED

        provider = providers[0]
        provider_type = provider.declared_type
        if not isinstance(provider_type, t.ClassSpec):
            return rw.UNCHANGED

        provider_classes = r.find_type(provider_type.name)
        if len(provider_classes) != 1:
            return rw.UNCHANGED
        provider_class = provider_classes[0].statement
        if not isinstance(provider_class, s.ClassStatement):
            return rw.UNCHANGED

        # Find the concrete method on the provider class by simple name
        simple = g.simple_name(thing.name)
        method_datas = provider_class.find_data(r, simple)
        if not method_datas:
            return rw.UNCHANGED

        # The provider's method must match the interface method's concrete type
        # — even when it is the only candidate. A lone candidate of another
        # signature (an overload, not this method's override) would bind the
        # call to a function of the wrong arity: wrong code, or a crash. The
        # program was checked during convergence, so that can only be a
        # compiler bug (member lookup lost the override): say so here.
        iface_type = _concrete_interface_method_type(r, trait_spec, thing.name)
        if iface_type is not None:
            verdicts = [(md, t.trivially_assignable_equals(r, iface_type, md.statement.get_type()))
                        for md in method_datas]
            matching = [md for md, v in verdicts if v]
            if len(matching) == 1:
                method_datas = matching
            elif len(verdicts) == 1 and verdicts[0][1] is False:
                raise ValueError(f"compiler bug: trait method `{thing.name}` at {thing.line_ref} "
                                 f"would bind to `{method_datas[0].unique_name}` of "
                                 f"`{provider_class.name}`, which has another signature")

        if len(method_datas) != 1:
            return rw.UNCHANGED

        provider_expr = e.NamedExpression(thing.line_ref, provider.name)
        return e.DotExpression(thing.line_ref, provider_expr, method_datas[0].unique_name)

    return each_file(files, lambda statements: [rw.resolved(statement.search_and_replace(resolver, redirect), statement)
                                                for statement in statements])


def _concrete_interface_method_type(r: g.Resolver, trait_spec: t.ClassSpec, name: str) -> t.TypeSpec | None:
    """The type of interface method `name` (an exact, hashed name) with the
    interface's type parameters replaced by `trait_spec`'s arguments, or None
    when it cannot be found."""
    iface_classes = r.find_type(trait_spec.name)
    if len(iface_classes) != 1 or not isinstance(iface_classes[0].statement, s.ClassStatement):
        return None
    iface_cls = iface_classes[0].statement
    iface_mds = iface_cls.find_data(r, name)
    if len(iface_mds) != 1 or not isinstance(iface_mds[0].statement, s.FunctionStatement):
        return None
    iface_type = iface_mds[0].statement.get_type()
    if iface_type is None or not (iface_cls.type_params and trait_spec.type_params):
        return iface_type
    mapping = {p.name: c for p, c in zip(iface_cls.type_params, trait_spec.type_params)}
    def sub(_, node):
        if isinstance(node, t.GenericPlaceholderSpec) and node.name in mapping:
            return mapping[node.name]
        return rw.UNCHANGED
    return rw.resolved(iface_type.search_and_replace(r, sub), iface_type)


def report_unresolved_generic_calls(files: list[SourceFile]) -> "list":
    """Post-monomorphisation guard: a reference from NON-generic code to a
    still-generic function means call-site inference could not ground its type
    arguments (nothing in the arguments or the expected type mentioned them).
    Report that at the use site as a compile error — the alternative is a
    checked_cast crash deep inside codegen once the pruned template's type
    comes back None."""
    from parsing.parselib import Error
    from pyast.expression.access import NamedExpression
    resolver = root_resolver_of_files(files)

    def unresolved_in(statements: list[s.Statement]) -> list[Error]:
        errors: list[Error] = []

        def scan(scope: g.Resolver, thing):
            if not isinstance(thing, NamedExpression):
                return rw.UNCHANGED
            found = scope.find_data(thing.name)
            arguments = thing.type_params or ()
            free = any(t.has_free_placeholders(argument, scope) for argument in arguments)
            unresolved = False
            if (len(found) == 1
                    and isinstance(found[0].statement, s.FunctionStatement)
                    and (found[0].statement.type_params or ())):
                # The template survived pruning: the use is fine only when it
                # carries a full, ground set of type arguments.
                unresolved = len(arguments) != len(found[0].statement.type_params) or free
            elif not found and '@' in thing.name and arguments and free:
                # Dangling reference: the name WAS resolved (it carries the @-hash)
                # but its generic template has been pruned, and the use still holds
                # unbound placeholders — inference never grounded this call.
                unresolved = True
            if unresolved:
                name = g.simple_name(g.bare_name(thing.name))
                errors.append(Error(thing.line_ref,
                    f"cannot infer the type arguments of generic function "
                    f"`{name}` here — write them explicitly: {name}<...>(...)"))
            return rw.UNCHANGED

        for statement in statements:
            if getattr(statement, "type_params", None):
                continue  # a surviving generic template: its body is legitimately generic
            statement.search_and_replace(resolver, scan)
        return errors

    return [error for errors in scan_each_file(files, unresolved_in) for error in errors]


def convert_generic_to_concrete(files: list[SourceFile]) -> "tuple[list[SourceFile], list]":
    """
    Monomorphization pass: Convert generic statements to concrete specialized versions.

    This lowering pass:
    1. Finds all concrete instantiations of generic functions/classes (where type_params are not GenericPlaceholderSpec)
    2. Creates specialized versions of generic statements for each unique concrete type argument combination
    3. Replaces all concrete references to generics with references to specialized versions
    4. Iterates until stable (handles nested/transitive generic instantiations)
    5. Prunes unused generic definitions after iteration completes

    Example:
        fun doNothing<T>(x: T): T = x
        let a = doNothing<Int>(42)
        let b = doNothing<String>("hi")

    Becomes:
        fun doNothing$generic$int32(x: int32): int32 = x
        fun doNothing$generic$str(x: str): str = x
        let a = doNothing$generic$int32(42)
        let b = doNothing$generic$str("hi")

    Handles transitive generics:
        fun wrapper<T>(x: T): T = helper<T>(x)
        fun helper<T>(x: T): T = x
        let a = wrapper<Int>(42)

    First iteration finds wrapper<Int>, creates wrapper$generic$int32.
    Inside wrapper$generic$int32, helper<Int> is now concrete (T was replaced with Int).
    Second iteration finds helper<Int>, creates helper$generic$int32.
    Third iteration finds no new instantiations, prunes original generics.
    """
    converted, errors = __convert_generics_iterative(files)
    if errors:
        return files, errors
    return __resolve_trait_references(converted), []
