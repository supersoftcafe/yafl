"""Let order: each scope's statements are put in an order that evaluates every
let before anything reads it (#183).

YAFL does not care what order a block's lets are written in: a name resolves
across its whole scope, so `let a = b + 1` may come before `let b = …`. Code
generation, though, runs a scope's statements in sequence. This pass reorders
each statement sequence — a block's statements, an `if` branch — so that the
sequence it hands on is one that runs correctly.

THE ORDER. The written order is kept wherever it can be. A statement moves
only when a statement written before it reads it, and then only to just ahead
of the first statement that needs it (directly or through other lets). The
statements that are not lets — effects, `if`, `ret` — are never moved past
one another. A program whose lets already come before everything that needs
them is left exactly as written.

WHAT A STATEMENT NEEDS. Two things must be ahead of a statement:
  * what BUILDING it takes — its value, or its closure. That is every let it
    reads, unless the read needs only the let's slot: a deferred-init
    (`[lazy]`/`[future]`) let has its stub allocated at the scope's entry
    (`generate_statements`), so reading one inside a lambda, or from another
    deferred let's value, takes nothing yet; and a let-bound lambda reading
    ITSELF is its own closure's self-reference, resolved by closure
    conversion (`binds_this_lambda`), not a capture;
  * what RUNNING it may force. A statement whose code runs as it is reached —
    anything but a `[lazy]` let, and a `[future]` let's thunk runs at once —
    may force every deferred let it can reach through the lets it reads (a
    lambda it calls, a lazy value it forces, and what those read in turn), so
    each of those is filled in ahead of it. Filling a stub in forces nothing.

CYCLES. Lets that still need each other — mutually recursive lambdas, a value
that reaches itself through a lambda or a branch — cannot be put in order.
Every let on such a cycle becomes `[lazy]`, as a global on an initialisation
cycle does (eager_globals.py): building it then needs only the plain lets it
captures, and the cycle is gone. A destructure stays one statement here; the
`[lazy]` lowering splits it into one deferred slot per name. Promoting can
expose a statement that now forces a new lazy let, so the search repeats until
no cycle is left that a promotion could break. A cycle that needs itself on
every path can never produce a value; `check()` reports each read of one
(`unevaluable_let_errors`), so one that reaches here is never read and its
stubs are never forced.

Runs after the AST inliner, so every block it will see exists and each
capturing nested function is already a let-bound lambda, and before the
`[lazy]` lowering, which then treats a promoted let as any other.
"""
from __future__ import annotations

import dataclasses
from typing import Any

import pyast.expression as e
import pyast.resolver as g
import pyast.rewrite as rw
import pyast.statement as s
import pyast.utils as u
from langtools import strongly_connected_components


def order_lets(statements: list[s.Statement]) -> list[s.Statement]:
    """Every scope's statements in the program, in an order that evaluates
    each let before its readers."""
    def visit(_resolver: g.Resolver, thing: Any) -> Any:
        if isinstance(thing, e.BlockExpression):
            ordered = _ordered(thing.statements)
            return rw.UNCHANGED if ordered is None else dataclasses.replace(thing, statements=ordered)
        if isinstance(thing, s.IfStatement):
            true_block = _ordered(thing.true_block)
            false_block = _ordered(thing.false_block)
            if true_block is None and false_block is None:
                return rw.UNCHANGED
            return dataclasses.replace(thing,
                                       true_block=thing.true_block if true_block is None else true_block,
                                       false_block=thing.false_block if false_block is None else false_block)
        return rw.UNCHANGED

    root = g.ResolverRoot(statements)
    return [rw.resolved(statement.search_and_replace(root, visit), statement) for statement in statements]


def _ordered(statements: list[s.Statement]) -> list[s.Statement] | None:
    """One sequence in dependency order, keeping the written order wherever
    it can; None when that is the written order and nothing was promoted."""
    if not any(isinstance(stmt, s.BindingStatement) for stmt in statements):
        return None
    # Promote every let on a cycle a promotion can break, until none is left.
    promoted = False
    while True:
        needs = _needs(statements)
        edges = {str(i): [str(v) for v in vs] for i, vs in enumerate(needs)}
        cyclic = {int(i) for scc in strongly_connected_components(list(edges), edges)
                  if len(scc) > 1 or scc[0] in edges[scc[0]]
                  for i in scc if not _deferred(statements[int(i)])}
        if not cyclic:
            break
        statements = [_as_lazy(statement) if index in cyclic else statement for index, statement in enumerate(statements)]
        promoted = True

    order: list[int] = []
    placed: set[int] = set()

    def place(i: int) -> None:
        # Marked before its needs are walked: deferred lets may still need
        # each other (their stubs make that harmless), and the walk must end.
        if i in placed:
            return
        placed.add(i)
        for need in needs[i]:
            place(need)
        order.append(i)

    for i in range(len(statements)):
        place(i)
    if order == list(range(len(statements))) and not promoted:
        return None
    return [statements[i] for i in order]


def _needs(stmts: list[s.Statement]) -> list[list[int]]:
    """For each statement, by index, the statements that must be ahead of it
    — what building it takes and what running it may force — in written
    order."""
    binder = {let.name: i for i, stmt in enumerate(stmts) if isinstance(stmt, s.BindingStatement)
              for let in stmt.flatten()}
    reads = [u.referenced_names(stmt) for stmt in stmts]
    now = [u.names_read_now(stmt) for stmt in stmts]

    def building(i: int) -> set[int]:
        def self_reference() -> bool:
            stmt = stmts[i]
            return (isinstance(stmt, s.LetStatement) and not stmt.is_deferred_init()
                    and isinstance(stmt.default_value, e.LambdaExpression))

        found: set[int] = set()
        for name in reads[i]:
            v = binder.get(name)
            if v is None or (v == i and self_reference()):
                continue
            if _deferred(stmts[v]) and (_deferred(stmts[i]) or name not in now[i]):
                continue
            found.add(v)
        return found

    def running(i: int) -> set[int]:
        stmt = stmts[i]
        if _deferred(stmt) and not (isinstance(stmt, s.BindingStatement) and stmt.is_future_init()):
            return set()
        start = reads[i] if _deferred(stmt) else now[i]
        seen: set[int] = set()
        todo = [binder[n] for n in start if n in binder]
        while todo:
            v = todo.pop()
            if v not in seen:
                seen.add(v)
                todo += [binder[n] for n in reads[v] if n in binder]
        return {v for v in seen if v != i and _deferred(stmts[v])}

    return [sorted(building(i) | running(i)) for i in range(len(stmts))]


def _deferred(statement: s.Statement) -> bool:
    return isinstance(statement, s.BindingStatement) and statement.is_deferred_init()


def _as_lazy(statement: s.Statement) -> s.Statement:
    """The statement marked `[lazy]`, the attribute the `[lazy]` lowering acts
    on (a destructure is split there into one deferred slot per name)."""
    if not isinstance(statement, s.BindingStatement) or statement.is_deferred_init():
        return statement
    return dataclasses.replace(statement, attributes={**statement.attributes, "lazy": None})
