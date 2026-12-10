from __future__ import annotations

import dataclasses
from typing import Any, Callable, Iterable
from parsing.tokenizer import LineRef
import pyast.expression as e
import pyast.resolver as g
import pyast.rewrite as rw
import pyast.statement as s
import pyast.typespec as t


def __to_entry(let: s.LetStatement) -> e.TupleEntryExpression:
    return e.TupleEntryExpression.invented(let.name, e.NamedExpression(let.line_ref, let.name))


def __constructor_param(let: s.LetStatement) -> s.LetStatement:
    # The array field's *constructor* parameter is the initialiser function
    # `(Int32): Elem` — its results are tabulated into the trailing storage at
    # construction — not the storage type itself. Every other field is passed by
    # value as usual.
    if isinstance(let.declared_type, t.ArrayFieldSpec):
        line_ref = let.line_ref
        init_fn = t.CallableSpec(line_ref,
            t.TupleSpec(line_ref, [t.TupleEntrySpec(None, t.BuiltinSpec(line_ref, "int32"))]),
            let.declared_type.element)
        return dataclasses.replace(let, declared_type=init_fn)
    return let


def create_constructor(cls: s.ClassStatement) -> s.FunctionStatement:
    # Carry the class's generic type params through to the synthesized
    # constructor. Without this, `class Box<T>(value: T)` produces a
    # constructor with zero type params, and `Box<Int>(42)` is rejected
    # as "Excess type parameters" at the call site (and the class itself
    # fails its self-consistency check with "Not enough").
    type_params = tuple(tp.type for tp in cls.type_params)
    class_type = t.ClassSpec(cls.line_ref, cls.name, type_params=type_params)

    ctor_params = dataclasses.replace(cls.parameters,
        targets=[__constructor_param(let) for let in cls.parameters.targets])

    parameters = [__to_entry(let) for let in ctor_params.flatten()]
    expression = e.TupleExpression(cls.line_ref, parameters)

    body = e.BlockExpression(cls.line_ref, [], e.NewExpression(cls.line_ref, class_type, expression))
    # Carry the class's `where` onto its constructor so a construction site can
    # discharge it (a where-only `E` then infers at `Wrap<One>(…)`).
    constructor = s.FunctionStatement(cls.line_ref, cls.name, cls.imports, {}, cls.type_params,
                                      ctor_params, body, class_type, trait_params=cls.trait_params)

    return constructor


def create_array_accessor(cls: s.ClassStatement) -> s.ClassStatement:
    """If `cls` declares a trailing array field, add an accessor *method* named
    after that field: a `(Int32): Elem` member whose body reads the element via
    `ArrayReadExpression(this, index)`. Just as the constructor is an ordinary
    function, so is the field — `obj.field` is a first-class function value that
    can be passed anywhere, and `obj.field(i)` is an ordinary call to it.

    The storage field keeps its own name (used by construction and codegen) but
    is hidden from member resolution by `ClassStatement.find_data`, so the name
    resolves to this accessor. The accessor shares the field's *simple* name yet
    carries a distinct hash, so the two never clash in slot/thunk creation."""
    af = next((f for f in cls.parameters.flatten()
               if isinstance(f.declared_type, t.ArrayFieldSpec)), None)
    if af is None:
        return cls

    line_ref = af.line_ref
    idx_name = f"index@{line_ref.hash6()}"
    idx_let = s.LetStatement(line_ref, idx_name, None, {}, (), None, t.BuiltinSpec(line_ref, "int32"))
    parameters = s.DestructureStatement(line_ref, '_', None, {}, (), None, None, [idx_let])
    body = e.BlockExpression(line_ref, [], e.ArrayReadExpression(
        line_ref, e.NamedExpression(line_ref, "this"), e.NamedExpression(line_ref, idx_name)))
    accessor = s.FunctionStatement(
        line_ref, f"{g.simple_name(af.name)}@{line_ref.hash6()}r", None, {}, (),
        parameters, body, af.declared_type.element)
    return dataclasses.replace(cls, statements=list(cls.statements) + [accessor])


def flatten_lists[_X,_Y](lists: Iterable[tuple[_X, list[_Y]]]) -> tuple[list[_X], list[_Y]]:
    xs: list[_X] = []
    ys: list[_Y] = []

    for x, ylist in lists:
        xs.append(x)
        ys.extend(ylist)

    return xs, ys



def capture_field_name(name: str, line_ref: "LineRef") -> str:
    """The field a synthesised closure class stores a capture of `name` under:
    itself, unless it answers to `this`.

    A field spelled `this` would collide with the receiver ClassStatement puts
    in scope for every method body (`__find_locals`), leaving the reference with
    two candidates. The `$` is what avoids that and a hash alone would not:
    lookup matches by PREFIX (`g.name_matches`), so `this@<hash>` still answers
    to `this`. That is also the spelling of a captured LOCAL named `this` —
    uniquified to `this@<hash>` — so it takes the `$` too; its own hash already
    makes it unique. The receiver has none, and `line_ref` makes its field unique
    within the class that holds it."""
    if name == "this":
        return f"$this@{line_ref.hash6()}"
    return f"${name}" if name.startswith("this@") else name


def referenced_names(node: "e.Expression | s.Statement") -> set[str]:
    """Every name referenced by a NamedExpression anywhere inside `node`.
    A pure structural scan (search_and_replace with an identity visitor), used
    by the vanished-value warnings to ask "is this binding ever read?"."""
    names: set[str] = set()
    def visit(_, thing):
        if isinstance(thing, e.NamedExpression):
            names.add(thing.name)
        return thing
    node.search_and_replace(None, visit)
    return names


def name_references(node: "e.Expression | s.Statement", names: set[str]) -> "list[e.NamedExpression]":
    """Every reference inside `node` to one of `names`, in visit order: the
    places a diagnostic about those names is reported at."""
    found: list[e.NamedExpression] = []
    def visit(_, thing):
        if isinstance(thing, e.NamedExpression) and thing.name in names:
            found.append(thing)
        return thing
    node.search_and_replace(None, visit)
    return found


def names_read_now(node: "e.Expression | s.Statement") -> set[str]:
    """The names `node` reads when it is evaluated, rather than later: every
    reference except those inside a lambda or a nested function, whose body
    runs only when it is called. A reference there needs the name's slot at
    the closure's construction (a capture), not its value."""
    return referenced_names(_without_parts(node, conditional=False))


def names_always_read(node: "e.Expression | s.Statement") -> set[str]:
    """The names `node` reads on EVERY evaluation: `names_read_now` without the
    references in a part that runs only on some paths — a ternary's branches,
    a `??` fallback, a match's arms, an `if`'s branches. What evaluating `node`
    is certain to need, so a cycle of these can never produce a value."""
    return referenced_names(_without_parts(node, conditional=True))


def _without_parts(node: "e.Expression | s.Statement", conditional: bool) -> "e.Expression | s.Statement":
    """`node` with every lambda and nested function body emptied, and with
    `conditional` every part that runs only on some paths: the deferred parts
    of `names_read_now` and `names_always_read`. Every other node is kept, so
    its references count."""
    from pyast.match import MatchExpression

    def cut(_, thing):
        if isinstance(thing, e.LambdaExpression):
            return e.NothingExpression(thing.line_ref)
        if isinstance(thing, s.FunctionStatement):
            return dataclasses.replace(thing, body=e.NothingExpression(thing.line_ref))
        if not conditional:
            return thing
        if isinstance(thing, e.TernaryExpression):
            return dataclasses.replace(thing, trueResult=e.NothingExpression(thing.line_ref),
                                       falseResult=e.NothingExpression(thing.line_ref))
        if isinstance(thing, e.CoalesceExpression):
            return dataclasses.replace(thing, fallback=e.NothingExpression(thing.line_ref))
        if isinstance(thing, MatchExpression):
            return dataclasses.replace(thing, arms=[])
        if isinstance(thing, s.IfStatement):
            return dataclasses.replace(thing, true_block=[], false_block=[])
        return thing
    return node.search_and_replace(None, cut)


def rewrite_statement_scopes(thing: Any, rewrite: "Callable[[list[s.Statement]], list[s.Statement] | None]") -> Any:
    """`thing` with `rewrite` applied to each statement sequence it holds that
    is a scope of its own: a block's statements, an `if`'s leading lets and
    each of its branches, an unfolded `else if`'s leading lets and body and an
    `else`'s body, a match arm's leading lets. `rewrite` answers None
    for a sequence it leaves alone, and this answers `rw.UNCHANGED` when every
    one is: a `search_and_replace` visitor for a pass over every scope."""
    from pyast.match import MatchExpression

    def rewritten(statements: "list[s.Statement]") -> "list[s.Statement]":
        new = rewrite(statements)
        return statements if new is None else new

    if isinstance(thing, e.BlockExpression):
        statements = rewritten(thing.statements)
        return rw.UNCHANGED if statements is thing.statements else dataclasses.replace(thing, statements=statements)
    if isinstance(thing, s.IfStatement):
        lets, true_block, false_block = (rewritten(thing.lets), rewritten(thing.true_block),
                                         rewritten(thing.false_block))
        if lets is thing.lets and true_block is thing.true_block and false_block is thing.false_block:
            return rw.UNCHANGED
        return dataclasses.replace(thing, lets=lets, true_block=true_block, false_block=false_block)
    if isinstance(thing, s.ElseIfStatement):
        lets, body = rewritten(thing.lets), rewritten(thing.body)
        if lets is thing.lets and body is thing.body:
            return rw.UNCHANGED
        return dataclasses.replace(thing, lets=lets, body=body)
    if isinstance(thing, s.ElseStatement):
        body = rewritten(thing.body)
        return rw.UNCHANGED if body is thing.body else dataclasses.replace(thing, body=body)
    if isinstance(thing, MatchExpression):
        arms = [dataclasses.replace(arm, lets=lets) if (lets := rewritten(arm.lets)) is not arm.lets else arm
                for arm in thing.arms]
        if all(new is old for new, old in zip(arms, thing.arms)):
            return rw.UNCHANGED
        return dataclasses.replace(thing, arms=arms)
    return rw.UNCHANGED


def binding_lets(statements: "list[s.Statement]") -> "list[s.LetStatement]":
    """The value bindings a statement list declares: plain lets, and each
    destructure's targets. Shared by the unused-binding warning and the
    drop-insertion pass, which both ask "what does this scope bind?"."""
    out: list[s.LetStatement] = []
    for stmt in statements:
        if isinstance(stmt, s.DestructureStatement):
            out += stmt.flatten()
        elif isinstance(stmt, s.LetStatement):
            out.append(stmt)
    return out
