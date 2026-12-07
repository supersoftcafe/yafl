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
one another. A program whose lets already come before their readers is left
exactly as written.

WHAT A STATEMENT NEEDS. Statement u needs v ahead of it when u reads a name v
binds, unless the read needs only v's slot:
  * a deferred-init (`[lazy]`/`[future]`) v has its stub allocated at the
    scope's entry (`generate_statements`), so a read of v inside a lambda —
    or anywhere in a deferred u, whose value runs later — needs nothing yet;
    only a read that runs now (`names_read_now`) forces v;
  * a let-bound lambda reading ITSELF is its own closure's self-reference,
    resolved by closure conversion (`binds_this_lambda`), not a capture.

CYCLES. Lets that still need each other — mutually recursive lambdas, a value
that reaches itself through a lambda or a branch — cannot be put in order.
Every let on such a cycle becomes `[lazy]`, as a global on an initialisation
cycle does (eager_globals.py): its reads of the others are then deferred, and
the cycle is gone. A cycle that needs itself on every path can never produce a
value; `check()` reports each read of one (`unevaluable_let_errors`), so one
that reaches here is never read and its stubs are never forced.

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
    return [rw.resolved(stmt.search_and_replace(root, visit), stmt) for stmt in statements]


def _ordered(stmts: list[s.Statement]) -> list[s.Statement] | None:
    """One sequence in dependency order, keeping the written order wherever
    it can; None when that is the written order and nothing was promoted."""
    first = _needs(stmts)
    if first is None:
        return None
    cyclic = {int(i) for scc in strongly_connected_components([str(i) for i in range(len(stmts))], first)
              if len(scc) > 1 or scc[0] in first[scc[0]]
              for i in scc}
    if cyclic:
        stmts = [lazy for i, stmt in enumerate(stmts)
                 for lazy in (_as_lazy(stmt) if i in cyclic else [stmt])]
    needs = _needs(stmts) or {}

    order: list[int] = []
    placed: set[int] = set()

    def place(i: int) -> None:
        # Marked before its needs are walked, so a cycle could not recurse
        # forever — though once its lets are lazy there is none left.
        if i in placed:
            return
        placed.add(i)
        for need in needs[str(i)]:
            place(int(need))
        order.append(i)

    for i in range(len(stmts)):
        place(i)
    if order == list(range(len(stmts))) and not cyclic:
        return None
    return [stmts[i] for i in order]


def _needs(stmts: list[s.Statement]) -> dict[str, list[str]] | None:
    """For each statement (by index, as the SCC search takes it), the
    statements that must run ahead of it, in written order; None when the
    sequence binds nothing, so nothing can need to move."""
    binder = {let.name: i for i, stmt in enumerate(stmts) if isinstance(stmt, s.LetStatement)
              for let in stmt.flatten()}
    if not binder:
        return None

    def deferred(i: int) -> bool:
        stmt = stmts[i]
        return isinstance(stmt, s.LetStatement) and stmt.is_deferred_init()

    def self_reference(i: int) -> bool:
        stmt = stmts[i]
        return (isinstance(stmt, s.LetStatement) and not stmt.is_deferred_init()
                and isinstance(stmt.default_value, e.LambdaExpression))

    out: dict[str, list[str]] = {}
    for i, stmt in enumerate(stmts):
        now = u.names_read_now(stmt)
        needs: set[int] = set()
        for name in u.referenced_names(stmt):
            v = binder.get(name)
            if v is None or (v == i and self_reference(i)):
                continue
            if deferred(v) and (deferred(i) or name not in now):
                continue
            needs.add(v)
        out[str(i)] = [str(v) for v in sorted(needs)]
    return out


def _as_lazy(stmt: s.Statement) -> list[s.Statement]:
    """`stmt` as `[lazy]` lets, the attribute the `[lazy]` lowering acts on. A
    deferred value is one slot, so a destructure becomes a lazy let holding
    the whole tuple and a lazy let per target reading its field — each target
    a dependency of its own, forced only when read."""
    if not isinstance(stmt, s.LetStatement) or stmt.is_deferred_init():
        return [stmt]
    if not isinstance(stmt, s.DestructureStatement):
        return [dataclasses.replace(stmt, attributes={**stmt.attributes, "lazy": None})]
    lr = stmt.line_ref
    holder = s.LetStatement(lr, f"$destructure@{lr.hash6()}", stmt.imports, {"lazy": None}, (),
                            stmt.default_value, stmt.declared_type)
    fields = [dataclasses.replace(target, default_value=e.DotExpression(lr, e.NamedExpression(lr, holder.name),
                                                                        target.name, index))
              for index, target in enumerate(stmt.targets)]
    return [holder] + [lazy for field in fields for lazy in _as_lazy(field)]
