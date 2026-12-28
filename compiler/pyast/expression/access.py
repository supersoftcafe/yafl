from __future__ import annotations

from typing import Callable, Any
import dataclasses
import pyast.enum_tree as enum_tree
import pyast.rewrite as rw
from dataclasses import dataclass, field
from functools import reduce

from langtools import checked_cast
from parsing.tokenizer import LineRef
from parsing.parselib import Error

import codegen.ops as cg_o
import codegen.param as cg_p
import codegen.typedecl as cg_t

import pyast.resolver as g
import pyast.statement as s
import pyast.typespec as t
import pyast.hints as h
import pyast.utils as u
from pyast import inference, union_repr
from pyast.expression.base import Expression
from pyast.expression.literal import StringExpression, is_literal_value
from pyast.expression.tuple_expr import TupleExpression


def _foreign_symbol(statement: s.FunctionStatement) -> str | None:
    """Return the C symbol name if stmt has [foreign("symbol")], else None."""
    foreign_attr = statement.attributes.get("foreign")
    if (isinstance(foreign_attr, TupleExpression)
            and len(foreign_attr.expressions) == 1
            and isinstance(foreign_attr.expressions[0].value, StringExpression)):
        return foreign_attr.expressions[0].value.value
    return None



def _is_impure(statement: s.FunctionStatement) -> bool:
    """Return True if stmt has the [impure] attribute."""
    return "impure" in statement.attributes



def _is_sync(statement: s.FunctionStatement) -> bool:
    """Return True if stmt has the [sync] attribute."""
    return "sync" in statement.attributes


def _stored_or_read(resolver: g.Resolver, statement: s.Statement, is_global: bool,
                    owner: s.ClassStatement | None = None) -> t.TypeSpec | None:
    """The type a statement has or, until one is stored, what its value says.
    `owner`: the class it is a method of."""
    stored = statement.get_type()
    if (isinstance(statement, s.FunctionStatement) and statement.return_type is None
            and statement.body is not None):
        if owner is not None:
            scope = owner.method_body_scope(statement, resolver.root())
        else:
            scope = statement.body_scope(statement.global_scope(resolver.root()) if is_global else resolver)
        result = g.read_inferred(resolver, statement.name, scope, statement.body, not is_global and owner is None)
        return dataclasses.replace(stored, result=result)
    # A literal or a plain name is no junction and calls nothing, so waiting for
    # its own compile loses nothing; a parameter's default is always one, and
    # does not type the parameter.
    if (stored is None and isinstance(statement, s.LetStatement) and statement.default_value is not None
            and not is_literal_value(statement.default_value)
            and not isinstance(statement.default_value, NamedExpression)):
        scope = statement.global_scope(resolver.root()) if is_global else resolver
        return g.read_inferred(resolver, statement.name, scope, statement.default_value, not is_global)
    return stored


def _enum_members(resolver: g.Resolver, espec: "t.EnumSpec"):
    """The fields a value of type `espec` has: those declared at its level of
    the enum or at a parent level — never a sub-type's. DERIVED from the
    statement (identity vs state: the statement is the current truth). Fields
    are template-shaped; the caller substitutes type params on read."""
    root = resolver.find_enum(espec.root_name)
    if root is None:
        return []   # unreachable root (pruned): no fields to resolve against
    return enum_tree.visible_fields(root, espec.path)


def _substitute_class_type_params(
        resolver: g.Resolver,
        receiver: t.ClassSpec,
        cdecl: s.ClassStatement,
        field_type: t.TypeSpec | None,
) -> t.TypeSpec | None:
    # Map the class's declared placeholders to the receiver's concrete
    # type arguments and rewrite placeholders inside the field's declared
    # type. Mirrors the parent-class substitution in ClassStatement.compile
    # so that e.g. `b: Box<Int>` → `b.value: Int` (not the bare `T`).
    if field_type is None or not cdecl.type_params or not receiver.type_params:
        return field_type
    mapping = {p.name: concrete for p, concrete in zip(cdecl.type_params, receiver.type_params)}
    return t.substitute_placeholders(field_type, mapping, resolver)


def _substitute_enum_type_params(
        resolver: g.Resolver,
        receiver: t.EnumSpec,
        field_type: t.TypeSpec | None,
) -> t.TypeSpec | None:
    # The enum analogue of _substitute_class_type_params: a generic enum's
    # variant fields are stored against the enum's placeholders (`value: T`), so
    # reading a field off a concrete instantiation (`Chain<String>`) must map the
    # enum's declared placeholders to the receiver's type arguments. Without this,
    # match-arm binders kept the placeholder type (`link.value: T`, not String).
    if field_type is None or not receiver.type_params:
        return field_type
    decl = resolver.find_type(receiver.root_name)
    if not decl or len(decl) != 1:
        return field_type
    placeholders = getattr(decl[0].statement, "type_params", ()) or ()
    if len(placeholders) != len(receiver.type_params):
        return field_type
    mapping = {ph.name: concrete for ph, concrete in zip(placeholders, receiver.type_params)}
    return t.substitute_placeholders(field_type, mapping, resolver)



def candidate_signature(resolver: g.Resolver, x: g.Resolved[s.DataStatement]) -> t.TypeSpec | None:
    """A candidate's type with its TRAIT scope's type arguments applied, so
    `Plus<Int>::+` reads as `(Int, Int): Int` rather than the declaration's
    `(TVal, TVal): TVal`."""
    xtype = x.statement.get_type()
    if (x.scope == g.ResolvedScope.TRAIT
            and x.trait_scope is not None
            and x.owner_class is not None):
        mapping = {p.name: c for p, c in zip(x.owner_class.type_params, x.trait_scope.type_params)}
        xtype = t.substitute_placeholders(xtype, mapping, resolver)
    return xtype


def _no_overload_error(resolver: g.Resolver, line_ref: LineRef, name: str, shape: t.CallableSpec,
                       datas: list[g.Resolved[s.DataStatement]]) -> Error:
    """Nothing among `datas` has the expected shape: the load's own error."""
    from pyast.expression.call import no_overload_error
    return no_overload_error(
        line_ref, name, shape, [candidate_signature(resolver, d) for d in datas])


def _narrowed_by_call(resolver: g.Resolver, expected_type: t.TypeSpec | None,
                      datas: list[g.Resolved[s.DataStatement]]) -> list[g.Resolved[s.DataStatement]]:
    """A load's candidates narrowed by the function type it is expected to
    have (a call's shape, or a function value's type). Any other expected
    type leaves them alone."""
    if isinstance(expected_type, t.CallableSpec):
        return _resolve_overloads(resolver, expected_type, datas)
    return datas


def _shape_known(expected_type: t.TypeSpec | None) -> bool:
    """Can the expected type tell candidates apart? A call whose argument
    failed has an untyped entry: every candidate might take it, so several
    left are UNDECIDED, not ambiguous, and the argument's error is the cause."""
    return not (isinstance(expected_type, t.CallableSpec)
                and any(e.type is None for e in expected_type.parameters.entries))


def _resolve_overloads(resolver: g.Resolver, expected_type: t.TypeSpec | None, candidates: list[g.Resolved[s.DataStatement]]) -> list[g.Resolved[s.DataStatement]]:
    """The candidates a load expected to have `expected_type` may be. A sole
    candidate is never narrowed away: it is the load's only reading, and
    check reports a mismatch against it."""
    if len(candidates) <= 1:
        return candidates
    return _narrowed_by_shape(resolver, expected_type, candidates)


def _rejected_choice(resolver: g.Resolver, expected_type: t.TypeSpec | None,
                     written: str, chosen: g.Resolved[s.DataStatement]) -> bool:
    """Does the evidence a load has now reject the overload it chose earlier?
    The choice may have been made while an argument had no type (#175): every
    other candidate was rejected and this one was only undecided. Once the
    argument is typed, a definite mismatch undoes it, so the load chooses again
    from the name as `written`. Only a definite rejection does: a choice the
    shape merely no longer singles out (a generic body after
    monomorphisation) stands."""
    if not isinstance(expected_type, t.CallableSpec) or t.contains_named_spec(expected_type):
        return False
    rivals = resolver.find_data(written)
    return (rivals.complete and len(rivals) > 1
            and not _narrowed_by_shape(resolver, expected_type, [chosen]))


def _narrowed_by_shape(resolver: g.Resolver, expected_type: t.TypeSpec | None, candidates: list[g.Resolved[s.DataStatement]]) -> list[g.Resolved[s.DataStatement]]:
    # Partition by verdict: definite matches (True) win over undecided ones
    # (None) when both are present. The undecided bucket is only returned
    # when no candidate matches definitively. This gives specific-beats-
    # generic dispatch — e.g. `0 == 1` picks `BasicEquality<Int>::==` over
    # the in-scope-but-unconstrained `BasicEquality<K>::==`.
    def candidate_type(x: g.Resolved[s.DataStatement]) -> t.TypeSpec | None:
        # The trait scope's arguments first (candidate_signature), so a trait
        # method compares as the use site calls it.
        other_type = candidate_signature(resolver, x)
        # The candidate's OWN generic parameters are wildcards: instantiating
        # this candidate can bind them to whatever the argument holds, so no
        # structural mismatch through them may reject it. Substituting an
        # unresolvable NamedSpec makes every comparison through such a slot
        # undecided (None) — crucially even where callable-parameter
        # contravariance puts the placeholder on the ground side of the
        # comparison (the `f: (:TIn): TOut` parameter of the union `?>`
        # against a concrete lambda). A placeholder the candidate does NOT
        # own (the caller's own `K` inside a generic template) stays as-is
        # and keeps rejecting concrete instances, which is what routes
        # template-internal calls to the `where`-constraint's method.
        own = getattr(x.statement, "type_params", None) or ()
        if own:
            wildcards = {p.name: t.NamedSpec(x.statement.line_ref, "$overload$wildcard")
                         for p in own}
            other_type = t.substitute_placeholders(other_type, wildcards, resolver)
        # A GENERIC ambient instance's placeholders are equally the
        # candidate's own: the instance is a family, and instantiating this
        # member can bind them to whatever the use site holds.
        if x.instance_params:
            wildcards = {n: t.NamedSpec(x.statement.line_ref, "$overload$wildcard")
                         for n in x.instance_params}
            other_type = t.substitute_placeholders(other_type, wildcards, resolver)
        return other_type

    def partition(expected: t.TypeSpec | None) -> list[g.Resolved[s.DataStatement]]:
        truthy: list[g.Resolved[s.DataStatement]] = []
        maybe: list[g.Resolved[s.DataStatement]] = []
        for x in candidates:
            b = t.trivially_assignable_equals(resolver, expected, candidate_type(x))
            if b is True:
                truthy.append(x)
            elif b is None:
                maybe.append(x)
        return truthy if truthy else maybe

    survivors = partition(expected_type)
    if survivors or not isinstance(expected_type, t.CallableSpec) or expected_type.result is None:
        return survivors
    # Every candidate was rejected and the expected shape is a CALL: the result
    # slot is the usual culprit — a call in a union-typed position expects
    # `Int|Err` while every candidate returns a member, and callables demand
    # bidirectional result equivalence (correct for function VALUES, which get
    # no implicit thunk). A CALL owns its own result conversion, so retry on
    # the parameters alone; a unique winner widens into the union at the call.
    return partition(dataclasses.replace(expected_type, result=None))



# Sentinel: two levels on the value's path declare the same bare field name.
_AMBIGUOUS_ENUM_FIELD = object()


def _enum_member(resolver: g.Resolver, espec: t.EnumSpec, bare: str):
    """Resolve bare field name `bare` against a value of type `espec`: the
    (unique_name, type) pair, None when its level and parents declare no such
    field, or _AMBIGUOUS_ENUM_FIELD."""
    cands = [(fn, ft) for fn, ft in _enum_members(resolver, espec) if g.match_name(fn, bare)]
    if len(cands) > 1:
        return _AMBIGUOUS_ENUM_FIELD
    return cands[0] if cands else None


def _private_error(line_ref, name: str, hidden) -> Error:
    """A written name that resolved to nothing because every candidate is
    private to a namespace the code cannot see (#17)."""
    return g.private_error(line_ref, name, g.namespace_of(hidden[0].unique_name))


def _member_privacy(resolver: g.Resolver, line_ref, name: str, owner: str) -> list[Error]:
    """A member's namespace is its class's or enum's (#17)."""
    owner_namespace = g.namespace_of(owner)
    if g.can_see(resolver.viewer_namespace(), owner_namespace, name):
        return []
    return [g.private_error(line_ref, name, owner_namespace)]


@dataclass
class DotExpression(Expression):
    base: Expression
    name: str
    # A tuple field read by POSITION. Field names are sugar for the program
    # as written: lowering/field_names.py turns every name into the position
    # it meant, once, before monomorphisation, and from there on `index` is
    # the field and `name` only what the author wrote.
    index: int | None = None

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Expression:
        return rw.rewrite(self, replace, resolver,
            base=self.base.search_and_replace(resolver, replace))

    def tuple_entry(self, entries: tuple) -> "tuple[int, t.TupleEntrySpec] | None":
        """The entry of a tuple this read names: by position once names are
        erased, by name before."""
        if self.index is not None:
            return (self.index, entries[self.index]) if self.index < len(entries) else None
        return next(((i, en) for i, en in enumerate(entries) if en.name == self.name), None)

    def get_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        btype = self.base.get_type(resolver)
        match btype:
            case t.TupleSpec(entries=entries):
                found = self.tuple_entry(entries)
                return found[1].type if found else None
            case t.ClassSpec() as cspec:
                cdecl = resolver.find_type(cspec.name)
                if not cdecl or len(cdecl) > 1:
                    raise ValueError("A resolved class is later resolving incorrectly. Probably a compiler bug.")
                cdecl = cdecl[0].statement
                if not isinstance(cdecl, s.ClassStatement):
                    raise ValueError("A resolved class is later resolving to a wrong type. Probably a compiler bug.")
                datas = cdecl.find_data(resolver, self.name)
                # An incomplete search can't give a trustworthy type yet.
                if datas.complete and len(datas) == 1:
                    return _substitute_class_type_params(
                        resolver, cspec, cdecl,
                        _stored_or_read(resolver, datas[0].statement, False, datas[0].owner_class or cdecl))
            case t.EnumSpec() as espec:
                ft = next((ft for fn, ft in _enum_members(resolver, espec) if fn == self.name), None)
                return _substitute_enum_type_params(resolver, espec, ft)
        return None


    def compile(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> tuple[Expression, list[s.Statement], h.Hints]:
        base, new_statements, hints = self.base.compile(resolver, None)
        name = self.name

        btype = base.get_type(resolver)
        match btype:
            case t.TupleSpec():
                pass  # field name is already the tuple entry name
            case t.ClassSpec(_, cname):
                cdecl = resolver.find_type(cname)
                if not cdecl or len(cdecl) > 1:
                    raise ValueError()
                cdecl = cdecl[0].statement
                if not isinstance(cdecl, s.ClassStatement):
                    raise ValueError()
                datas = cdecl.find_data(resolver, self.name)
                if not datas.complete:
                    hints = h.merge(hints, h.unsettled())
                else:
                    datas = _resolve_overloads(resolver, expected_type, datas)
                    if len(datas) == 1:
                        name = datas[0].unique_name
            case t.EnumSpec() as espec:
                if '@' not in self.name:
                    match_field = _enum_member(resolver, espec, self.name)
                    if match_field not in (None, _AMBIGUOUS_ENUM_FIELD):
                        name = match_field[0]

        expression = dataclasses.replace(self, base=base, name=name)
        # A field read owns its conversion to the receiver (an `A`-typed field
        # into an `A|None` slot). A method load (CallableSpec expected) never
        # converts.
        from pyast.expression.conversion import converted
        return converted(expression, expected_type, resolver), new_statements, hints

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list[Error]:
        return self.base.check(resolver, None) + self.__field_errors(resolver, expected_type)

    def __field_errors(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list[Error]:
        btype = self.base.get_type(resolver)
        match btype:
            case t.TupleSpec(entries=entries):
                if not self.tuple_entry(entries):
                    return [Error(self.line_ref, f"Could not find field {self.name}")]
                return []
            case t.ClassSpec(_, cname):
                cdecl = resolver.find_type(cname)
                if not cdecl or len(cdecl) > 1:
                    raise ValueError()
                cdecl = cdecl[0].statement
                if not isinstance(cdecl, s.ClassStatement):
                    raise ValueError(self.line_ref, "Does not reference a class")
                datas = cdecl.find_data(resolver, self.name)
                if not datas:
                    return [Error(self.line_ref, f"Could not find a field named {self.name}")]
                narrowed = _narrowed_by_call(resolver, expected_type, datas)
                if not narrowed:
                    return [_no_overload_error(resolver, self.line_ref, self.name, expected_type, datas)]
                if len(narrowed) > 1:
                    return ([Error(self.line_ref, f"Ambiguous reference to field named {self.name}")]
                            if _shape_known(expected_type) else [])
                return _member_privacy(resolver, self.line_ref, self.name, cname)
            case t.EnumSpec() as espec:
                found = _enum_member(resolver, espec, self.name)
                if found is _AMBIGUOUS_ENUM_FIELD:
                    return [Error(self.line_ref, f"Ambiguous reference to field named {self.name}")]
                if found is None:
                    return [Error(self.line_ref, f"Could not find field {self.name}")]
                return _member_privacy(resolver, self.line_ref, self.name, espec.root_name)
        return []

    def generate(self, resolver: g.Resolver) -> g.OperationBundle:
        base_bundle = self.base.generate(resolver)
        btype = self.base.get_type(resolver)
        match btype:
            case t.TupleSpec(entries=entries):
                # By position only: a read that still has just a name here
                # was missed by lowering/field_names.py.
                if self.index is None or self.index >= len(entries):
                    raise ValueError(f"compiler bug: tuple field read `.{self.name}` at "
                                     f"{self.line_ref} reached code generation with no position")
                result_var = cg_p.StructField(base_bundle.result_var, f"_{self.index}")
                return base_bundle + g.OperationBundle((), (), result_var)

            case t.ClassSpec(_, cname):
                cdecl = checked_cast(s.ClassStatement, resolver.find_type(cname)[0].statement)
                data = cdecl.find_data(resolver, self.name)[0].statement
                xtype = data.get_type().generate(resolver)

                if not isinstance(data, s.FunctionStatement):
                    result_var = cg_p.ObjectField(xtype, base_bundle.result_var, cdecl.name, data.name, None)
                elif "final" not in cdecl.attributes and cdecl.occupies_slot(data.name):
                    result_var = cg_p.VirtualFunction(data.name, base_bundle.result_var)
                else:
                    result_var = cg_p.GlobalFunction(data.name, base_bundle.result_var, c_symbol=_foreign_symbol(data), impure=_is_impure(data), sync=_is_sync(data))

                return base_bundle + g.OperationBundle(stack_vars=(), operations=(), result_var=result_var)

            case t.EnumSpec() as es:
                # The union's repr owns the field read (complex enum -> heap
                # object field; flat enum -> slot reconstruction from the tagged
                # struct).
                result_var = union_repr.classify(es, resolver).read_field(
                    base_bundle.result_var, self.name, resolver)
                return base_bundle + g.OperationBundle((), (), result_var)

        raise ValueError("Could not generate dot expression")



def _distinct_resolutions(datas: list) -> list:
    """Collapse duplicate resolutions of the SAME statement reached by
    different resolver routes (root scope vs import scope, stacked imports):
    one statement is one candidate, whatever paths found it. Ambiguity
    judgements must run on distinct statements only — the duplicate-route
    case used to report "ambiguous" with a single candidate listed."""
    seen: set[int] = set()
    out = []
    for d in datas:
        key = id(d.statement)
        if key not in seen:
            seen.add(key)
            out.append(d)
    return out


def _scope_filtered(datas, resolved_trait_scope: t.ClassSpec | None, resolver: g.Resolver):
    """Disambiguate multi-candidate trait members against the scope compile
    committed. Exact match first (where-clause / concrete-instance
    candidates); a generic ambient instance's candidate carries the PATTERN
    scope, so it matches when the pattern unifies with the committed
    (solved) scope through the instance's own placeholders."""
    if len(datas) <= 1 or resolved_trait_scope is None:
        return datas
    filtered = [d for d in datas if d.trait_scope == resolved_trait_scope]
    if len(filtered) != 1:
        # Every instance placeholder must bind: one left open says the scope
        # never named this instance.
        def scope_binds(d) -> bool:
            if not d.instance_params or d.trait_scope is None:
                return False
            binding = t.pattern_binding(d.trait_scope, resolved_trait_scope,
                                        d.instance_params, resolver)
            return binding is not None and set(binding) == set(d.instance_params)
        filtered = [d for d in datas if scope_binds(d)]
    return filtered if len(filtered) == 1 else datas


def _solve_instance_scope(resolver: g.Resolver, data,
                          expected_type: t.TypeSpec | None) -> t.ClassSpec | None:
    """Bind a generic ambient instance's own placeholders from the use site —
    the latch a generic FUNCTION candidate gets, applied to the instance.
    Returns the solved interface scope (Sized<List<T>> ⇒ Sized<List<Int>>),
    or None while the use site can't bind every placeholder yet."""
    if expected_type is None or data.owner_class is None or data.trait_scope is None:
        return None
    effective = data.statement.get_type()
    if effective is None:
        return None
    mapping = {p.name: c for p, c in zip(data.owner_class.type_params,
                                         data.trait_scope.type_params)}
    effective = t.substitute_placeholders(effective, mapping, resolver)
    # The use site's expected type RECEIVES the instance's member: a merge,
    # the instance's params its named holes, all of which must bind — and to
    # concrete types: ambience never serves a caller's own placeholder
    # (USER RULING; generic code states its own `where`).
    _m, learned, errors = t.merge(expected_type, effective,
                                  {n: None for n in data.instance_params}, resolver,
                                  callee_left=False)
    binding = {n: spec for n, spec in learned.items() if spec is not None}
    if (errors or set(binding) != set(data.instance_params)
            or any(t.placeholder_names_in(spec) for spec in binding.values())):
        return None
    solved = t.substitute_placeholders(data.trait_scope, binding, resolver)
    return solved if isinstance(solved, t.ClassSpec) else None


@dataclass
class NamedExpression(Expression):
    name: str
    type_params: tuple[t.TypeSpec, ...] = ()
    # Disambiguation cache re-derived from `name` by compile each pass — not
    # part of program identity, so its settling never keeps the loop spinning.
    resolved_trait_scope: t.ClassSpec | None = field(default=None, compare=False)
    # The name as the author wrote it, once compile has chosen an overload and
    # `name` holds the choice; None until then, and for names no author wrote.
    # It is what the choice is made again from when later evidence rejects it.
    # Not identity: it never changes once set.
    written: str | None = field(default=None, compare=False)


    def get_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        # If the name resolves to just one statement we have a known type
        # The name might actually resolve to just one, or we might have gone
        # through a compile step and found the unique name of a type match.
        # Both outcomes are fine.
        datas = resolver.find_data(self.name)
        # An incomplete search can't give a trustworthy type yet — defer.
        if not datas.complete:
            return None
        # compile() already disambiguated via resolved_trait_scope; filter to that scope
        datas = _scope_filtered(datas, self.resolved_trait_scope, resolver)
        if len(datas) != 1:
            return None
        resolved = datas[0]
        statement = resolved.statement
        raw_type = _stored_or_read(resolver, statement, resolved.scope == g.ResolvedScope.GLOBAL)
        if raw_type is None:
            return None

        mapping: dict[str, t.TypeSpec] = {}

        # Case 1: explicit type params on the call site (e.g., doNothing<Int>)
        if self.type_params and hasattr(statement, 'type_params') and statement.type_params:
            for placeholder, concrete in zip(statement.type_params, self.type_params):
                mapping[placeholder.name] = concrete

        # Case 2: resolved via a 'where' clause trait — map the interface's type params
        # to the concrete types recorded in the trait_scope on this Resolved instance.
        if (resolved.scope == g.ResolvedScope.TRAIT
                and resolved.trait_scope is not None
                and resolved.owner_class is not None):
            # A generic ambient instance's candidate carries the pattern
            # scope; the SOLVED scope compile committed (instance
            # placeholders bound from the use site) takes precedence.
            scope = (self.resolved_trait_scope
                     if resolved.instance_params and self.resolved_trait_scope is not None
                     else resolved.trait_scope)
            for placeholder, concrete in zip(resolved.owner_class.type_params,
                                             scope.type_params):
                mapping[placeholder.name] = concrete

        return t.substitute_placeholders(raw_type, mapping, resolver)

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Expression:
        rts = rw.opt(self.resolved_trait_scope, resolver, replace)
        return rw.rewrite(self, replace, resolver,
            type_params=rw.seq(self.type_params, resolver, replace),
            resolved_trait_scope=(rts if rts is rw.UNCHANGED or isinstance(rts, t.ClassSpec) else None))

    def compile(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> tuple[Expression, list[s.Statement], h.Hints]:
        # Resolve the statement this name refers to. Once the name is fully
        # qualified (@-hash) we skip the ambiguity check but still run the
        # generic-inference step below, because the argument types feeding
        # inference may only become known on a later iteration of the
        # compile loop.
        #
        # Nothing is DECIDED from an expected type that still holds an
        # unresolved name (a signature not compiled yet), any more than from
        # an incomplete candidate set: overload selection would read the name
        # as "undecided" and could commit to a candidate the resolved type
        # then rejects, and inference could bind type arguments the resolved
        # type would not (#136: a program converged above a settled stdlib met
        # typed candidates while its own argument types were still names).
        # Only the decisions wait: a sole candidate commits, and the use's own
        # spelled type arguments compile — they are what resolves the names
        # its neighbours' expected types are waiting on.
        uncertain = expected_type is not None and t.contains_named_spec(expected_type)
        datas = resolver.find_data(self.name)
        if '@' not in self.name:
            # Never commit a name against an INCOMPLETE candidate set: the search
            # was blocked (an unresolved `[where]` alias / NamedSpec), so the
            # candidate that should win may not be visible yet. Leave the use
            # unresolved and retry once the blocker clears on a later pass.
            if not datas.complete or (uncertain and len(datas) > 1):
                return self, [], h.unsettled()
            datas = _resolve_overloads(resolver, expected_type, datas)
            if len(datas) != 1:
                return self, [], {} # didn't find a unique candidate
            data = datas[0]
            if data.scope == g.ResolvedScope.MEMBER:
                this = NamedExpression(self.line_ref, "this")
                dot = DotExpression(self.line_ref, this, data.unique_name)
                return dot, [], {}
            new_name, written = data.unique_name, self.name
            trait_scope = (data.trait_scope
                           if data.scope == g.ResolvedScope.TRAIT
                           and isinstance(data.trait_scope, t.ClassSpec)
                           else None)
            # A generic ambient instance's member commits only once the use
            # site binds every instance placeholder; until then leave the
            # use unresolved and let a later pass retry (fixpoint style).
            if data.instance_params:
                if uncertain:
                    return self, [], h.unsettled()
                trait_scope = _solve_instance_scope(resolver, data, expected_type)
                if trait_scope is None:
                    return self, [], {}
        else:
            # Committed already — but the search can still be blocked for a
            # pass (statements arriving mid-fixpoint), and a use that says
            # nothing YET must say so, exactly as an uncommitted one does:
            # otherwise its owner's parameter inference reads the silence
            # as complete evidence.
            if not datas.complete:
                return self, [], h.unsettled()
            # A choice the use's evidence now rejects is made again. The choice
            # is the unique name and, for a trait member, the scope.
            chosen = _scope_filtered(datas, self.resolved_trait_scope, resolver)
            if (self.written is not None and len(chosen) == 1
                    and _rejected_choice(resolver, expected_type, self.written, chosen[0])):
                again = dataclasses.replace(self, name=self.written, written=None, resolved_trait_scope=None)
                return again.compile(resolver, expected_type)
            if len(datas) != 1:
                return self, [], {}
            data = datas[0]
            new_name, written = self.name, self.written
            trait_scope = self.resolved_trait_scope

        # Fill or refresh this use's type arguments from the enclosing
        # CallExpression's expected type; runs while any supplied argument
        # still carries a hole, keeping a partial result's placeholders for a
        # later pass (see _infer_use_site_type_params for the rules).
        type_params_to_compile = self.type_params if uncertain else inference.use_site_type_params(
            data.statement, self.type_params, expected_type, resolver)

        type_params, new_statements = u.flatten_lists(x.compile(resolver) for x in type_params_to_compile)
        expression = dataclasses.replace(self, name=new_name, type_params=tuple(type_params), resolved_trait_scope=trait_scope,
                                   written=written)
        # A committed load owns its conversion to the receiver (an `A`-typed
        # binding into an `A|None` slot). Ground types only, so the expected-
        # SHAPE overload selection above is undisturbed, and a CallableSpec
        # expected (this load is being called) never converts.
        hints = h.of(new_name, expected_type) if h.registers(data, expected_type) else {}
        if uncertain:
            hints = h.merge(hints, h.unsettled())
        from pyast.expression.conversion import converted
        return converted(expression, expected_type, resolver), new_statements, hints

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list[Error]:
        tp_errors = [te for tp in self.type_params for te in tp.check(resolver)]
        # Duplicate-route resolutions of one statement are one candidate for
        # ambiguity purposes ONLY here in check: get_type/compile treat the
        # raw multiplicity as an unresolved signal that overload inference
        # depends on, so they must keep seeing it.
        datas = _distinct_resolutions(resolver.find_data(self.name))
        # compile() already disambiguated via resolved_trait_scope; filter to that scope
        datas = _scope_filtered(datas, self.resolved_trait_scope, resolver)
        if not datas:
            hidden = resolver.find_hidden_data(self.name)
            if hidden:
                return [_private_error(self.line_ref, self.name, hidden)] + tp_errors
            return [Error(self.line_ref, f"Failed to resolve {self.name}")] + tp_errors
        match _narrowed_by_call(resolver, expected_type, datas):
            case []:
                return [_no_overload_error(resolver, self.line_ref, self.name, expected_type, datas)] + tp_errors
            case [resolved]:
                # A generic AMBIENT instance member that never committed a
                # solved scope: the use site could not bind the instance's
                # placeholders — ambience applies to concrete types only, so
                # a name-match alone is NOT a resolution (without this the
                # template dies later, deep in codegen).
                if resolved.instance_params and self.resolved_trait_scope is None:
                    return [Error(self.line_ref,
                        f"Failed to resolve {g.bare_name(self.name)}: the ambient instance "
                        f"applies to concrete types only — generic code needs its own "
                        f"`where` clause")] + tp_errors
                return resolved.statement.check_caller_type_params(resolver, self.type_params, self.line_ref) + tp_errors
            case _ if not _shape_known(expected_type):
                return tp_errors
            case narrowed:
                # `name` resolves more than one way — commonly a top-level
                # namespace versus an import-relative one (loading a library can
                # introduce such a clash). There is no precedence rule: the user
                # must qualify. List every candidate's fully-qualified spelling so
                # they know which reading each one selects.
                candidates = ", ".join(sorted({d.unique_name for d in narrowed}))
                return [Error(self.line_ref,
                    f"Ambiguous reference '{self.name}' — qualify it. Candidates: {candidates}")] + tp_errors

    def generate(self, resolver: g.Resolver) -> g.OperationBundle:
        x = resolver.find_data(self.name)
        if not x:
            raise ValueError(f"Could not find {self.name}")
        x = x[0]
        match (x.scope, x.statement):
            case (g.ResolvedScope.GLOBAL, stmt) if isinstance(stmt, s.FunctionStatement):
                return g.OperationBundle((), (), cg_p.GlobalFunction(self.name, c_symbol=_foreign_symbol(stmt), impure=_is_impure(stmt), sync=_is_sync(stmt)))
            case (g.ResolvedScope.GLOBAL, stmt) if isinstance(stmt, s.LetStatement):
                xtype = stmt.declared_type
                if not xtype: raise ValueError(f"Failed to resolve {self.name} due to missing type")
                # Deferred-init lets are stored as a DataPointer to their
                # Lazy$<T> stub — not as the user-visible value type.
                # Any NamedExpression that survives lower_lazy_lets
                # (lambdas-pass capture sites, class-field initialisers)
                # needs the stub pointer, not the value.
                storage = cg_t.DataPointer() if stmt.is_deferred_init() else xtype.generate(resolver)
                return g.OperationBundle((), (), cg_p.GlobalVariable(storage, self.name))
            case (g.ResolvedScope.LOCAL, stmt) if isinstance(stmt, s.LetStatement):
                xtype = stmt.declared_type
                if not xtype: raise ValueError(f"Failed to resolve {self.name} due to missing type")
                storage = cg_t.DataPointer() if stmt.is_deferred_init() else xtype.generate(resolver)
                return g.OperationBundle((), (), cg_p.StackVariable(storage, self.name))
            case (scope, stmt):
                raise ValueError(f"Reference to {scope} / {type(stmt)} for named reference {self.name} not implemented yet")



@dataclass
class ArrayReadExpression(Expression):
    """Read element `index` of an array class's trailing storage, aborting if the
    index is out of range. This is the "function out" half of an array: the
    generated accessor method `(Int32): Elem` (created alongside the constructor)
    has this as its body. `object` is the array instance; `index` is the Int32
    offset. Lowers to a single `cg_p.ArrayElement` — the bounds check lives in
    the `array_bounds_check` runtime helper."""
    object: Expression
    index: Expression

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver, Any], Any]) -> Expression:
        return rw.rewrite(self, replace, resolver,
            object=self.object.search_and_replace(resolver, replace),
            index=self.index.search_and_replace(resolver, replace))

    def __array_field(self, resolver: g.Resolver):
        """(object's type, array field spec, class statement) for `object`'s array
        class, or None if its type isn't resolved/an array class yet."""
        otype = self.object.get_type(resolver)
        if not isinstance(otype, t.ClassSpec):
            return None
        found = resolver.find_type(otype.name)
        if len(found) != 1 or not isinstance(found[0].statement, s.ClassStatement):
            return None
        classstmt = checked_cast(s.ClassStatement, found[0].statement)
        af = classstmt.array_field(resolver)
        if af is None:
            return None
        return otype, checked_cast(t.ArrayFieldSpec, af.declared_type), classstmt

    def __array_info(self, resolver: g.Resolver):
        """(class_name, element_spec, length_field_name) for codegen, which runs
        only once check() has proved the length field exists."""
        found = self.__array_field(resolver)
        if found is None:
            return None
        otype, af_spec, classstmt = found
        len_name = next((f.name for f in classstmt.get_fields(resolver)
                         if g.name_matches(f.name, af_spec.length_field)), None)
        if len_name is None:
            return None
        return otype.name, af_spec.element, len_name

    def get_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        # The element type, whether or not the length field exists: that is
        # the class's own error, not every read's.
        found = self.__array_field(resolver)
        if found is None:
            return None
        otype, af_spec, classstmt = found
        return _substitute_class_type_params(resolver, otype, classstmt, af_spec.element)

    def compile(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> tuple[Expression, list[s.Statement], h.Hints]:
        obj, oglb, oh = self.object.compile(resolver, None)
        idx, iglb, ih = self.index.compile(resolver, t.BuiltinSpec(self.line_ref, "int32"))
        return dataclasses.replace(self, object=obj, index=idx), oglb + iglb, h.merge(oh, ih)

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list[Error]:
        return self.object.check(resolver, None) + self.index.check(resolver, None)

    def generate(self, resolver: g.Resolver) -> g.OperationBundle:
        info = self.__array_info(resolver)
        assert info is not None, "ArrayReadExpression on a non-array-class object"
        cname, elem_spec, len_name = info

        obj_b = self.object.generate(resolver).with_prefix("arr")
        idx_b = self.index.generate(resolver).with_prefix("idx")

        # Materialise object and index into single-assignment vars so the
        # ArrayElement param can name each once (it reads the base, the length,
        # and the index from them).
        obj_var = cg_p.StackVariable(cg_t.DataPointer(), "aobj")
        idx_var = cg_p.StackVariable(cg_t.Int(32), "aidx")
        elem = cg_p.ArrayElement(elem_spec.generate(resolver), obj_var, cname, "array", len_name, idx_var)

        return obj_b + idx_b + g.OperationBundle(
            stack_vars=(obj_var, idx_var),
            operations=(cg_o.Move(obj_var, obj_b.result_var), cg_o.Move(idx_var, idx_b.result_var)),
            result_var=elem)


@dataclass
class LazyExpression(Expression):
    """Auto-forced reference to a `[lazy]` let.

    Three modes, selected by where the reference textually appears:

    * **Local-scope** (default): the stub lives in a `StackVariable` named
      `stub_name` in the enclosing function.  Emitted by
      `lower_lazy_lets` for every reference to a `[lazy]` local.
    * **Global-scope**: the stub is a static `Lazy$<T>` instance
      accessed as a `GlobalVariable`.  Selected at `generate` time when
      `resolver.find_data` reports `ResolvedScope.GLOBAL`.
    * **Captured** (`captured_class` set): the reference is inside a
      lifted lambda body and the stub is held in `this.<stub_name>`
      on the closure class.  Set by `lambdas.__redirect_references_to_class`
      after the lambdas pass discovers the lazy reference as a free
      variable inside the body.

    Orthogonally, `stub_only` selects the *raw stub pointer* instead of
    the forced value: `generate` hands back the stub slot without the
    `lazy_fetch` call.  Used at a closure's capture site so a lambda can
    capture an as-yet-unforced `[lazy]` value of *any* shape — the stub
    is always a DataPointer, whereas reading the value would (for a
    struct-shaped let) read the slot as the wrong, value-shaped type.
    """
    stub_name: str
    target_type: t.TypeSpec
    captured_class: str | None = None
    stub_only: bool = False

    def get_type(self, resolver: g.Resolver) -> t.TypeSpec | None:
        if self.stub_only:
            return t.LazyStubSpec(self.line_ref, self.target_type)
        return self.target_type

    def compile(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> tuple[Expression, list[s.Statement], h.Hints]:
        # lower_lazy_lets runs after the compile loop has converged, so
        # there's nothing left for LazyExpression to compile.
        return self, [], {}

    def check(self, resolver: g.Resolver, expected_type: t.TypeSpec | None) -> list[Error]:
        return []

    def search_and_replace(self, resolver: g.Resolver, replace: Callable[[g.Resolver,Any],Any]) -> Expression:
        return rw.rewrite(self, replace, resolver,
            target_type=self.target_type.search_and_replace(resolver, replace))

    def generate(self, resolver: g.Resolver) -> g.OperationBundle:
        import lowering.lazy_thunks as lt
        ir_t = self.target_type.generate(resolver)
        # `_ir_mangle` raises NotImplementedError for unsupported IR types.
        lt._ir_mangle(ir_t)

        stub_ref: cg_p.RValue
        if self.captured_class is not None:
            # Inside a lifted lambda — the stub was captured as a field
            # on the closure class.  `this` is the closure instance.
            this_var = cg_p.StackVariable(cg_t.DataPointer(), "this")
            stub_ref = cg_p.ObjectField(cg_t.DataPointer(), this_var,
                                        self.captured_class, self.stub_name, None)
        else:
            # Pick GlobalVariable vs StackVariable based on the resolved scope so
            # the same LazyExpression node works for both `[lazy]` locals
            # and `[lazy]` globals.
            found = resolver.find_data(self.stub_name)
            if found and len(found) == 1 and found[0].scope == g.ResolvedScope.GLOBAL:
                stub_ref = cg_p.GlobalVariable(cg_t.DataPointer(), self.stub_name)
            else:
                stub_ref = cg_p.StackVariable(cg_t.DataPointer(), self.stub_name)

        # Capture-site read: hand back the raw stub pointer without forcing
        # it, so a closure can capture an unforced `[lazy]` value of any
        # shape (the stub is always a DataPointer).
        if self.stub_only:
            return g.OperationBundle(
                stack_vars=(),
                operations=(),
                result_var=stub_ref,
            )

        sv_result = cg_p.StackVariable(ir_t, "$force_result")
        # The fetch function takes `this` as its single parameter, which —
        # under the YAFL ABI — comes from the GlobalFunction's `.object`
        # field (the implicit self).  No additional struct args.
        # async_lower wraps the register to wrap_return_type(ir_t) and
        # inserts the IS_TASK + unwrap dance automatically.
        call = cg_o.Call(
            function=cg_p.GlobalFunction(lt.fetch_function_name(ir_t), stub_ref),
            parameters=cg_p.NewStruct(()),
            register=sv_result,
        )
        return g.OperationBundle(
            stack_vars=(sv_result,),
            operations=(call,),
            result_var=sv_result,
        )



