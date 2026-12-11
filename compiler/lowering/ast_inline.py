"""AST-level inlining, run before lambda lifting.

Two transformations applied to fixpoint:

1. **Function inlining.** A direct call `f(a1, …, an)` that appears as the
   whole value of a `ret`, `let`, or `action` statement is replaced with the
   callee's body nested as a `BlockExpression`: its parameters become fresh
   `let` statements at the head of the block, its statements follow, and its
   trailing value is the block's value. Nesting (rather than splicing the
   statements into the caller) keeps a callee's early `return` scoped to the
   inlined block — a `return` branches to the end of its nearest enclosing
   block, so it behaves as the call's value with no special handling.

   A function is inlinable when it is a free (non-class-member) function,
   not foreign, not part of a call-graph cycle, and either carries an
   `[inline]` attribute or has an AST node count under a threshold.

2. **Lambda beta-reduction at expression position.** Two sub-cases:
   - IIFE — `(λ)(args)` substitutes args directly into the lambda body.
   - Let-bound single-use lambda — `let f = λ; … f(args) …` where `f`
     is used exactly once and as the function of a call, inlines the
     call and drops the `let`.

Lambdas have no side effects so substitution may duplicate evaluation of
arg expressions safely — but for clarity the pass restricts beta-reduction
to "cheap" argument expressions (variable references, literals, dot-chains
rooted at a local). Other cases are left alone.

Class member methods are out of scope for this pass.
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw
from typing import Any, Callable, cast

import pyast.expression as e
import pyast.match as m
import pyast.resolver as g
import pyast.statement as s
import pyast.typespec as t
import pyast.utils as u

import codegen.ir as cg_ir
from langtools import strongly_connected_components
from parsing.tokenizer import LineRef


_SIZE_THRESHOLD = 10

_EMPTY_IMPORTS = s.ImportGroup(tuple())


# ─────────────────────────────────────────────────────────────────────────────
# Node counting, name reference collection, substitution
# ─────────────────────────────────────────────────────────────────────────────

def _node_count(obj: Any) -> int:
    """Rough AST-size measure: counts Expression and Statement instances
    reachable from obj (including itself)."""
    total = [0]

    def visit(_resolver, thing):
        if isinstance(thing, (e.Expression, s.Statement, m.MatchArm)):
            total[0] += 1
        return rw.UNCHANGED

    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, s.Statement):
                item.search_and_replace(g.ResolverRoot([]), visit)
    elif isinstance(obj, (s.Statement, e.Expression)):
        obj.search_and_replace(g.ResolverRoot([]), visit)
    return total[0]


def _collect_called_names(body: e.BlockExpression) -> set[str]:
    """Names that appear as the function of a CallExpression anywhere in a
    function body — its statements AND its trailing value. `ret <expr>` leaves
    the block with no statements at all, so reading only the statement list
    reported no calls for most functions and every call-graph cycle survived
    the prune below."""
    names: set[str] = set()

    def visit(_resolver, thing):
        if isinstance(thing, e.CallExpression) and isinstance(thing.function, e.NamedExpression):
            names.add(thing.function.name)
        return thing

    body.search_and_replace(g.ResolverRoot([]), visit)
    return names


def _count_name_refs(obj: Any, name: str) -> int:
    """Count references to `name` as a plain NamedExpression (any position)."""
    count = [0]

    def visit(_resolver, thing):
        if isinstance(thing, e.NamedExpression) and thing.name == name:
            count[0] += 1
        return thing

    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, s.Statement):
                item.search_and_replace(g.ResolverRoot([]), visit)
    elif isinstance(obj, (s.Statement, e.Expression, m.MatchArm)):
        obj.search_and_replace(g.ResolverRoot([]), visit)
    return count[0]


def _substitute_names(obj: Any, mapping: dict[str, e.Expression]) -> Any:
    """Replace every NamedExpression whose name is a key in `mapping` with the
    corresponding expression. Works over Expression, Statement, MatchArm, and
    lists of Statement."""
    def replace(_resolver, thing):
        if isinstance(thing, e.NamedExpression) and thing.name in mapping:
            return mapping[thing.name]
        return rw.UNCHANGED

    resolver = g.ResolverRoot([])
    if isinstance(obj, list):
        return [rw.resolved(item.search_and_replace(resolver, replace), item) if isinstance(item, s.Statement) else item
                for item in obj]
    if isinstance(obj, (s.Statement, e.Expression, m.MatchArm)):
        return rw.resolved(obj.search_and_replace(resolver, replace), obj)
    return obj


def _rename_match_patterns(body: "e.Expression | list[s.Statement]", suffix: str) -> "e.Expression | list[s.Statement]":
    """Rename all match arm pattern variables in body by appending suffix.

    Prevents pattern variable names (e.g., the `x` in `?>`) from being captured
    when the inlined body is substituted into a context that also has a binding
    with the same name (e.g., a nested inlining of the same function).
    """
    bound: set[str] = set()

    def _collect(_r, thing):
        if isinstance(thing, m.MatchExpression):
            for arm in thing.arms:
                # Every pattern binds, at every position and depth. Miss one
                # and each inlined copy redefines the same stack var — SSA
                # single-definition.
                bound.update(arm.bound_names())
        return rw.UNCHANGED

    resolver = g.ResolverRoot([])
    if isinstance(body, list):
        for statement in body:
            statement.search_and_replace(resolver, _collect)
    else:
        body.search_and_replace(resolver, _collect)

    if not bound:
        return body

    renames = {n: n + suffix for n in bound}

    def _rename(_r, thing):
        if isinstance(thing, e.NamedExpression) and thing.name in renames:
            return dataclasses.replace(thing, name=renames[thing.name])
        if isinstance(thing, m.MatchExpression):
            new_arms = [arm.renamed(renames) if arm.bound_names() & renames.keys() else arm
                        for arm in thing.arms]
            if any(na is not oa for na, oa in zip(new_arms, thing.arms)):
                return dataclasses.replace(thing, arms=new_arms)
        return rw.UNCHANGED

    if isinstance(body, list):
        return [rw.resolved(statement.search_and_replace(resolver, _rename), statement) for statement in body]
    return rw.resolved(body.search_and_replace(resolver, _rename), body)


def _rename_let_vars(statements: list[s.Statement], suffix: str) -> tuple[list[s.Statement], dict[str, str]]:
    """Rename every let-bound name in `statements` by appending `suffix`, so that
    inlining the same function at two sites doesn't create duplicate
    identifiers. Returns (new_stmts, rename_map)."""
    rename: dict[str, str] = {}
    for statement in statements:
        if isinstance(statement, s.LetStatement):
            rename[statement.name] = statement.name + suffix

    def replace(_resolver, thing):
        if isinstance(thing, e.NamedExpression) and thing.name in rename:
            return dataclasses.replace(thing, name=rename[thing.name])
        if isinstance(thing, s.LetStatement) and thing.name in rename:
            return dataclasses.replace(thing, name=rename[thing.name])
        return rw.UNCHANGED

    resolver = g.ResolverRoot([])
    new_stmts = [rw.resolved(stm.search_and_replace(resolver, replace), stm) for stm in statements]
    return new_stmts, rename


# ─────────────────────────────────────────────────────────────────────────────
# Cheap-expression test — gates *whether* a lambda application is worth inlining
# ─────────────────────────────────────────────────────────────────────────────

def _is_cheap(expression: e.Expression) -> bool:
    """True for a trivial argument (a name, literal, or dotted name). Used to
    decide *whether* to inline a lambda application — inlining one whose argument
    is a computed call would cascade into the recursive stdlib combinators and
    blow up the inline fixpoint. (It no longer governs *how* parameters are
    bound: they are always let-bound, never substituted.)"""
    if isinstance(expression, (e.NamedExpression, e.IntegerExpression, e.StringExpression,
                         e.NothingExpression)):
        return True
    if isinstance(expression, e.DotExpression):
        return _is_cheap(expression.base)
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Inlinability
# ─────────────────────────────────────────────────────────────────────────────

def _is_inlinable_function(fn: s.FunctionStatement, class_members: set[str], optimization_level: int) -> bool:
    if fn.name in class_members:
        return False
    if "foreign" in fn.attributes:
        return False
    if "future" in fn.attributes:
        return False  # the body is the unit a worker runs (lowering/future_functions.py)
    if not isinstance(fn.body, e.BlockExpression):
        return False
    if fn.type_params:
        return False  # still generic — monomorphisation should have run first
    mode = fn.inline_mode()
    if mode is cg_ir.InlineMode.NEVER:
        return False
    if mode is cg_ir.InlineMode.EARLY:
        return True  # bare `[inline]`: a structural hint, taken at every level
    # Size-heuristic inlining of ordinary small functions runs at all levels: it
    # is structurally load-bearing (gating it regresses -O0). `[inline(always)]`
    # is the codegen inliner's, gated by the optimisation level (only -O3 inlines
    # it regardless of size), so here it is treated like an unmarked function.
    # `optimization_level` is unused but kept for symmetry.
    return _node_count(fn.body) < _SIZE_THRESHOLD


def _find_class_member_names(statements: list[s.Statement]) -> set[str]:
    names: set[str] = set()
    for statement in statements:
        if isinstance(statement, s.ClassStatement):
            for inner in statement.statements:
                if isinstance(inner, s.FunctionStatement):
                    names.add(inner.name)
    return names


def _build_catalog(statements: list[s.Statement], optimization_level: int) -> dict[str, s.FunctionStatement]:
    """Map of inlinable function name → FunctionStatement. Excludes any
    function that is part of a call-graph cycle."""
    class_members = _find_class_member_names(statements)
    candidates: dict[str, s.FunctionStatement] = {}
    for statement in statements:
        if isinstance(statement, s.FunctionStatement) and _is_inlinable_function(statement, class_members, optimization_level):
            candidates[statement.name] = statement

    # Prune cycles (including self-recursion). Build call graph over
    # candidates and keep only functions whose reachable call set doesn't
    # include themselves.
    callees: dict[str, set[str]] = {
        name: _collect_called_names(fn.body) & candidates.keys()
        for name, fn in candidates.items()
        if isinstance(fn.body, e.BlockExpression)
    }

    return {name: fn for name, fn in candidates.items() if not _reaches_self(name, callees)}


def _reaches_self(start: str, edges: dict[str, set[str]]) -> bool:
    """Does `start` reach itself along `edges`: is it recursive? Shared by the
    two inliners, which refuse recursion by the same rule."""
    seen: set[str] = set()
    stack = [start]
    while stack:
        cur = stack.pop()
        for callee in edges.get(cur, ()):
            if callee == start:
                return True
            if callee not in seen:
                seen.add(callee)
                stack.append(callee)
    return False


# ─────────────────────────────────────────────────────────────────────────────
# Stage 1 — function inlining at statement positions
# ─────────────────────────────────────────────────────────────────────────────

_inline_counter = [0]


def _fresh_suffix() -> str:
    _inline_counter[0] += 1
    return f"$inl{_inline_counter[0]}"


def _inline_function_call(
        call: e.CallExpression,
        target: s.FunctionStatement,
        line_ref: LineRef) -> tuple[list[s.Statement], e.Expression] | None:
    """Expand a call to `target` into (prologue statements, final value expr).

    The prologue consists of lets that bind each parameter to its argument,
    followed by the target's body statements.  The target's body value is
    returned as the expression that replaces the original call site.

    Returns None if the call can't be inlined (argument count mismatch, etc.)."""
    if not isinstance(target.body, e.BlockExpression):
        return None
    parameters = list(target.parameters.flatten())
    if not isinstance(call.parameter, e.TupleExpression):
        return None
    arguments = [te.value for te in call.parameter.expressions]
    if len(arguments) != len(parameters):
        return None

    suffix = _fresh_suffix()

    # Clone body statements with renamed lets AND match arm patterns.
    body_stmts, let_rename = _rename_let_vars(list(target.body.statements), suffix)
    body_stmts = cast(list[s.Statement], _rename_match_patterns(body_stmts, suffix))

    # Apply the same renames to the body value expression.
    body_value: e.Expression = target.body.value
    if let_rename:
        body_value = _substitute_names(body_value,
            {old: e.NamedExpression(line_ref, new) for old, new in let_rename.items()})
    body_value = cast(e.Expression, _rename_match_patterns(body_value, suffix))

    # Build the param → argument mapping.
    param_subst: dict[str, e.Expression] = {}
    prologue: list[s.Statement] = []
    for param, arg in zip(parameters, arguments):
        new_param_name = param.name + suffix
        param_subst[param.name] = e.NamedExpression(line_ref, new_param_name)
        prologue.append(s.LetStatement(
            line_ref,
            new_param_name,
            _EMPTY_IMPORTS,
            {},
            (),
            arg,
            param.declared_type,
        ))

    # Apply param substitutions to the body.
    body_stmts = cast(list[s.Statement], _substitute_names(body_stmts, param_subst))
    body_value = cast(e.Expression, _substitute_names(body_value, param_subst))

    prologue.extend(body_stmts)
    return prologue, body_value


def _try_inline_call_at_stmt(
        statement: s.Statement,
        catalog: dict[str, s.FunctionStatement],
        currently_inlining: set[str]) -> list[s.Statement] | None:
    """Inline when statement's top-level expression is a direct call to a catalog
    function. Returns the replacement list or None if no inline happened."""
    if isinstance(statement, s.ReturnStatement):
        call = statement.value
        def wrap(expr): return dataclasses.replace(statement, value=expr)
    elif isinstance(statement, s.LetStatement):
        if statement.default_value is None:
            return None
        # A deferred-init let's RHS becomes the body of a deferred
        # closure (currently via `lower_lazy_lets` for `[lazy]`).  Lifting
        # an inlined call's args into outer `let`s would move references
        # out of that body and *before* the let's textual position —
        # defeating forward-ref-between-lazies (the references would
        # evaluate at the wrong time).  Expression-level beta-reduction
        # still inlines inside the RHS.
        if statement.is_deferred_init():
            return None
        call = statement.default_value
        def wrap(expr): return dataclasses.replace(statement, default_value=expr)
    elif isinstance(statement, s.ActionStatement):
        call = statement.action
        def wrap(expr): return dataclasses.replace(statement, action=expr)
    else:
        return None

    if not isinstance(call, e.CallExpression) or not isinstance(call.function, e.NamedExpression):
        return None
    target_name = call.function.name
    if target_name not in catalog or target_name in currently_inlining:
        return None
    target = catalog[target_name]

    result = _inline_function_call(call, target, statement.line_ref)
    if result is None:
        return None
    prologue, final_expr = result
    # Nest the callee body as a BlockExpression rather than splicing its
    # statements into the caller. A `return` inside the callee then branches to
    # the end of *this* inlined block (not the caller's body), so an early
    # return is scoped correctly with no special handling — the same way
    # expression-position inlining already nests. A callee that is a single
    # value (no prologue) needs no block.
    inlined: e.Expression = (e.BlockExpression(statement.line_ref, prologue, final_expr)
                             if prologue else final_expr)
    return [wrap(inlined)]


# ─────────────────────────────────────────────────────────────────────────────
# Stage 2 — lambda beta-reduction
# ─────────────────────────────────────────────────────────────────────────────

def _inline_let_bound(body: e.Expression,
                      params: list[s.LetStatement],
                      arguments: list[e.Expression],
                      return_type: "t.TypeSpec | None",
                      resolver: "g.Resolver | None") -> e.Expression | None:
    """Inline a function/lambda by binding each parameter to a `let` holding its
    argument, then running the (alpha-renamed) body.

    One recursive pass freshens every name *bound by the body* — the parameters
    and every let, at any depth — with a unique suffix, rewriting both the
    binding sites and every use. Because the parameters are renamed in that same
    pass, turning each into a `let` is then trivial: it already has a unique name
    that the body's references (including those held as strings inside a
    `LoopExpression`, which tracks them through its `search_and_replace`) point
    at. Parameters are never substituted with their argument expression, so a
    loop-carried parameter (re-bound by a back-edge), a union-typed parameter
    (whose let preserves the declared type for match dispatch and coercion), and
    an argument used many times or with side effects all behave the same, with
    no special-casing and no clashes across inline sites."""
    if len(params) != len(arguments):
        return None

    suffix = _fresh_suffix()
    root = g.ResolverRoot([])

    # Every name the body binds: the parameters plus every let, collected
    # recursively (so lets nested inside blocks, loops and match arms are caught).
    bound: set[str] = {p.name for p in params}
    def collect(_r, thing):
        if isinstance(thing, s.LetStatement):
            bound.add(thing.name)
        return rw.UNCHANGED
    body.search_and_replace(root, collect)
    rename = {n: n + suffix for n in bound}

    def apply_rename(_r, thing):
        if isinstance(thing, e.NamedExpression) and thing.name in rename:
            return dataclasses.replace(thing, name=rename[thing.name])
        if isinstance(thing, s.LetStatement) and thing.name in rename:
            return dataclasses.replace(thing, name=rename[thing.name])
        return thing
    renamed = cast(e.Expression, body.search_and_replace(root, apply_rename))
    renamed = cast(e.Expression, _rename_match_patterns(renamed, suffix))

    if isinstance(renamed, e.BlockExpression):
        body_stmts: list[s.Statement] = list(renamed.statements)
        body_value: e.Expression = renamed.value
        line_ref = renamed.line_ref
    else:
        body_stmts, body_value, line_ref = [], renamed, renamed.line_ref

    # Each parameter becomes a simple let — its uses in the body already carry
    # the renamed name from the pass above.
    prologue: list[s.Statement] = []
    for p, arg in zip(params, arguments):
        # The let takes the parameter's declared type — for a generic
        # specialisation that is the concrete (monomorphised) type, whereas the
        # argument's inferred type can still be the pruned generic. Fall back to
        # the argument's type only when the parameter is untyped.
        bind_type: t.TypeSpec | None = p.declared_type
        if bind_type is None and resolver is not None:
            bind_type = arg.get_type(resolver)
        if bind_type is None:
            return None
        prologue.append(s.LetStatement(arg.line_ref, p.name + suffix, None, {}, (), arg, bind_type))

    all_stmts = prologue + body_stmts
    result: e.Expression = e.BlockExpression(line_ref, all_stmts, body_value) if all_stmts else body_value
    if isinstance(return_type, t.CombinationSpec):
        return e.ConvertExpression(line_ref, result, return_type)
    return result


def _flatten_block_values(statements: list[s.Statement]) -> list[s.Statement]:
    """Merge a `BlockExpression` whose value is itself a `BlockExpression` into a
    single block. Let-bound inlining readily produces such nesting (e.g.
    `length(show(v))` becomes `{let v=…; {let s=show(v); length(s)}}`), and at
    code generation the inner block's statements would share the outer block's
    `s{i}` prefixes — distinct stack vars then collide on one name. Merging the
    statement sequences gives each statement its own index; all names are already
    uniquely suffixed by inlining, so the merge cannot capture."""
    def flatten(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.BlockExpression):
            merged = list(thing.statements)
            value: e.Expression = thing.value
            changed = False
            while True:
                if isinstance(value, e.BlockExpression):
                    merged.extend(value.statements)
                    value = value.value
                    changed = True
                    continue
                # A Convert between the block and a nested block hides the
                # same collision (a union-returning ctor inlined at a `ret`
                # wraps its body block in the union conversion): the
                # conversion applies to the inner block's VALUE, so hoist the
                # statements and keep converting the value. Without this the
                # inner block survives as the outer's value, generates with
                # no s{i} prefix, and its statement paths collide with the
                # outer's (SSA "defined 2 times").
                if (isinstance(value, e.ConvertExpression)
                        and isinstance(value.inner, e.BlockExpression)):
                    ib = value.inner
                    merged.extend(ib.statements)
                    value = dataclasses.replace(value, inner=ib.value)
                    changed = True
                    continue
                break
            if changed:
                return dataclasses.replace(thing, statements=merged, value=value)
        return rw.UNCHANGED
    resolver = g.ResolverRoot(statements)
    return [rw.resolved(stmt.search_and_replace(resolver, flatten), stmt) for stmt in statements]


def _beta_reduce_lambda(lambda_expr: e.LambdaExpression,
                        arguments: list[e.Expression]) -> e.Expression | None:
    """Inline a lambda application by binding its parameters to lets (see
    `_inline_let_bound`).

    Higher-order lambdas — those taking a callable/tuple/union parameter — are
    left alone: they are the recursive/closure combinators whose unbounded
    inlining would not terminate. (With let-binding there is no
    substitution-duplication concern, so the old cheap-argument restriction is
    gone — only this termination guard remains.)"""
    params = list(lambda_expr.parameters.flatten())
    if len(params) != len(arguments):
        return None
    for p in params:
        if isinstance(p.declared_type, (t.CombinationSpec, t.TupleSpec, t.CallableSpec)):
            return None
    for arg in arguments:
        if not _is_cheap(arg):
            return None
    ret_t = (lambda_expr.return_type.result
             if isinstance(lambda_expr.return_type, t.CallableSpec) else None)
    return _inline_let_bound(lambda_expr.expression, params, arguments, ret_t, None)


def _expr_inline_function(
        target: s.FunctionStatement,
        arguments: list[e.Expression],
        resolver: "g.Resolver | None" = None) -> e.Expression | None:
    """Inline `target` at expression position by binding its parameters to lets
    (see `_inline_let_bound`)."""
    if not isinstance(target.body, e.BlockExpression):
        return None
    return _inline_let_bound(target.body, list(target.parameters.flatten()),
                             arguments, target.return_type, resolver)


def _binds_lambda(statement: s.Statement) -> bool:
    """`let f = <lambda>`: the only binding `_beta_reduce_expressions` acts on."""
    return (isinstance(statement, s.LetStatement)
            and isinstance(statement.default_value, e.LambdaExpression))


def _single_use_lambdas(stmts: list[s.Statement]) -> dict[str, e.LambdaExpression]:
    """The block's let-bound lambdas that may be inlined at their one use:
    referenced exactly once in the whole block, and not reaching themselves
    through the block's other let-bound lambdas. A recursive one keeps a call
    to itself in every inlined copy, so inlining it never ends (#178). The
    block's lets are not ordered, so neither question is asked of only the
    statements after the binding."""
    lambdas = {statement.name: statement for statement in stmts if _binds_lambda(statement)}
    edges = {name: {other for other in lambdas if _count_name_refs(statement, other) > 0}
             for name, statement in lambdas.items()}
    return {name: statement.default_value for name, statement in lambdas.items()
            if sum(_count_name_refs(other, name) for other in stmts) == 1
            and not _reaches_self(name, edges)}


def _beta_reduce_expressions(stmts: list[s.Statement],
                             catalog_for_expr_inline: dict[str, s.FunctionStatement],
                             global_resolver: "g.Resolver | None" = None) -> list[s.Statement]:
    """Apply lambda beta-reduction throughout statements. Two cases:
       (a) `(lambda)(arguments)` — IIFE.
       (b) `f(arguments)` where f is a let-bound lambda used once and not
           recursive (`_single_use_lambdas`)."""
    single_use_lambdas = _single_use_lambdas(stmts)

    def replace(_resolver, thing):
        # A nested block carries its own let-bound single-use lambdas (e.g. the
        # `let f = <lambda>` that let-bound `?>` inlining produces) which the
        # outer statement scan cannot see. Re-reduce it against its own
        # statement scope so those lambdas reach call position and beta-reduce
        # rather than surviving to be lifted into closures. (search_and_replace
        # visits children first, so this fires bottom-up.)
        #
        # ONLY a block that binds a lambda: one that binds none has nothing of
        # its own to reduce, and its contents were reduced on the way up.
        # Re-reducing it anyway walked every nested block again once per
        # enclosing block — exponential in nesting depth, which a `|>`
        # pipeline makes one block per stage (#119).
        if isinstance(thing, e.BlockExpression):
            if not any(_binds_lambda(st) for st in thing.statements):
                return rw.UNCHANGED
            inner = list(thing.statements) + [s.ReturnStatement(thing.value.line_ref, thing.value)]
            reduced = _beta_reduce_expressions(inner, catalog_for_expr_inline, global_resolver)
            if reduced and isinstance(reduced[-1], s.ReturnStatement):
                return dataclasses.replace(thing, statements=reduced[:-1], value=reduced[-1].value)
            return thing
        # IIFE
        if isinstance(thing, e.CallExpression) and isinstance(thing.function, e.LambdaExpression):
            if isinstance(thing.parameter, e.TupleExpression):
                arguments = [te.value for te in thing.parameter.expressions]
                reduced = _beta_reduce_lambda(thing.function, arguments)
                if reduced is not None:
                    return reduced
        # Let-bound single-use lambda
        if isinstance(thing, e.CallExpression) and isinstance(thing.function, e.NamedExpression):
            lam = single_use_lambdas.get(thing.function.name)
            if lam is not None and isinstance(thing.parameter, e.TupleExpression):
                arguments = [te.value for te in thing.parameter.expressions]
                reduced = _beta_reduce_lambda(lam, arguments)
                if reduced is not None:
                    return reduced
        # Catalog function with pure-return body + all-cheap arguments: substitute
        # into the return expression directly. This lets the bind operator
        # collapse even when it appears inside a match arm.
        if isinstance(thing, e.CallExpression) and isinstance(thing.function, e.NamedExpression):
            target = catalog_for_expr_inline.get(thing.function.name)
            if target is not None and isinstance(thing.parameter, e.TupleExpression):
                arguments = [te.value for te in thing.parameter.expressions]
                reduced = _expr_inline_function(target, arguments, _resolver)
                if reduced is not None:
                    return reduced
        return rw.UNCHANGED

    resolver = global_resolver if global_resolver is not None else g.ResolverRoot([])
    new_stmts = [rw.resolved(stmt.search_and_replace(resolver, replace), stmt) for stmt in stmts]

    # Drop `let` statements whose lambda was successfully inlined (they are
    # now dead — no remaining references).
    new_stmts = [
        stm for stm in new_stmts
        if not (isinstance(stm, s.LetStatement)
                and stm.name in single_use_lambdas
                and sum(_count_name_refs(other, stm.name) for other in new_stmts
                        if other is not stm) == 0)
    ]
    return new_stmts


# ─────────────────────────────────────────────────────────────────────────────
# Function-body rewriting
# ─────────────────────────────────────────────────────────────────────────────

def _rewrite_function(fn: s.FunctionStatement,
                      catalog: dict[str, s.FunctionStatement],
                      global_resolver: "g.Resolver | None" = None) -> tuple[s.FunctionStatement, bool]:
    """Inline within fn's body. Returns (new_fn, changed)."""
    if not isinstance(fn.body, e.BlockExpression):
        return fn, False

    changed = False
    currently_inlining = {fn.name}

    # Temporarily represent the body as a flat list ending with a ReturnStatement
    # so the existing statement-level inlining logic can work unchanged.
    value_line = fn.body.value.line_ref
    stmts: list[s.Statement] = list(fn.body.statements) + [s.ReturnStatement(value_line, fn.body.value)]

    # Pass 1: statement-level function inlining.
    new_stmts: list[s.Statement] = []
    for stmt in stmts:
        replaced = _try_inline_call_at_stmt(stmt, catalog, currently_inlining)
        if replaced is not None:
            new_stmts.extend(replaced)
            changed = True
        else:
            new_stmts.append(stmt)
    stmts = new_stmts

    # Pass 2: beta-reduce lambdas (IIFE + let-bound single-use) and
    # expression-position inlining of catalog functions.
    reduced = _beta_reduce_expressions(stmts, catalog, global_resolver)
    if reduced != stmts:
        changed = True
        stmts = reduced

    if not changed:
        return fn, False

    # Extract the final ReturnStatement's value back out as the block value.
    assert isinstance(stmts[-1], s.ReturnStatement)
    new_value = stmts[-1].value
    new_body = dataclasses.replace(fn.body, statements=stmts[:-1], value=new_value)
    return dataclasses.replace(fn, body=new_body), True


# ─────────────────────────────────────────────────────────────────────────────
# Hoist remaining nested functions to global scope
# ─────────────────────────────────────────────────────────────────────────────

def _to_let_lambda(fn: s.FunctionStatement) -> s.LetStatement:
    """Convert a nested FunctionStatement to a LetStatement(LambdaExpression).
    Used only when the function captures outer variables — lambdas.py will
    then lift it to global scope with closure capture. A `[tail]` stays on
    the let, for tail_loop (the next stage) to lower the lambda's body."""
    callable_type = fn.get_type()
    lambda_expr = e.LambdaExpression(
        line_ref=fn.line_ref,
        parameters=fn.parameters,
        expression=fn.body,
        return_type=callable_type,
    )
    return s.LetStatement(
        line_ref=fn.line_ref,
        name=fn.name,
        imports=fn.imports,
        attributes={k: v for k, v in fn.attributes.items() if k == "tail"},
        type_params=(),
        default_value=lambda_expr,
        declared_type=callable_type,
    )


def _free_refs(fn: s.FunctionStatement, also_exclude: set[str]) -> set[str]:
    """Names referenced in fn's body that are not fn's own params/lets/funs or also_exclude."""
    own: set[str] = {p.name for p in fn.parameters.flatten()}
    if isinstance(fn.body, e.BlockExpression):
        for statement in fn.body.statements:
            if isinstance(statement, s.LetStatement):
                own.add(statement.name)
            elif isinstance(statement, s.FunctionStatement):
                own.add(statement.name)
    exclude = own | also_exclude
    refs: set[str] = set()
    def visit(_r, thing):
        if isinstance(thing, e.NamedExpression) and thing.name not in exclude:
            refs.add(thing.name)
        return thing
    if isinstance(fn.body, e.BlockExpression):
        fn.body.search_and_replace(g.ResolverRoot([]), visit)
    return refs


def _specialization_suffix(parent_name: str) -> str:
    """Return the '$generic$…' tail of parent_name, or '' if not a specialisation."""
    idx = parent_name.find('$generic$')
    return parent_name[idx:] if idx >= 0 else ''


def _member_specialization_suffix(member_name: str) -> str:
    """The `@type-signature` monomorphisation appends to a generic class's own
    methods (generics.py) — everything after the member's `name@hash` — or ''
    for a member of a class that is not a specialisation. The signature may
    itself contain `@`, so only the first two separate."""
    parts = member_name.split('@', 2)
    return '@' + parts[2] if len(parts) == 3 else ''


def _rewrite_for_class_method(body: e.Expression, this_target: dict[str, str]) -> e.Expression:
    """Rewrite NamedExpression(`name`) inside a class method body to
    `this.<this_target[name]>` for any `name` in the map — used to expose
    captured outer-scope variables (target == name) and same-class sibling
    methods (target == renamed method) through the implicit `this`
    parameter, mirroring lambdas.py's single-method redirect."""
    def visit(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.NamedExpression) and thing.name in this_target:
            line_ref = thing.line_ref
            return e.DotExpression(line_ref, e.NamedExpression(line_ref, "this"), this_target[thing.name])
        return thing
    return body.search_and_replace(g.ResolverRoot([]), visit)


def _coalesce_mutual_scc(scc_fns: list[s.FunctionStatement],
                         outer_var_types: dict[str, t.TypeSpec],
                         spec_suffix: str) -> tuple[s.ClassStatement, list[s.LetStatement]]:
    """Pack a strongly-connected group of mutually-recursive capturing
    nested functions into a single class with one method per function.

    Mutual letrec across separate per-fn closure objects can't be expressed
    safely — each closure would capture the other's still-unbound
    let-binding at construction time, yielding null fields and a runtime
    crash.  Coalescing makes every cross-call route through `this`, so the
    single shared object owns all the closure fields and no
    forward-reference is needed.  Returns the class plus the parent-scope
    let-bindings that expose each method as a callable named after the
    original nested function."""
    scc_names = {fn.name for fn in scc_fns}
    line_ref = scc_fns[0].line_ref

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
    # order the SCC members happened to be visited in. The bootstrap does the
    # same.
    capture_names = {ref
                     for fn in scc_fns
                     for ref in _free_refs(fn, scc_names)
                     if ref in outer_var_types}
    # A captured `this` — the SCC lives inside a class member — becomes an
    # ordinary field, but not one spelled `this`: that name is taken inside
    # every method body of the class being synthesised here. The field is
    # renamed; the constructor argument still READS the outer `this`, so the
    # two names are carried separately from here on.
    field_names = {n: u.capture_field_name(n, line_ref) for n in capture_names}
    capture_sources = sorted(capture_names)
    union_captures = [(field_names[n], outer_var_types[n]) for n in capture_sources]

    # Give each method a class-unique name distinct from the original
    # nested-fn name.  The let-binding in the parent body keeps the
    # original name (so external callers in fn's body still resolve),
    # while the class method's C symbol won't collide with the local
    # variable for that let-binding.
    method_renames = {fn.name: f"$mut::{fn.name}@{line_ref.hash6()}" + spec_suffix
                      for fn in scc_fns}
    this_target = dict(field_names)
    this_target.update(method_renames)

    # Rewrite each method body so capture refs and sibling-method refs go
    # through `this`, and rename the method itself.
    rewritten_methods: list[s.FunctionStatement] = []
    for fn in scc_fns:
        new_body = _rewrite_for_class_method(fn.body, this_target)
        rewritten_methods.append(dataclasses.replace(fn,
                                                      name=method_renames[fn.name],
                                                      body=new_body))

    cls_name = f"$mutual::class@{line_ref.hash6()}" + spec_suffix
    cls_params = [s.LetStatement(line_ref, name, _EMPTY_IMPORTS, {}, (), None, xtype)
                  for name, xtype in union_captures]
    cls_param_type = t.TupleSpec(line_ref, [t.TupleEntrySpec(name, xtype) for name, xtype in union_captures])
    cls_param = s.DestructureStatement(line_ref, "_", _EMPTY_IMPORTS, {}, (), None,
                                        cls_param_type, cls_params)
    attributes = {"final": e.IntegerExpression(line_ref, 1, 32)}
    cls = s.ClassStatement(line_ref, cls_name, _EMPTY_IMPORTS, attributes, (),
                           cls_param, list(rewritten_methods), [], False, set(), [])

    # One shared instance, then one let-binding per method.  Sharing keeps
    # the closure object identity stable across cross-method calls; cheaper
    # too — single allocation.
    shared_name = f"$mutual::shared@{line_ref.hash6()}" + spec_suffix
    capture_args = [e.TupleEntryExpression.invented(field_names[src], e.NamedExpression(line_ref, src))
                    for src in capture_sources]
    cls_type = t.ClassSpec(line_ref, cls_name)
    shared_expr = e.NewExpression(line_ref, cls_type, e.TupleExpression(line_ref, capture_args))
    shared_let = s.LetStatement(line_ref, shared_name, _EMPTY_IMPORTS, {}, (),
                                 shared_expr, cls_type)
    method_lets: list[s.LetStatement] = [shared_let]
    for fn in scc_fns:
        method_expr = e.DotExpression(line_ref, e.NamedExpression(line_ref, shared_name),
                                       method_renames[fn.name])
        method_lets.append(s.LetStatement(line_ref, fn.name, _EMPTY_IMPORTS, {}, (),
                                           method_expr, fn.get_type()))
    return cls, method_lets


@dataclasses.dataclass(frozen=True)
class _HoistResult:
    """What one function body yielded: the statements replacing the block's own,
    and the declarations that left for global and for class scope.

    The two rewrites differ in kind — `renames` substitutes one name for
    another, `to_member` turns a bare name into a read through the receiver —
    so the caller receives both and applies them to the block value that the
    body statements sit in front of."""
    body: list[s.Statement]
    hoisted: list[s.Statement]
    class_hoisted: list[s.FunctionStatement]
    renames: dict[str, str]
    to_member: dict[str, str]


def _hoist_from_body(fn: s.FunctionStatement,
                     this_type: t.ClassSpec | None = None,
                     enclosing: dict[str, t.TypeSpec] | None = None,
                     spec_suffix: str | None = None) -> _HoistResult:
    """Find fn's nested FunctionStatements and decide how to handle each.

    A function may be declared in any scope of the body: the body block itself,
    or a branch of an `if` in it, however deep (#213). The functions of one
    scope are siblings, and what one of them may capture is everything in scope
    where it is declared: fn's parameters, and the lets of its own scope and of
    every scope around it, an `if`'s leading lets among them. A scope's own
    functions are settled before the scopes inside it, so a function nested in
    a branch sees a closure-bound helper from further out as the let it has
    become.

    Strategy per strongly-connected component of a scope's sibling-call graph:

    - SCC that neither directly captures outer params/lets nor transitively
      calls a capturing SCC → all members hoisted to global scope (no
      closure needed; mutual references resolve via global names).
    - the same, but reaching the enclosing `this` (only possible when fn is a
      class member) → hoisted to CLASS scope as sibling members, which is what
      keeps `this` in scope for them; calls to them route through `this`.
    - SCC of size 1 that needs a closure → converted to LetStatement(lambda)
      in its own scope, so lambdas.py applies the existing single-class
      closure capture.
    - SCC of size >1 that needs a closure → coalesced into one class with
      N methods; this avoids the forward-reference hazard that mutually
      recursive single-method closures would hit at construction time.

    When fn is a generic specialisation (its name contains '$generic$'),
    directly-hoisted inner functions are renamed by appending fn's
    specialisation suffix to prevent name collisions across instantiations.
    renames maps old → new name; callers must apply it to all remaining
    references in fn's body.

    A helper that becomes a closure keeps its body — a lambda body — so the
    functions nested inside IT are hoisted here too, before it is converted:
    nothing visits a lambda body for declarations afterwards. Inside it, every
    enclosing scope is still in scope, so `enclosing` carries those names and
    their types (the host's variables and its closure-bound helpers) and a
    reference to one is a capture, never a global. `spec_suffix` is the
    host's, so a function hoisted from that deep still carries it.
    """
    if not isinstance(fn.body, e.BlockExpression):
        stmts = list(fn.body.statements) if hasattr(fn.body, 'statements') else []
        return _HoistResult(stmts, [], [], {}, {})

    if spec_suffix is None:
        # A helper hoisted to CLASS scope becomes a new own method, so it takes
        # the suffix the class's own methods carry: without it every
        # instantiation's helper has the same name, and where the class's
        # fields do not mention T (one value struct for every instantiation)
        # one instantiation's helper answered for all of them.
        spec_suffix = (_member_specialization_suffix(fn.name) if this_type is not None
                       else _specialization_suffix(fn.name))

    renames: dict[str, str] = {}
    to_member: dict[str, str] = {}
    hoisted: list[s.Statement] = []
    class_hoisted: list[s.FunctionStatement] = []

    def bound(visible: dict[str, t.TypeSpec | None],
              statements: list[s.Statement]) -> dict[str, t.TypeSpec | None]:
        # The variables a scope binds, each with its type where it has one,
        # added to those in scope around it.
        return visible | {let.name: let.declared_type for let in u.binding_lets(statements)}

    def hoist_scope(statements: list[s.Statement],
                    visible: dict[str, t.TypeSpec | None]) -> list[s.Statement]:
        # One scope: its own functions settled, then the scopes inside it.
        in_scope = bound(visible, statements)
        settled = settle_functions(statements, in_scope)
        around = bound(in_scope, settled)   # closure-bound helpers are lets now
        return [hoist_branches(statement, around) for statement in settled]

    def hoist_branches(statement: s.Statement, visible: dict[str, t.TypeSpec | None]) -> s.Statement:
        # A statement of a scope whose functions are settled, with the scopes
        # inside it hoisted in turn.
        return hoist_if(statement, visible) if isinstance(statement, s.IfStatement) else statement

    def hoist_if(conditional: s.IfStatement, visible: dict[str, t.TypeSpec | None]) -> s.Statement:
        # An `if`'s branches are scopes of their own, inside its leading lets.
        inside = bound(visible, conditional.lets)
        return dataclasses.replace(conditional,
                                   true_block=hoist_scope(conditional.true_block, inside),
                                   false_block=hoist_scope(conditional.false_block, inside))

    def settle_functions(statements: list[s.Statement],
                         visible: dict[str, t.TypeSpec | None]) -> list[s.Statement]:
        # One scope's own functions, hoisted or bound as closures.
        nested_fns = [statement for statement in statements
                      if isinstance(statement, s.FunctionStatement) and isinstance(statement.body, e.BlockExpression)]
        if not nested_fns:
            return statements
        sibling_fn_names = {nested.name for nested in nested_fns}
        nested_by_name = {nested.name: nested for nested in nested_fns}

        # Sibling-call edges
        sibling_calls = {nested.name: _free_refs(nested, set()) & sibling_fn_names for nested in nested_fns}

        # What each nested fn reaches OUTSIDE its own siblings — asked twice below,
        # so walked once here.
        outer_refs = {nested.name: _free_refs(nested, sibling_fn_names) for nested in nested_fns}

        # Direct captures: a free reference to a variable in scope (excluding
        # sibling names, which can't be captures because they're co-resident).
        direct_captures = {name for name, refs in outer_refs.items()
                           if refs & visible.keys()}

        # Inside a class member, a helper that needs no closure goes to CLASS
        # scope — all of them, not just those naming `this`. A member has the
        # class's TYPE PARAMETERS in scope as well as its receiver, and a helper
        # using one would lose it at global scope: `fun outOfRange(): T` inside
        # RRBTree's `at` names no receiver but is not a global function.
        # Tracked apart from the captures above because it does not force a
        # closure: a sibling member is handed the receiver by the class.
        direct_this = {nested.name for nested in nested_fns} if this_type is not None else set()

        # SCCs in reverse topological order (callees first).
        sccs = strongly_connected_components([nested.name for nested in nested_fns], sibling_calls)
        scc_index = {name: group for group, scc in enumerate(sccs) for name in scc}

        # Propagate "needs closure" along sibling-call edges: an SCC needs a
        # closure when any member directly captures, or when any sibling call
        # out of the SCC lands in a closure-needing SCC.  Reverse-topo
        # traversal converges in one pass.  "Reaches `this`" propagates the same
        # way and over the same edges: a caller of a sibling member must itself be
        # a sibling member, or the call has no receiver to make.
        scc_needs_closure = [False] * len(sccs)
        scc_needs_this = [False] * len(sccs)
        for group, scc in enumerate(sccs):
            scc_needs_closure[group] = any(name in direct_captures for name in scc)
            scc_needs_this[group] = any(name in direct_this for name in scc)
            for name in scc:
                for callee in sibling_calls[name]:
                    callee_scc = scc_index[callee]
                    if callee_scc == group:
                        continue
                    scc_needs_closure[group] = scc_needs_closure[group] or scc_needs_closure[callee_scc]
                    scc_needs_this[group] = scc_needs_this[group] or scc_needs_this[callee_scc]

        # The types of the fields of a closure class: every typed variable in
        # scope, `this` included inside a class member — implicit rather than
        # declared, so its type comes from the owning class.
        outer_var_types = ({**({"this": this_type} if this_type is not None else {}),
                            **{name: declared for name, declared in visible.items() if declared is not None}}
                           if any(scc_needs_closure) else {})

        # Settled BEFORE anything is built, because the redirect changes the bodies
        # the other two strategies are handed: a closure-bound helper that calls a
        # class-hoisted sibling reaches it through a captured `this`, and that
        # capture only exists if the `this` reference is already in its body when
        # the capture set is computed.
        scope_to_member: dict[str, str] = {}
        for group, scc in enumerate(sccs):
            if scc_needs_closure[group] or not scc_needs_this[group]:
                continue
            for name in scc:
                scope_to_member[name] = (name + spec_suffix
                                         if spec_suffix and not name.endswith(spec_suffix)
                                         else name)
        if scope_to_member:
            to_member.update(scope_to_member)
            statements = [cast(s.Statement, _rewrite_for_class_method(statement, scope_to_member))
                          for statement in statements]
            nested_fns = [statement for statement in statements
                          if isinstance(statement, s.FunctionStatement) and isinstance(statement.body, e.BlockExpression)]
            nested_by_name = {nested.name: nested for nested in nested_fns}

        new_body: list[s.Statement] = []
        processed_scc: set[int] = set()

        # The helpers that become closures (let-bound lambdas): a closure beside
        # them captures them as it does a variable.
        closure_helpers = {nested.name: nested.get_type() for nested in nested_fns
                           if scc_needs_closure[scc_index[nested.name]]}

        # What a closure-bound helper's own nested functions see from out here:
        # every variable in scope at this level, and the closure-bound helpers
        # beside it. `this` is not passed down: a helper reaching it goes to
        # class scope by the existing route.
        inner_env = {name: declared for name, declared in outer_var_types.items() if name != "this"} | closure_helpers

        def hoist_inside(member: s.FunctionStatement) -> s.FunctionStatement:
            inner, inner_hoisted, inner_class = _hoist_one_function(
                member, this_type, enclosing=inner_env, spec_suffix=spec_suffix)
            hoisted.extend(inner_hoisted)
            class_hoisted.extend(inner_class)
            return inner

        for statement in statements:
            if not (isinstance(statement, s.FunctionStatement) and isinstance(statement.body, e.BlockExpression)):
                new_body.append(statement)
                continue
            if statement.name not in scc_index:
                new_body.append(statement)
                continue
            group = scc_index[statement.name]
            if group in processed_scc:
                continue
            processed_scc.add(group)
            scc_member_fns = [nested_by_name[name] for name in sccs[group]]

            if not scc_needs_closure[group] and scc_needs_this[group]:
                # To CLASS scope. A member declares no trait scope of its own — it
                # compiles under the owner class's `where`, the very clause fn was
                # resolved against — so unlike the global case there is nothing to
                # make explicit. Nor is the name a `renames` entry: the redirect
                # above already rewrote every reference, spec suffix and all.
                class_hoisted.extend(
                    dataclasses.replace(member, name=to_member[member.name],
                                        is_nested=False, trait_params=())
                    for member in scc_member_fns)
            elif not scc_needs_closure[group]:
                # To top level: the function loses the owner's lexical trait scope,
                # so make the owner's `where` explicit on it (an inner function has
                # none of its own), and it now establishes its own scope. Deeper
                # nesting inherits correctly because this hoisted function is itself
                # re-processed (see the recursion in _hoist_nested_fns_to_lambdas),
                # carrying these traits down.
                for member in scc_member_fns:
                    member = dataclasses.replace(member, is_nested=False, trait_params=fn.trait_params)
                    if spec_suffix and not member.name.endswith(spec_suffix):
                        unique_name = member.name + spec_suffix
                        renames[member.name] = unique_name
                        hoisted.append(dataclasses.replace(member, name=unique_name))
                    else:
                        hoisted.append(member)
            elif len(scc_member_fns) == 1:
                new_body.append(_to_let_lambda(hoist_inside(scc_member_fns[0])))
            else:
                declaration, lets = _coalesce_mutual_scc([hoist_inside(member) for member in scc_member_fns],
                                                  outer_var_types | closure_helpers, spec_suffix)
                hoisted.append(declaration)
                new_body.extend(lets)
        return new_body

    body = hoist_scope(list(fn.body.statements), bound(dict(enclosing or {}), fn.parameters.flatten()))
    return _HoistResult(body, hoisted, class_hoisted, renames, to_member)



def _hoist_one_function(fn: s.FunctionStatement,
                        this_type: t.ClassSpec | None,
                        enclosing: dict[str, t.TypeSpec] | None = None,
                        spec_suffix: str | None = None) -> tuple[s.FunctionStatement,
                                                                 list[s.Statement],
                                                                 list[s.FunctionStatement]]:
    """Hoist out of one function body. Returns the rewritten function, what it
    sent to global scope, and what it sent to its owning class. `enclosing`
    and `spec_suffix` are given only for a helper nested inside another
    function's closure (see _hoist_from_body)."""
    res = _hoist_from_body(fn, this_type, enclosing, spec_suffix)
    body_stmts = res.body
    hoisted = res.hoisted
    class_hoisted = res.class_hoisted
    # `_hoist_from_body` redirected the body STATEMENTS before it decided
    # anything, because the redirect changes what the closure strategies see.
    # The block VALUE sits behind them and takes the same redirect here.
    body_value = (_rewrite_for_class_method(fn.body.value, res.to_member)
                  if res.to_member else fn.body.value)

    if res.renames:
        def _rename(_r, thing, _rn=res.renames):
            if isinstance(thing, e.NamedExpression) and thing.name in _rn:
                return dataclasses.replace(thing, name=_rn[thing.name])
            return thing
        resolver = g.ResolverRoot([])
        body_stmts = [st.search_and_replace(resolver, _rename) for st in body_stmts]
        body_value = body_value.search_and_replace(resolver, _rename)
        hoisted = [cast(s.Statement, h.search_and_replace(resolver, _rename))
                   for h in hoisted]
        class_hoisted = [cast(s.FunctionStatement, h.search_and_replace(resolver, _rename))
                         for h in class_hoisted]

    new_body = dataclasses.replace(fn.body, statements=body_stmts, value=body_value)
    return dataclasses.replace(fn, body=new_body), hoisted, class_hoisted


def _class_declares_nested_fns(cls: s.ClassStatement) -> bool:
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
               for member in cls.statements)


def _hoist_in_class(cls: s.ClassStatement) -> tuple[s.ClassStatement, list[s.Statement]]:
    """Hoist out of every member body of one class.

    A member reaching `this` lands back here as a new sibling, and that sibling
    may itself nest, so the walk repeats until a round adds none. It terminates
    because each round consumes the declarations it walks over: what it adds is
    one nesting level shallower than the body it came out of."""
    if not _class_declares_nested_fns(cls):
        return cls, []
    this_type = t.ClassSpec(cls.line_ref, cls.name,
                            type_params=tuple(tp.type for tp in cls.type_params))
    members: list[s.DataStatement] = []
    to_global: list[s.Statement] = []
    pending: list[s.DataStatement] = list(cls.statements)
    while pending:
        added: list[s.DataStatement] = []
        for member in pending:
            if isinstance(member, s.FunctionStatement) and isinstance(member.body, e.BlockExpression):
                member, hoisted, siblings = _hoist_one_function(member, this_type)
                to_global.extend(hoisted)
                added.extend(siblings)
            members.append(member)
        pending = added
    return dataclasses.replace(cls, statements=members), to_global


def _hoist_nested_fns_to_lambdas(statements: list[s.Statement]) -> list[s.Statement]:
    """After the inlining fixpoint, hoist any FunctionStatement still nested inside
    a function body — a free function's or a class member's alike.

    If the nested function captures outer parameters or let-bindings it is
    converted to a LetStatement(lambda) for lambdas.py to lift with closure
    capture.  If it reaches the enclosing `this` but needs no closure it becomes
    a sibling member of the owning class.  Otherwise it is extracted directly to
    global scope — no closure needed, mutual-recursion-safe.  Applied recursively
    so that nested-inside-nested functions are also hoisted.
    """
    result: list[s.Statement] = []
    extra: list[s.Statement] = []
    for statement in statements:
        if isinstance(statement, s.FunctionStatement) and isinstance(statement.body, e.BlockExpression):
            # A free function has no receiver, so nothing can be class-hoisted
            # out of it and the third bucket comes back empty.
            new_fn, hoisted, _ = _hoist_one_function(statement, None)
            result.append(new_fn)
            extra.extend(hoisted)
        elif isinstance(statement, s.ClassStatement):
            new_cls, hoisted = _hoist_in_class(statement)
            result.append(new_cls)
            extra.extend(hoisted)
        else:
            result.append(statement)
    if extra:
        extra = _hoist_nested_fns_to_lambdas(extra)
        return result + extra
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

_MAX_ITERATIONS = 10


def inline_ast(statements: list[s.Statement], optimization_level: int = 0) -> list[s.Statement]:
    """Run function inlining and lambda beta-reduction to fixpoint.

    Runs before lambda lifting so that lambdas inlined away here never
    become heap-allocated closure classes. Size-heuristic FUNCTION inlining is
    gated at -O2+ (see _is_inlinable_function); lambda beta-reduction runs at all
    levels regardless.
    """
    _inline_counter[0] = 0
    # Nested functions were hoisted by the lowering/hoist_nested.py stage
    # (before tail_loop); bodies here contain no FunctionStatements.
    current = list(statements)
    for _ in range(_MAX_ITERATIONS):
        catalog = _build_catalog(current, optimization_level)
        if not catalog:
            break
        changed = False
        global_resolver = g.ResolverRoot(current)
        new_stmts: list[s.Statement] = []
        for statement in current:
            if isinstance(statement, s.FunctionStatement):
                new_fn, fn_changed = _rewrite_function(statement, catalog, global_resolver)
                new_stmts.append(new_fn)
                changed = changed or fn_changed
            else:
                new_stmts.append(statement)
        current = new_stmts
        if not changed:
            break
    # Normalise away block-valued blocks created by let-bound inlining, so
    # nested blocks don't collide on their `s{i}` generation prefixes.
    return _flatten_block_values(current)
