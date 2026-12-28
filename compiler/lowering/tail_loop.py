"""`[tail]` self-recursion → loop lowering.

For a `[tail]`-marked function that is self-recursive with *every* self-call in
tail position, wrap the body in a `LoopExpression` and rewrite each tail
self-call into a `RecurExpression`, then strip the `[tail]` attribute. The loop
becomes a real back-edge in the generated IR, so the function compiles to a
constant-stack loop. Sync functions become plain loops; async functions become
loops *inside* the async state machine — async lowering promotes the
loop-carried vars into the task-heap state across suspensions, and the loop head
(in the pre-first-suspend block) is reachable from the back-edge. There is no
trampoline.

Applies to top-level *and* nested functions. Runs before inlining / closure
conversion, while every self-call is still a direct, name-resolved call, so the
recursion can be turned into a loop while it is detectable. It runs after the
hoist (lowering/hoist_nested.py), which has made a nested `[tail]` function that
captures outer variables a let-bound lambda carrying the `[tail]`: its body is
lowered here the same way, its self-calls being calls of the let's name. The
`LoopExpression` survives the closure conversion that follows (it tracks renames
through `search_and_replace` and its labels are function-local), so the
captured state lives on the closure and the loop-carried params stay a
constant-stack back-edge.

Union widening is no longer an AST pass, so this lowering has no ordering
dependency on it: a `[tail]` body's non-recursive exits are coerced to the
function's return type when the `LoopExpression` generates its body (it threads
the return type down via `generate_to`), and the recursive call (now a
`RecurExpression`) coerces its arguments to the parameter types at the back-edge.

A `[tail]` function that is not self-recursive, or has a self-call in a non-tail
position, is a hard error — `[tail]` asserts "I am a tail-recursive loop", and
an unconverted self-call would silently lose that guarantee. A self-call reaching
this function from inside a nested lambda is a normal recursive call, not a tail
call, and is ignored.
"""
from __future__ import annotations

import dataclasses
import pyast.rewrite as rw

from parsing.parselib import Error
from parsing.tokenizer import LineRef

import pyast.expression as e
import pyast.match as m
import pyast.statement as s
import pyast.typespec as t
import pyast.resolver as g
import pyast.utils as u
from pyast.source_files import SourceFile, each_file_reporting


def lower_tail_loops(files: list[SourceFile]) -> tuple[list[SourceFile], list[Error]]:
    """The files, and the errors found. Every `[tail]` function is lowered,
    wherever it is declared: at top level, as a class member, or in any
    statement scope of a body — a block, a branch of an `if`, a match arm's
    lets — which the shared scope walk reaches, innermost first, so a function
    nested in another is lowered before it. Nothing is resolved by name, so the
    walks need no resolver of the program."""
    resolver = g.ResolverRoot([])

    def lowered_file(statements: list[s.Statement]) -> tuple[list[s.Statement], list[Error]]:
        """One file's statements, and its errors."""
        errors: list[Error] = []

        def lower_scope(scope: list[s.Statement]) -> list[s.Statement] | None:
            lowered = [_lower(statement, resolver, errors) for statement in scope]
            return None if all(new is old for new, old in zip(lowered, scope)) else lowered

        def visit(_resolver: g.Resolver, thing):
            return u.rewrite_statement_scopes(thing, lower_scope)

        lowered = [_lower(rw.resolved(statement.search_and_replace(resolver, visit), statement), resolver, errors)
                   for statement in statements]
        return lowered, errors

    files, reports = each_file_reporting(files, lowered_file)
    return files, [error for errors in reports for error in errors]


def _lower(statement: s.Statement, resolver: g.Resolver, errors: list[Error]) -> s.Statement:
    """One declaration lowered when it is `[tail]`, the scopes inside it already
    done: a function, each member of a class, or a capturing nested function,
    which the hoist (run before this pass) made a let-bound lambda, keeping its
    `[tail]` on the let."""
    if isinstance(statement, s.FunctionStatement):
        if "tail" not in statement.attributes or statement.body is None:
            return statement
        body = _lower_body(statement.name, statement.line_ref, statement.parameters, statement.return_type,
                           statement.body, resolver, errors)
        return statement if body is None else dataclasses.replace(
            statement, body=body, attributes=_without_tail(statement.attributes))
    if isinstance(statement, s.ClassStatement):
        members = [_lower(member, resolver, errors) for member in statement.statements]
        return statement if all(new is old for new, old in zip(members, statement.statements)) \
            else dataclasses.replace(statement, statements=members)
    if (isinstance(statement, s.LetStatement) and isinstance(statement.default_value, e.LambdaExpression)
            and "tail" in statement.attributes):
        closure = statement.default_value
        body = _lower_body(statement.name, statement.line_ref, closure.parameters, closure.return_type.result,
                           closure.expression, resolver, errors)
        return statement if body is None else dataclasses.replace(
            statement, default_value=dataclasses.replace(closure, expression=body),
            attributes=_without_tail(statement.attributes))
    return statement


def _without_tail(attributes: dict[str, e.Expression]) -> dict[str, e.Expression]:
    return {k: v for k, v in attributes.items() if k != "tail"}


def _lower_body(name: str, line_ref: LineRef, parameters: s.DestructureStatement,
                result: t.TypeSpec | None, body: e.Expression, resolver: g.Resolver,
                errors: list[Error]) -> e.Expression | None:
    """The body of the `[tail]` function `name`, returning `result`, as a loop, or None with an
    error added when it is not tail-recursive. Shared by a function and by a
    let-bound lambda, the form the hoist gives a capturing nested function."""
    params = tuple(e.NamedExpression(line_ref, prm.name) for prm in parameters.targets)

    def is_self_reference(fn_expr: object) -> bool:
        # A member's reference to itself is `this.<name>`: convergence rewrites
        # every MEMBER-scoped name that way (access.py), so a `[tail]` method's
        # self-call never arrives as a bare name and would otherwise look like
        # no self-call at all — the "requires direct self-recursion" error, on a
        # function that plainly does recurse. The shape only arises for the
        # enclosing class's own member: `this` names the receiver of the method
        # being rewritten, so `this.<its own name>` is that method.
        if isinstance(fn_expr, e.NamedExpression):
            return fn_expr.name == name
        return (isinstance(fn_expr, e.DotExpression)
                and isinstance(fn_expr.base, e.NamedExpression)
                and fn_expr.base.name == "this"
                and fn_expr.name == name)

    def is_self_call(expr: object) -> bool:
        return (isinstance(expr, e.CallExpression)
                and is_self_reference(expr.function))

    # Count self-calls in the function's own body, ignoring any inside a lambda:
    # a self-call captured in a surviving closure is a normal recursive call to
    # this (now loop-based) function, not a tail call to convert. `rewrite_tail`
    # likewise never descends into lambdas, so both walkers agree — otherwise a
    # self-call in an un-inlined closure would spuriously trip the non-tail
    # error below. (Blank lambdas to a leaf, then count what remains.)
    def blank_lambdas(_r, thing):
        return e.NothingExpression(thing.line_ref) if isinstance(thing, e.LambdaExpression) else rw.UNCHANGED
    own_body = rw.resolved(body.search_and_replace(resolver, blank_lambdas), body)

    total = [0]
    def counter(_r, thing):
        if is_self_call(thing):
            total[0] += 1
        return thing
    own_body.search_and_replace(resolver, counter)

    recurred = [0]
    def to_recur(call: e.CallExpression) -> e.RecurExpression:
        # Per-recur ordinal — gives each back-edge's phi-input/exit-label names a
        # stable discriminator without a generation-time counter.
        idx = recurred[0]
        recurred[0] += 1
        arguments = tuple(entry.value for entry in call.parameter.expressions)
        return e.RecurExpression(call.line_ref, arguments, idx, result)

    def rewrite_stmt_tails(stmts: list[s.Statement]) -> list[s.Statement]:
        """Early returns in tail position. A `ret` supplies the value of the
        nearest enclosing block, so when that block is itself in tail position
        (rewrite_tail reached it), every `ret expr` inside — including inside
        `if` branches, which are scopes, not blocks — is a tail exit. Other
        statement kinds run BEFORE the block's result and are left alone."""
        out: list[s.Statement] = []
        for st in stmts:
            if isinstance(st, s.ReturnStatement):
                out.append(dataclasses.replace(st, value=rewrite_tail(st.value)))
            elif isinstance(st, s.IfStatement):
                out.append(dataclasses.replace(st,
                    true_block=rewrite_stmt_tails(st.true_block),
                    false_block=rewrite_stmt_tails(st.false_block)))
            else:
                out.append(st)
        return out

    def rewrite_tail(expr: e.Expression) -> e.Expression:
        if is_self_call(expr):
            return to_recur(expr)
        if isinstance(expr, e.BlockExpression):
            # The block's value expression is in tail position, and so is every
            # `ret` targeting this block from its statements.
            return dataclasses.replace(expr,
                statements=rewrite_stmt_tails(expr.statements),
                value=rewrite_tail(expr.value))
        if isinstance(expr, e.TernaryExpression):
            return dataclasses.replace(
                expr,
                trueResult=rewrite_tail(expr.trueResult),
                falseResult=rewrite_tail(expr.falseResult))
        if isinstance(expr, m.MatchExpression):
            return dataclasses.replace(
                expr,
                arms=[dataclasses.replace(arm, body=rewrite_tail(arm.body)) for arm in expr.arms])
        return expr  # non-tail-bearing position: a base-case value, leave it

    new_body = rewrite_tail(body)

    if total[0] == 0:
        errors.append(Error(line_ref,
            "[tail] requires direct self-recursion, but this function never calls "
            "itself directly (mutual recursion between functions is not supported)"))
        return None
    if recurred[0] != total[0]:
        errors.append(Error(line_ref,
            "[tail] function has a call to itself in a non-tail position; "
            "[tail] requires every self-call to be in tail position"))
        return None

    loop = e.LoopExpression(body.line_ref, new_body, params)
    # Wrap the loop in a block: this lowering runs before inlining / closure
    # conversion, and those passes gate on the body being a BlockExpression
    # (to find nested functions, lift captures, etc.). A bare LoopExpression
    # body would be skipped by them.
    return e.BlockExpression(body.line_ref, [], loop)
