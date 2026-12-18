"""Hoist nested FunctionStatements out of function bodies — its own pipeline
stage, run BEFORE tail_loop.

Nested function declarations live in the scopes of their host's body: the
body block and the branches of its `if`s. The tail-to-loop rewrite wraps the
whole body (declarations included) inside a LoopExpression, after which nothing
scanning body statements can see them — running the hoist first means a [tail]
host's helpers are already gone: a non-capturing helper is a global by then,
and a capturing one is a LetStatement(lambda) that rides into the loop body and
is constructed per iteration, so it captures the CURRENT loop-carried parameter
values (exactly the semantics the recursive original had).

Each nested function goes to one of three places by what it reaches, decided
per strongly connected group of the siblings declared in one scope:

- nothing outside itself → global scope (no closure; mutual references
  resolve as globals);
- the enclosing `this` but no other variable (so, inside a class member) →
  a sibling MEMBER of the class, which keeps the receiver in scope for it;
  calls to it route through `this`;
- a variable in scope → a closure: a lone function becomes a let-bound lambda
  in its own scope, for lambdas.py to lift with closure capture, and a group of
  several is coalesced into one class with a method each, which avoids the
  forward reference mutually recursive closures would hit at construction.

`lambda_lift` (the stage before) shares `free_references` and
`class_declares_nested_functions`.
"""
from __future__ import annotations

import dataclasses
from typing import Any, cast

import pyast.expression as e
import pyast.resolver as g
import pyast.statement as s
import pyast.typespec as t
import pyast.utils as u
from langtools import strongly_connected_components


_EMPTY_IMPORTS = s.ImportGroup(tuple())


def hoist_nested_functions(statements: list[s.Statement]) -> list[s.Statement]:
    """Every function still nested in a function body hoisted — a free
    function's or a class member's alike — and then the functions hoisted out
    of those in turn, so a function nested inside a nested one is hoisted too."""
    def hoisted(statement: s.Statement) -> tuple[s.Statement, list[s.Statement]]:
        if isinstance(statement, s.FunctionStatement) and isinstance(statement.body, e.BlockExpression):
            # A free function has no receiver, so nothing can be class-hoisted
            # out of it and the third part comes back empty.
            function, hoisted_functions, _ = _hoist_function(statement, None)
            return function, hoisted_functions
        if isinstance(statement, s.ClassStatement):
            return _hoist_in_class(statement)
        return statement, []

    # Each statement on its own, the parts joined in statement order, as the
    # port runs them on tasks of their own (bootstrap/lower/ast/hoist_nested.yafl).
    parts = [hoisted(statement) for statement in statements]
    result = [statement for statement, _ in parts]
    extra = [function for _, functions in parts for function in functions]
    return result + hoist_nested_functions(extra) if extra else result


# ─────────────────────────────────────────────────────────────────────────────
# Shared with lambda_lift
# ─────────────────────────────────────────────────────────────────────────────

def free_references(function: s.FunctionStatement, also_exclude: set[str]) -> set[str]:
    """The names function's body refers to that are not its own parameters,
    lets or nested functions, nor in also_exclude."""
    own: set[str] = {parameter.name for parameter in function.parameters.flatten()}
    if isinstance(function.body, e.BlockExpression):
        for statement in function.body.statements:
            if isinstance(statement, (s.LetStatement, s.FunctionStatement)):
                own.add(statement.name)
    exclude = own | also_exclude
    references: set[str] = set()

    def visit(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name not in exclude:
            references.add(thing.name)
        return thing

    if isinstance(function.body, e.BlockExpression):
        function.body.search_and_replace(g.ResolverRoot([]), visit)
    return references


def class_declares_nested_functions(declaration: s.ClassStatement) -> bool:
    """Does any member of this class hold a nested function declaration?

    A class with none is passed through untouched, rather than rebuilt to no
    effect. Only the scopes of a member's body need looking at — the body
    block and the branches of its `if`s: a function nested deeper can only
    live inside one declared there."""
    def declares(statements: list[s.Statement]) -> bool:
        return any(isinstance(statement, s.FunctionStatement)
                   or isinstance(statement, s.IfStatement)
                   and (declares(statement.true_block) or declares(statement.false_block))
                   for statement in statements)
    return any(isinstance(member, s.FunctionStatement)
               and isinstance(member.body, e.BlockExpression)
               and declares(member.body.statements)
               for member in declaration.statements)


# ─────────────────────────────────────────────────────────────────────────────
# One host: a function, or each member of a class
# ─────────────────────────────────────────────────────────────────────────────

def _hoist_in_class(declaration: s.ClassStatement) -> tuple[s.ClassStatement, list[s.Statement]]:
    """Hoist out of every member body of one class.

    A member reaching `this` lands back here as a new sibling, and that sibling
    may itself nest, so the walk repeats until a round adds none. It terminates
    because each round consumes the declarations it walks over: what it adds is
    one nesting level shallower than the body it came out of."""
    if not class_declares_nested_functions(declaration):
        return declaration, []
    this_type = t.ClassSpec(declaration.line_ref, declaration.name,
                            type_params=tuple(parameter.type for parameter in declaration.type_params))
    members: list[s.DataStatement] = []
    to_global: list[s.Statement] = []
    pending: list[s.DataStatement] = list(declaration.statements)
    while pending:
        added: list[s.DataStatement] = []
        for member in pending:
            if isinstance(member, s.FunctionStatement) and isinstance(member.body, e.BlockExpression):
                member, hoisted, siblings = _hoist_function(member, this_type)
                to_global.extend(hoisted)
                added.extend(siblings)
            members.append(member)
        pending = added
    return dataclasses.replace(declaration, statements=members), to_global


def _hoist_function(host: s.FunctionStatement,
                    this_type: t.ClassSpec | None) -> tuple[s.FunctionStatement, list[s.Statement],
                                                             list[s.FunctionStatement]]:
    """Hoist out of one function's body: the rewritten function, what it sent
    to global scope, and what it sent to its owning class.

    The walk visits every scope of the body (#213) — the body block, each
    branch of an `if` however deep, and the body of each helper that becomes a
    closure, since nothing visits a lambda body for declarations afterwards.
    The functions of one scope are siblings, and what one of them may capture
    is everything in scope where it is declared: the parameters and lets of
    its own scope and of every scope around it. A scope's own functions are
    settled before the scopes inside it, so a function nested deeper sees a
    closure-bound helper from further out as the let it has become.

    A function hoisted out of a specialisation (its name contains
    '$generic$', or it is a member of a generic class's specialisation) takes
    the specialisation's suffix, so the instantiations do not collide;
    `renames` maps the old names to the new, applied to everything at the end.
    """
    # A helper hoisted to CLASS scope becomes a new own method, so it takes
    # the suffix the class's own methods carry: without it every
    # instantiation's helper has the same name, and where the class's fields
    # do not mention T (one value struct for every instantiation) one
    # instantiation's helper answered for all of them.
    specialisation_suffix = (_member_specialisation_suffix(host.name) if this_type is not None
                             else _specialisation_suffix(host.name))

    def specialised(name: str) -> str:
        # A hoisted function's name, with the specialisation's suffix once.
        return (name + specialisation_suffix if specialisation_suffix and not name.endswith(specialisation_suffix)
                else name)
    hoisted: list[s.Statement] = []
    class_hoisted: list[s.FunctionStatement] = []
    renames: dict[str, str] = {}

    def bound(visible: dict[str, t.TypeSpec | None],
              statements: list[s.Statement]) -> dict[str, t.TypeSpec | None]:
        # The variables a scope binds, each with its type where it has one,
        # added to those in scope around it.
        return visible | {let.name: let.declared_type for let in u.binding_lets(statements)}

    def hoist_body(function: s.FunctionStatement, visible: dict[str, t.TypeSpec | None]) -> s.FunctionStatement:
        # A function's body: a scope with the parameters in it. The block's
        # value sits behind the statements, so it takes the redirect to class
        # members they took.
        if not isinstance(function.body, e.BlockExpression):
            return function
        statements, to_member = hoist_scope(function.body.statements, bound(visible, function.parameters.flatten()))
        value = _rewrite_for_class_method(function.body.value, to_member) if to_member else function.body.value
        return dataclasses.replace(function, body=dataclasses.replace(function.body, statements=statements,
                                                                      value=value))

    def hoist_scope(statements: list[s.Statement],
                    visible: dict[str, t.TypeSpec | None]) -> tuple[list[s.Statement], dict[str, str]]:
        # One scope: its own functions settled, then the scopes inside it. With
        # the statements, the functions it sent to the class, by their names.
        in_scope = bound(visible, statements)
        settled, to_member = settle_functions(statements, in_scope)
        around = bound(in_scope, settled)   # closure-bound helpers are lets now
        return [hoist_branches(statement, around) for statement in settled], to_member

    def hoist_branches(statement: s.Statement, visible: dict[str, t.TypeSpec | None]) -> s.Statement:
        # A statement of a scope whose functions are settled, with the scopes
        # inside it hoisted in turn.
        return hoist_if(statement, visible) if isinstance(statement, s.IfStatement) else statement

    def hoist_if(conditional: s.IfStatement, visible: dict[str, t.TypeSpec | None]) -> s.Statement:
        # An `if`'s branches are scopes of their own, inside its leading lets.
        # A branch's redirect to class members is dropped: nothing outside the
        # branch can name its functions, and inside it the redirect is done.
        inside = bound(visible, conditional.lets)
        true_block, _ = hoist_scope(conditional.true_block, inside)
        false_block, _ = hoist_scope(conditional.false_block, inside)
        return dataclasses.replace(conditional, true_block=true_block, false_block=false_block)

    def settle_functions(statements: list[s.Statement],
                         visible: dict[str, t.TypeSpec | None]) -> tuple[list[s.Statement], dict[str, str]]:
        # One scope's own functions hoisted or bound as closures, each group of
        # mutually recursive ones together, at its first member's position.
        functions = [statement for statement in statements
                     if isinstance(statement, s.FunctionStatement) and isinstance(statement.body, e.BlockExpression)]
        if not functions:
            return statements, {}
        names = {function.name for function in functions}
        calls = {function.name: free_references(function, set()) & names for function in functions}
        groups = strongly_connected_components([function.name for function in functions], calls)

        def needing(direct: set[str]) -> set[str]:
            # The functions whose group needs something: a member needs it
            # directly, or calls into a group that does. Groups come callees
            # first, so one pass settles every group.
            needy: set[str] = set()
            for group in groups:
                own = set(group)
                if any(name in direct or any(callee not in own and callee in needy for callee in calls[name])
                       for name in group):
                    needy |= own
            return needy

        # A capture is a free reference to a variable in scope; a sibling is
        # never one, being declared beside it.
        needs_closure = needing({function.name for function in functions
                                 if free_references(function, names) & visible.keys()})
        # Inside a class member, a helper that needs no closure goes to CLASS
        # scope — all of them, not just those naming `this`. A member has the
        # class's TYPE PARAMETERS in scope as well as its receiver, and a helper
        # using one would lose it at global scope: `fun outOfRange(): T` inside
        # RRBTree's `at` names no receiver but is not a global function. It
        # does not force a closure: a sibling member is handed the receiver.
        needs_this = names if this_type is not None else set()

        # Settled BEFORE anything is built, because this redirect changes the
        # bodies the other strategies are handed: a closure-bound helper that
        # calls a class-hoisted sibling reaches it through a captured `this`,
        # which exists only if the `this` reference is in its body when its
        # captures are taken.
        to_member = {function.name: specialised(function.name)
                     for function in functions if function.name in needs_this and function.name not in needs_closure}
        if to_member:
            statements = [cast(s.Statement, _rewrite_for_class_method(statement, to_member))
                          for statement in statements]
        by_name = {statement.name: statement for statement in statements
                   if isinstance(statement, s.FunctionStatement) and statement.name in names}

        # What a closure's own scopes see from here: this scope's variables,
        # and the helpers beside it that become closures (let-bound lambdas),
        # which it captures as it does a variable.
        inside = visible | {name: function.get_type() for name, function in by_name.items() if name in needs_closure}

        # The types of a closure class's fields: every typed variable in
        # scope, `this` included inside a class member — implicit rather than
        # declared, so its type comes from the owning class.
        receiver: dict[str, t.TypeSpec] = {"this": this_type} if this_type is not None else {}
        variables = receiver | {name: declared for name, declared in inside.items() if declared is not None}

        def to_class(group: list[str]) -> list[s.Statement]:
            # A member declares no trait scope of its own — it compiles under
            # the owner class's `where`, the very clause the host was resolved
            # against — so unlike the global case there is nothing to make
            # explicit. Nor is the name a `renames` entry: the redirect above
            # already rewrote every reference, suffix and all.
            class_hoisted.extend(dataclasses.replace(by_name[name], name=to_member[name],
                                                     is_nested=False, trait_params=())
                                 for name in group)
            return []

        def to_global(group: list[str]) -> list[s.Statement]:
            # The function loses the host's lexical trait scope, so the host's
            # `where` becomes explicit on it (an inner function has none of its
            # own), and it now establishes its own scope. Only the hoist itself
            # reads it again: hoist_nested_functions hoists out of this function
            # in turn, and its own globals take the same `where`.
            for name in group:
                moved = dataclasses.replace(by_name[name], name=specialised(name), is_nested=False,
                                            trait_params=host.trait_params)
                if moved.name != name:
                    renames[name] = moved.name
                hoisted.append(moved)
            return []

        def to_closure(group: list[str]) -> list[s.Statement]:
            # Each member's own body is hoisted out of first, as a scope inside
            # this one: a reference to a variable from out here is a capture,
            # never a global.
            members = [hoist_body(by_name[name], inside) for name in group]
            if len(members) == 1:
                return [_to_let_lambda(members[0])]
            declaration, lets = _coalesce_mutual_group(members, variables, specialisation_suffix)
            hoisted.append(declaration)
            return lets

        def built(group: list[str]) -> list[s.Statement]:
            # A group shares its needs, so any member answers for all.
            if any(name in needs_closure for name in group):
                return to_closure(group)
            if any(name in needs_this for name in group):
                return to_class(group)
            return to_global(group)

        group_of = {name: group for group in groups for name in group}
        settled: list[s.Statement] = []
        done: set[str] = set()
        for statement in statements:
            if not (isinstance(statement, s.FunctionStatement) and statement.name in names):
                settled.append(statement)
            elif statement.name not in done:
                done |= set(group_of[statement.name])
                settled.extend(built(group_of[statement.name]))
        return settled, to_member

    function = hoist_body(host, {})
    if not renames:
        return function, hoisted, class_hoisted

    def renamed(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name in renames:
            return dataclasses.replace(thing, name=renames[thing.name])
        return thing

    resolver = g.ResolverRoot([])
    return (dataclasses.replace(function, body=function.body.search_and_replace(resolver, renamed)),
            [cast(s.Statement, statement.search_and_replace(resolver, renamed)) for statement in hoisted],
            [cast(s.FunctionStatement, member.search_and_replace(resolver, renamed)) for member in class_hoisted])


# ─────────────────────────────────────────────────────────────────────────────
# Building blocks
# ─────────────────────────────────────────────────────────────────────────────

def _to_let_lambda(function: s.FunctionStatement) -> s.LetStatement:
    """A nested function as a LetStatement(LambdaExpression), for one that
    captures: lambdas.py then lifts it to global scope with closure capture.
    A `[tail]` stays on the let, for tail_loop (the next stage) to lower the
    lambda's body."""
    callable_type = function.get_type()
    closure = e.LambdaExpression(line_ref=function.line_ref, parameters=function.parameters,
                                 expression=function.body, return_type=callable_type)
    return s.LetStatement(line_ref=function.line_ref, name=function.name, imports=function.imports,
                          attributes={key: value for key, value in function.attributes.items() if key == "tail"},
                          type_params=(), default_value=closure, declared_type=callable_type)


def _specialisation_suffix(name: str) -> str:
    """The '$generic$…' tail of a specialisation's name, or ''."""
    at = name.find('$generic$')
    return name[at:] if at >= 0 else ''


def _member_specialisation_suffix(name: str) -> str:
    """The `@type-signature` monomorphisation appends to a generic class's own
    methods (generics.py) — everything after the member's `name@hash` — or ''
    for a member of a class that is not a specialisation. The signature may
    itself contain `@`, so only the first two separate."""
    parts = name.split('@', 2)
    return '@' + parts[2] if len(parts) == 3 else ''


def _rewrite_for_class_method(body: Any, this_target: dict[str, str]) -> Any:
    """Every name in this_target read through the implicit receiver as
    `this.<target>`: how a coalesced method reaches its captures and sibling
    methods, and how a body reaches a helper hoisted to its class (mirroring
    lambdas.py's single-method redirect)."""
    def visit(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name in this_target:
            return e.DotExpression(thing.line_ref, e.NamedExpression(thing.line_ref, "this"),
                                   this_target[thing.name])
        return thing
    return body.search_and_replace(g.ResolverRoot([]), visit)


def _coalesce_mutual_group(members: list[s.FunctionStatement],
                         variables: dict[str, t.TypeSpec],
                         specialisation_suffix: str) -> tuple[s.ClassStatement, list[s.LetStatement]]:
    """Pack a strongly-connected group of mutually-recursive capturing
    nested functions into a single class with one method per function.

    Mutual letrec across separate per-function closure objects can't be
    expressed safely — each closure would capture the other's still-unbound
    let-binding at construction time, yielding null fields and a runtime
    crash. Coalescing makes every cross-call route through `this`, so the
    single shared object owns all the closure fields and no forward reference
    is needed. Returns the class plus the parent-scope let-bindings that expose
    each method as a callable named after the original nested function."""
    member_names = {member.name for member in members}
    line_ref = members[0].line_ref

    # Union captures: every variable in scope that a member reads, a
    # closure-bound helper beside the group included.
    #
    # Ordered by the CAPTURED name, not by encounter — and by the captured name
    # even where the field is renamed below, so that the order is a function of
    # what was captured rather than of how it is stored. This order becomes the
    # field order of the synthesised class and the argument order of its
    # construction, so it has to be deterministic — set iteration order would
    # make it depend on string hashing, which is unportable to the bootstrap.
    # Sorting the union once gives that guarantee directly, and makes the
    # generated class a function of which names are captured rather than of the
    # order the members happened to be visited in. The bootstrap does the same.
    capture_names = {reference
                     for member in members
                     for reference in free_references(member, member_names)
                     if reference in variables}
    # A captured `this` — the group lives inside a class member — becomes an
    # ordinary field, but not one written `this`: that name is taken inside
    # every method body of the class being synthesised here. The field is
    # renamed; the constructor argument still READS the outer `this`, so the
    # two names are carried separately from here on.
    field_names = {name: u.capture_field_name(name, line_ref) for name in capture_names}
    capture_sources = sorted(capture_names)
    union_captures = [(field_names[name], variables[name]) for name in capture_sources]

    # Give each method a class-unique name distinct from the original nested
    # function's name. The let-binding in the parent body keeps the original
    # name (so callers in the host's body still resolve), while the class
    # method's C symbol won't collide with the local variable for that
    # let-binding.
    method_renames = {member.name: f"$mut::{member.name}@{line_ref.hash6()}" + specialisation_suffix
                      for member in members}
    this_target = dict(field_names)
    this_target.update(method_renames)

    # Rewrite each method body so capture references and sibling-method
    # references go through `this`, and rename the method itself.
    methods = [dataclasses.replace(member, name=method_renames[member.name],
                                   body=_rewrite_for_class_method(member.body, this_target))
               for member in members]

    class_name = f"$mutual::class@{line_ref.hash6()}" + specialisation_suffix
    fields = [s.LetStatement(line_ref, name, _EMPTY_IMPORTS, {}, (), None, captured)
              for name, captured in union_captures]
    fields_type = t.TupleSpec(line_ref, [t.TupleEntrySpec(name, captured) for name, captured in union_captures])
    parameter = s.DestructureStatement(line_ref, "_", _EMPTY_IMPORTS, {}, (), None, fields_type, fields)
    attributes = {"final": e.IntegerExpression(line_ref, 1, 32)}
    declaration = s.ClassStatement(line_ref, class_name, _EMPTY_IMPORTS, attributes, (),
                                   parameter, list(methods), [], False, set(), [])

    # One shared instance, then one let-binding per method. Sharing keeps the
    # closure object's identity stable across cross-method calls; cheaper too
    # — a single allocation.
    shared_name = f"$mutual::shared@{line_ref.hash6()}" + specialisation_suffix
    arguments = [e.TupleEntryExpression.invented(field_names[source], e.NamedExpression(line_ref, source))
                 for source in capture_sources]
    class_type = t.ClassSpec(line_ref, class_name)
    shared = s.LetStatement(line_ref, shared_name, _EMPTY_IMPORTS, {}, (),
                            e.NewExpression(line_ref, class_type, e.TupleExpression(line_ref, arguments)),
                            class_type)
    lets: list[s.LetStatement] = [shared]
    for member in members:
        read = e.DotExpression(line_ref, e.NamedExpression(line_ref, shared_name), method_renames[member.name])
        lets.append(s.LetStatement(line_ref, member.name, _EMPTY_IMPORTS, {}, (), read, member.get_type()))
    return declaration, lets
