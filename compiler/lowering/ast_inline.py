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
from typing import Any, cast

import pyast.expression as e
import pyast.match as m
import pyast.resolver as g
import pyast.statement as s
import pyast.typespec as t

import codegen.ir as cg_ir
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

# The suffixes made so far in the function being rewritten: _rewrite_function
# starts it from the function's own count (FunctionStatement.inlined) and
# stores it back, so `$inl1`, `$inl2`, … count within each function. The port
# threads it as an Int.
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
    _inline_counter[0] = fn.inlined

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
    return dataclasses.replace(fn, body=new_body, inlined=_inline_counter[0]), True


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
