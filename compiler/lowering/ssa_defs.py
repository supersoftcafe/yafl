"""SSA def-chain analysis over the pre-async IR — a LIBRARY, not a pass.

Pre-async, every StackVariable has at most one definition (ssa_validate enforces
it), so "what value does this local hold?" is answerable by chasing Moves.
Several pipeline stages share that question — struct-read folding, known-tag
resolution, string-append flattening — and this module is its single home.
Nothing here rewrites anything: pure queries, safe to call from any stage.
"""
from __future__ import annotations

from codegen.ir import Function
from codegen.ops import Move
from codegen.param import (
    RValue, StackVariable, StructField, NewStruct, Integer, IntegerEqualsConstant, NullPattern, String,
    Float, NullPointer, GlobalVariable, GlobalFunction, ZeroOf,
)

# A value simple enough to duplicate into each read site: pure, no evaluation
# order, no code growth beyond a name. (RuntimeInvoke and friends are excluded —
# side effects / non-trivial C expressions must stay anchored where they are.)
DUPLICABLE = (StackVariable, Integer, String, Float, NullPointer, GlobalVariable, GlobalFunction)

MAX_CHASE = 8   # def-chain depth bound (copies of copies of packs)


def single_defs(fn: Function) -> dict[str, RValue | None]:
    """Each StackVariable's sole defining source, or None for an unknowable def
    (Phi merge, call result, or — defensively — a repeated definition)."""
    defs: dict[str, RValue | None] = {}

    def define(name: str, source: RValue | None) -> None:
        defs[name] = None if name in defs else source

    for op in fn.ops:
        for written in op.get_live_vars()[1]:
            define(written.name, op.source if isinstance(op, Move) else None)
    return defs


def read_counts(fn: Function) -> dict[str, int]:
    """How many ops read each StackVariable (a def whose value is read exactly once
    can be absorbed into its sole reader). `saved_vars` count as reads — a var
    marked to persist across a call has a future reader (async lowering's
    state machine) that get_live_vars cannot see; deadstores applies the same
    rule, and dropping such a def segfaults at resumption."""
    counts: dict[str, int] = {}
    for op in fn.ops:
        reads, _ = op.get_live_vars()
        for sv in reads:
            counts[sv.name] = counts.get(sv.name, 0) + 1
        for sv in op.saved_vars:
            counts[sv.name] = counts.get(sv.name, 0) + 1
    return counts


def resolve_value(param: RValue, defs: dict[str, RValue | None],
                  depth: int = MAX_CHASE) -> RValue | None:
    """Chase `param` through StackVariable copies to its defining value, if that
    value is statically known. Returns a NewStruct/Integer/... or None."""
    if depth <= 0:
        return None
    if isinstance(param, StackVariable):
        source = defs.get(param.name)
        if source is None:
            return None
        return resolve_value(source, defs, depth - 1)
    if isinstance(param, StructField):
        base = resolve_value(param.struct, defs, depth - 1)
        if isinstance(base, NewStruct):
            for fname, fval in base.values:
                if fname == param.field:
                    return resolve_value(fval, defs, depth - 1) or fval
        return None
    if isinstance(param, (NewStruct, Integer, String, Float, NullPointer,
                          GlobalVariable, GlobalFunction)):
        return param
    return None


def static_int(param: RValue, defs: dict[str, RValue | None]) -> int | None:
    """The compile-time integer value of `param`, or None if not decidable."""
    if isinstance(param, IntegerEqualsConstant):
        v = static_int(param.value, defs)
        return None if v is None else int(v == param.const_val)
    if isinstance(param, NullPattern):
        # A conjunction: false once any test is known to fail, true once
        # every test is known to hold.
        known = [static_null(word, defs) for word, _ in param.tests]
        if any(n is not None and n != is_null for n, (_, is_null) in zip(known, param.tests)):
            return 0
        return 1 if all(n is not None for n in known) else None
    resolved = resolve_value(param, defs)
    if isinstance(resolved, Integer):
        return resolved.value
    return None


def static_null(word: RValue, defs: dict[str, RValue | None],
                depth: int = MAX_CHASE) -> bool | None:
    """Is the word `word` statically NULL (True), never NULL (False), or not
    known (None)? Never NULL is the word's type's refinement
    (Type.never_null) — asked only after the zero forms, which a value typed
    never-NULL is never built from."""
    if isinstance(word, (NullPointer, ZeroOf)):
        return True
    if word.get_type().never_null:
        return False
    if depth <= 0:
        return None
    resolved = resolve_value(word, defs, depth)
    if resolved is None or resolved is word:
        return None
    return static_null(resolved, defs, depth - 1)
