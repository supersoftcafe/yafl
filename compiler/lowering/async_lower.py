from __future__ import annotations

# Async lowering: convert each function that has may-suspend calls into several C
# functions. A call through a function value proven sync (FunctionPointer.sync,
# lowering/sync_inference.py) is a plain call and no suspension point.
#   1. Hot path  – original name, runs fully inline if all calls are sync.
#      Where it wants the result of a may-suspend call, one test: is it a task?
#      Nothing else about suspending is in the function's way, so a call that
#      does not suspend costs what it would if it could not.
#   2. Ways out  – foo$suspend$N, one for each such place, which the hot path
#      ends by calling when the task is still running. It saves the locals that
#      live on to a FRAME, a heap object that is also the task the caller
#      awaits, suspends that on the running task with foo$async as the way back
#      in, and returns it tagged. How the runtime links and resumes frames is
#      told in yafllib/yafl.h.
#   3. State machine  – named foo$async, signature void(object_t* $state,
#      object_t* $completed_task).  Dispatches on $state->idx to extract the
#      completed call's result and resume execution.  Each further async call
#      updates $state->idx, re-registers the same foo$async callback, and
#      returns void.  When execution completes it writes the result into the
#      frame and jumps to task_finish, which goes on with whoever awaits it.

import dataclasses
from dataclasses import dataclass
from itertools import chain
from typing import Iterable
from functools import reduce

import langtools
from lowering.task_abi import (
    TASK_FIELDS, wrap_return_type, wrap_value, unwrap_value, is_unit,
    is_task_param, pending_task_of,
    task_subtype_name, make_task_foreign_object, make_task_subtype_object,
)
from codegen.application_files import ApplicationFile, added_to_program, each_file, program_application
from codegen.gen import Application
from codegen.ops import Operation, Call, Return, ReturnVoid, Move, Label, JumpIf, AssertNotTask, Jump, NewObject, SwitchJump, Abort, Phi, Await
from codegen.ir import Function, Object
from codegen.typedecl import (
    FunctionPointer, Void, Struct, ImmediateStruct, DataPointer, Int, Type, Array,
    TaskWrapper,
)
from codegen.param import (
    ObjectField, StackVariable, LValue, GlobalVariable, NewStruct, GlobalFunction, Integer,
    RValue, StructField, NullPointer, RuntimeInvoke, TagTask, IntegerEqualsConstant, ZeroOf,
)


# ─────────────────────────────────────────────────────────────────────────────
# BasicBlock: same data structure as before (liveness analysis unchanged)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class BasicBlock:
    name: str          # label name placed right after the block's terminal call
    ops: list[Operation]      # all ops including the terminal call, then Label(name)
    live: dict[StackVariable, LValue]  # vars that must be saved before the terminal call
    result: LValue | None         # register that receives the call result


# ─────────────────────────────────────────────────────────────────────────────
# Standard params in the state-machine function
# ─────────────────────────────────────────────────────────────────────────────

__state_param_var     = StackVariable(DataPointer(), "$state")
__completed_param_var = StackVariable(DataPointer(), "$completed_task")

__sv_state      = StackVariable(DataPointer(), "$sv_state")
__sv_discard    = StackVariable(DataPointer(), "$sv_discard")


# ─────────────────────────────────────────────────────────────────────────────
# Return conversion helpers
#
# A Return / ReturnVoid op semantically means "the function exits here with
# this value." It can appear at the end of the function (the natural place)
# OR anywhere else in the op stream — early exits introduced by branch
# threading, by future optimisations, or by source-level early-return syntax
# once that exists. Both the hot-path and state-machine emitters must handle
# Returns uniformly wherever they appear, otherwise a mid-function Return
# leaks through as a `return value;` inside a function that's been declared
# void (state machine) or whose return type has been wrapped (hot path).
# ─────────────────────────────────────────────────────────────────────────────


# The runtime's `task_finish` has a state machine's own signature, so ending with
# a tail call to it, and its going on with a tail call to the state machine that
# awaits this one, uses no stack however long the chain.
__FINISH = "task_finish"
__finish = Call(GlobalFunction(__FINISH, c_symbol=__FINISH, impure=True),
                NewStruct((("self", __state_param_var),)), musttail=True, impure=True)


__finish_function = Function(
    name=__FINISH,
    params=Struct((("this", DataPointer()), ("self", DataPointer()))),
    result=Void(),
    stack_vars=Struct(()),
    ops=(),
    comment=__FINISH,
    foreign_symbol=__FINISH,
)


def __convert_returns_for_state_machine(
        ops: Iterable[Operation],
        fn_result: Type,
        task_subtype_name: str | None) -> list[Operation]:
    """Convert each Return / ReturnVoid in `ops` to a jump to `task_finish`.

    For non-void Returns: first store the value into the frame's result field,
    which is where its task class has it. Non-Return ops pass through unchanged.
    """
    out: list[Operation] = []
    for op in ops:
        if isinstance(op, (Return, ReturnVoid)):
            if isinstance(op, Return) and task_subtype_name is not None and not isinstance(fn_result, Void):
                out.append(Move(
                    ObjectField(fn_result, __state_param_var, task_subtype_name, "result", None),
                    op.value))
            out.append(__finish)
        else:
            out.append(op)
    return out


def __convert_returns_for_hot_path(
        ops: Iterable[Operation],
        fn_result: Type) -> list[Operation]:
    """Bring each Return's value into the function's task-carrying return
    shape (`wrap_value`), and each musttail Call's result_type into line
    with it so the emitted C cast `((wrapped_t(*)(…))callee)(…)` agrees with
    the surrounding `return` statement's type.

    A no-op when the return type carries the task signal in-band.
    """
    wrapped_result = wrap_return_type(fn_result)
    if wrapped_result == fn_result:
        return list(ops)
    out: list[Operation] = []
    for op in ops:
        if isinstance(op, Return):
            out.append(Return(wrap_value(op.value, wrapped_result)))
        elif isinstance(op, Call) and op.musttail:
            out.append(dataclasses.replace(op, result_type=wrapped_result))
        else:
            out.append(op)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Per-pattern emit helpers
#
# Each one returns a tuple of Ops for the caller to extend(...) into its own
# op list.  These patterns appear in both the hot path and the state machine
# with only minor variations (which scratch vars, which fn$async target);
# parameterising the helpers keeps the two emission sites in lockstep.
# ─────────────────────────────────────────────────────────────────────────────

def __suspend(frame: StackVariable, state_name: str, site: int, task: RValue, fn_name: str) -> list[Operation]:
    """The frame's locals are saved: note in it where the function is, and suspend
    it until `task` completes."""
    return [
        Move(ObjectField(Int(32), frame, state_name, "idx", None), Integer(site + 1, 32)),   # never 0, a frame not yet used
        Move(__sv_discard,
             RuntimeInvoke("task_suspend",
                    NewStruct((("task", task), ("cb", GlobalFunction(f"{fn_name}$async", frame)))),
                    DataPointer()),
             keep=True)]


def __release(task: RValue) -> Operation:
    """The result of `task` has been read for the last time: its frame can be
    used again."""
    return Move(__sv_discard, RuntimeInvoke("task_release", NewStruct((("task", task),)), DataPointer()), keep=True)


def __copies(ops: Iterable[Operation]) -> dict[str, str]:
    """name -> a representative of the locals that whole-value copies connect it
    to: two that differ never hold the same pending result."""
    parent: dict[str, str] = {}

    def find(name: str) -> str:
        while parent.setdefault(name, name) != name:
            name = parent[name]
        return name

    for op in ops:
        if isinstance(op, Move) and isinstance(op.target, StackVariable) and isinstance(op.source, StackVariable):
            parent[find(op.target.name)] = find(op.source.name)
    return {name: find(name) for name in parent}


def __awaited_for_the_last_time(op: Await, live: Iterable[StackVariable], copies: dict[str, str]) -> bool:
    """Neither the pending value `op` awaits nor a copy of it is live after."""
    if not isinstance(op.source, StackVariable):
        return False
    name = copies.get(op.source.name, op.source.name)
    return all(copies.get(v.name, v.name) != name for v in live)


def __announced(blocks: list[BasicBlock]) -> list[list[Operation]]:
    """Each block's ops, with an announcement after every deferred call that
    other work follows before its await: the runtime starts what a chain of
    suspended calls awaits only once the whole chain has suspended, and that
    must not wait for the work (yafl.h, ANNOUNCING). Reading other pending
    results is not work: each either suspends or costs nothing."""
    flat = [op for bb in blocks for op in bb.ops]
    label_at = {op.name: k for k, op in enumerate(flat) if isinstance(op, Label)}

    def works_first(k: int) -> bool:
        names = {flat[k].register.name}   # the pending result, and copies of it
        k += 1
        followed: set[str] = set()
        while k < len(flat):
            op = flat[k]
            k += 1
            if isinstance(op, Move):
                if (isinstance(op.target, StackVariable) and isinstance(op.source, StackVariable)
                        and op.source.name in names):
                    names.add(op.target.name)
            elif isinstance(op, Await):
                if isinstance(op.source, StackVariable) and op.source.name in names:
                    return False
            elif isinstance(op, Jump) and op.name not in followed:
                followed.add(op.name)
                k = label_at[op.name]
            elif isinstance(op, (Return, ReturnVoid)):
                return False
            elif not isinstance(op, Label):
                return True
        return True

    out: list[list[Operation]] = []
    k = 0
    for bb in blocks:
        ops: list[Operation] = []
        for op in bb.ops:
            ops.append(op)
            if isinstance(op, Call) and op.deferred and works_first(k):
                ops.append(Move(__sv_discard, RuntimeInvoke("TASK_ANNOUNCE", NewStruct((
                    ("is_task", is_task_param(op.register, op.register.get_type())),)), DataPointer()), keep=True))
            k += 1
        out.append(ops)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Tail-call detection (unchanged from the old Task pass)
# ─────────────────────────────────────────────────────────────────────────────

def __discover_tail_calls(fn: Function) -> Function:
    """Mark Calls in literal tail position as `musttail`.

    A Call qualifies when it is immediately followed by a Return whose value
    is the Call's result register, AND the Call's result type matches
    fn.result. The match is on the *unwrapped* type (this pass runs before
    wrap_return_type is applied) — once both sides go through the same
    wrapping in lowering, they will still match at the C level.

    For void functions: a void Call followed by ReturnVoid also qualifies.

    Effect downstream:
      * `__create_basic_blocks` partitions on non-musttail Calls only, so
        musttail Calls do NOT split a basic block — a function whose only
        non-trivial calls are tail-calls becomes a single block, taking the
        simple-wrapper path with no state machine generated.
      * Codegen emits `return foo(...)` for musttail Calls, which clang TCOs
        even at -O0. Without this, every recursion accumulates a real C
        stack frame (the IS_TASK check inserted after the call breaks the
        literal tail position the C compiler would otherwise see).

    Applies to both sync and async functions. Sync functions don't generate
    a state machine, so the removed Return + musttail Call is safe everywhere
    downstream. Async functions get the musttail preserved on the hot path
    (clang TCOs `return foo(...)`); the state machine separately re-expands
    musttail back to Call+Return via `__unroll_musttail_for_state_machine`
    so its terminal-Return → task_finish sequence still fires.
    """
    ops = list(fn.ops)
    if len(ops) < 2:
        return fn

    new_ops: list[Operation] = []
    i = 0
    n = len(ops)
    while i < n:
        op = ops[i]
        nxt = ops[i + 1] if i + 1 < n else None

        # Pattern 1 — non-void tail call: Call(register=R) ; Return(R)
        # where R's type matches fn.result.
        if (isinstance(op, Call)
                and not op.musttail
                and op.register is not None
                and isinstance(nxt, Return)
                and isinstance(nxt.value, StackVariable)
                and nxt.value.name == op.register.name
                and op.register.get_type() == fn.result):
            result_type = op.register.get_type()
            new_ops.append(dataclasses.replace(
                op, musttail=True, register=None, result_type=result_type))
            i += 2
            continue

        # Pattern 2 — void tail call: Call(register=None, result_type=Void) ; ReturnVoid
        if (isinstance(op, Call)
                and not op.musttail
                and op.register is None
                and (op.result_type is None or isinstance(op.result_type, Void))
                and isinstance(nxt, ReturnVoid)
                and isinstance(fn.result, Void)):
            new_ops.append(dataclasses.replace(op, musttail=True))
            i += 2
            continue

        new_ops.append(op)
        i += 1

    return dataclasses.replace(fn, ops=tuple(new_ops))


# ─────────────────────────────────────────────────────────────────────────────
# Liveness analysis (unchanged)
# ─────────────────────────────────────────────────────────────────────────────

def __calculate_saved_vars(fn: Function) -> Function:
    ops0 = fn.ops
    n = len(ops0)
    labels = {op.name: index for index, op in enumerate(ops0) if isinstance(op, Label)}

    # Enclosing block label for each op (nearest preceding Label), so a Phi
    # source can be attributed to the specific predecessor edge it arrives on.
    block_label: list[str | None] = [None] * n
    cur: str | None = None
    for i, op in enumerate(ops0):
        if isinstance(op, Label):
            cur = op.name
        block_label[i] = cur

    def reads_writes(op: Operation) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        # A Phi reads nothing *unconditionally* — each source is consumed only
        # on the edge from its labelled predecessor (added per-edge in
        # `edge_in`). Treating Phi sources as plain reads would make a loop
        # head's entry-edge value (e.g. an incoming param) appear live on the
        # back-edge too, forcing it to be saved across a suspension where it no
        # longer exists. The Phi writes its target.
        if isinstance(op, Phi):
            w = frozenset({op.target}) if isinstance(op.target, StackVariable) else frozenset()
            return frozenset(), w
        return op.get_live_vars()

    # reads/writes depend only on op STRUCTURE, which never changes across
    # passes (only saved_vars does) — computed once, not per generation.
    rw_cache = [reads_writes(op) for op in ops0]

    def do_a_pass(ops: tuple[Operation, ...]) -> tuple[Operation, ...]:
        # Liveness is a BACKWARD analysis, so the sweep runs backward and reads
        # successors out of the generation being built (`cur`). A forward sweep
        # read them from the PREVIOUS generation, which moves information
        # backward exactly one op per pass — P grew linearly with function
        # length and the fixpoint cost O(ops^2) op-visits (measured: an 82-op
        # function took 46 passes). Reading the freshest available value is
        # ordinary chaotic iteration: same monotone transfer functions, so the
        # same least fixed point, reached in a couple of passes.
        cur = list(ops)

        def saved_set_at(index: int) -> frozenset[StackVariable]:
            return rw_cache[index][0] | cur[index].saved_vars

        def phi_sources_into(target_index: int, pred: str | None) -> frozenset[StackVariable]:
            srcs: frozenset[StackVariable] = frozenset()
            j = target_index + 1
            while j < n and isinstance(cur[j], Phi):
                for lbl, v in cur[j].sources:
                    if lbl == pred:
                        srcs = srcs | v.get_live_vars()
                j += 1
            return srcs

        def edge_in(from_index: int, target_index: int) -> frozenset[StackVariable]:
            return saved_set_at(target_index) | phi_sources_into(target_index, block_label[from_index])

        def calc(index: int) -> Operation:
            op = cur[index]
            # A Jump's successor is its label WHEREVER the op sits — testing
            # last-op first severed the back edge of a loop whose back-edge
            # Jump was the function's final op (the array-ctor fill inlined
            # into a tail position), so nothing loop-carried was saved
            # across a park inside that loop.
            if isinstance(op, Jump):
                ss1 = edge_in(index, labels[op.name]) if op.name in labels else frozenset()
            elif index >= n - 1:
                ss1 = frozenset()
            else:
                ss1 = edge_in(index, index + 1)
            ss2 = (edge_in(index, labels[op.label])
                   if isinstance(op, JumpIf) and op.label in labels else frozenset())
            saved_vars = (ss1 | ss2) - rw_cache[index][1]
            return dataclasses.replace(op, saved_vars=saved_vars)

        for index in range(len(ops) - 1, -1, -1):
            cur[index] = calc(index)
        return tuple(cur)

    def iterate(ops: tuple[Operation, ...]) -> tuple[Operation, ...]:
        # A LOOP, not recursion: the recursive form pinned every generation
        # of the full op tuple (fresh Operation + frozenset per instruction, per
        # pass) on the Python stack until convergence — O(ops x passes) live
        # memory, an 11GB+ MemoryError on -O3's inlined functions. The loop
        # frees each generation as the next lands; results are identical.
        while True:
            new_ops = do_a_pass(ops)
            if ops == new_ops:
                return ops
            ops = new_ops

    return dataclasses.replace(fn, ops=iterate(fn.ops))


# ── Heap-frame layout ─────────────────────────────────────────────────────────
# A heap state frame keeps every local that is *strictly* an object pointer
# (`object_t*`, i.e. a bare DataPointer root variable) in a trailing `object_t*`
# array, scanned by the GC via the array machinery — so the count is unbounded.
# Every other frame local (primitives, and compound types like `fun_t` or
# unboxed unions/tuples whose pointers are *members*) becomes an inline field.
#
# To keep the inline pointer count — and so the 64-bit `object_pointer_locations`
# mask — small, inline locals SHARE storage: two locals of the same type whose
# live ranges never overlap occupy one slot (a plain shared field; identical type
# means no C union is needed). A standard interference graph (built from the
# liveness already computed for the state machine, plus the hot-path save sets)
# drives a greedy colouring; each colour is one slot. The save step writes only
# the locals live at each suspension (see __create_hot_path_func), so a shared
# slot only ever receives its one live occupant.

@dataclass(frozen=True)
class FrameLayout:
    ptr_slots:    dict[str, int]                  # strict object_t* local → array index
    inline_slots: dict[str, str]                  # other frame local → shared field name
    slot_fields:  tuple[tuple[str, Type], ...]    # the distinct inline slot fields
    n_array:      int                             # trailing array length
    # Structs whose every leaf is a strict pointer live DECOMPOSED in the
    # trailing array (base index; one element per leaf): the array is length-
    # scanned by the GC, so these need no object_pointer_locations bits —
    # the mask is a single word and a big fused frame's inline slots can
    # exceed it. Only mixed structs (raw ints alongside pointers) stay inline.
    decomposed:   dict[str, int] = dataclasses.field(default_factory=dict)


def __frame_field_types(basic_blocks: list[BasicBlock]) -> dict[str, Type]:
    """Collect every local that some suspension saves, name → type, in
    first-seen order."""
    fields: dict[str, Type] = {}
    for bb in basic_blocks[:-1]:
        # bb.live is a frozenset; iterate it in a fixed order (SSA names are
        # unique, so name order is total) or the field-collection order — and
        # everything downstream that numbers slots and anonymous structs from
        # it — becomes hash-seed dependent, making codegen non-reproducible.
        for var in sorted(bb.live, key=lambda v: v.name):
            fields[var.name] = var.get_type()
    return fields


def __op_writes(op: Operation) -> frozenset[StackVariable]:
    # Mirror __calculate_saved_vars' Phi handling: a Phi defines its target only.
    if isinstance(op, Phi):
        return frozenset({op.target}) if isinstance(op.target, StackVariable) else frozenset()
    return op.get_live_vars()[1]


def __op_reads(op: Operation) -> frozenset[StackVariable]:
    # Mirror __calculate_saved_vars' Phi handling: a Phi reads nothing
    # unconditionally (each source is consumed only on its predecessor edge).
    if isinstance(op, Phi):
        return frozenset()
    return op.get_live_vars()[0]


def __build_interference(op_sequences: list[tuple[Operation, ...]],
                         frame_names: frozenset[str]) -> dict[str, set[str]]:
    """Two frame locals interfere if they are ever simultaneously live, computed
    over EVERY given op sequence (both the state-machine view and the hot-path
    view — a value can live differently in each, and the shared slot layout must
    be safe for both).

    Each op carries its `saved_vars` (live-out) from __calculate_saved_vars. A
    pair is simultaneously live when:
      * both are in the same live-out set; or
      * one is defined while the other is live-out (def vs live-out); or
      * both are live *into* the same op — its operands (reads) plus any survivor
        not (re)defined there. This catches operands that both die at the op —
        e.g. the two arguments of `concat(left, right)` — which never share a
        live-out set yet are simultaneously live.
    A value read at an op does NOT interfere with the value the op defines: the
    reads are consumed before the result is written (`slot = f(slot)` is safe),
    which is exactly what makes `x = f(x)` coalescing sound.
    """
    graph: dict[str, set[str]] = {n: set() for n in frame_names}

    def link(a: str, b: str) -> None:
        if a != b and a in graph and b in graph:
            graph[a].add(b)
            graph[b].add(a)

    def link_all_pairs(names: list[str], prev: set[str]) -> None:
        """Every pair in `names`, given that every pair in `prev` is already
        linked: a pair of two names both in `prev` is, so only the names new
        since `prev` need linking — against the whole set. Neighbouring ops'
        live sets are nearly equal, so this is O(new·L), not O(L²), per op,
        and the edge set is exactly the all-pairs one."""
        for a in names:
            if a not in prev:
                for b in names:
                    link(a, b)

    for ops in op_sequences:
        prev_out: set[str] = set()
        prev_in: set[str] = set()
        for op in ops:
            live_out = [v.name for v in op.saved_vars if v.name in graph]
            writes = {w.name for w in __op_writes(op)}
            link_all_pairs(live_out, prev_out)
            for w in writes:
                if w in graph:
                    for n in live_out:
                        link(w, n)
            live_in = [v.name for v in __op_reads(op) if v.name in graph]
            live_in += [n for n in live_out if n not in writes]
            link_all_pairs(live_in, prev_in)
            prev_out, prev_in = set(live_out), set(live_in)
    return graph


def __colour(names: list[str], graph: dict[str, set[str]]) -> dict[str, int]:
    """Greedy interference colouring: non-overlapping same-typed frame locals
    share a slot, shrinking the heap state frame (and its GC-scanned pointer
    array)."""
    colour: dict[str, int] = {}
    for name in names:
        used = {colour[n] for n in graph.get(name, ()) if n in colour}
        c = 0
        while c in used:
            c += 1
        colour[name] = c
    return colour


def __compute_frame_layout(sm_basic_blocks: list[BasicBlock],
                           hot_basic_blocks: list[BasicBlock],
                           liveness_ops: tuple[Operation, ...]) -> FrameLayout:
    field_types = __frame_field_types(sm_basic_blocks)
    frame_names = frozenset(field_types)

    # Build interference over BOTH the state-machine view (authoritative layout)
    # and the hot-path view (the ops actually executed when no suspension occurs):
    # a coalesced slot must be safe under both. The hot blocks' ops carry their
    # own `saved_vars`, so per-op live-in/out interference covers the hot path
    # too — including operands that both die at one op (e.g. `concat(left,right)`)
    # which a per-suspension save set alone would miss.
    hot_ops = tuple(op for bb in hot_basic_blocks for op in bb.ops)
    graph = __build_interference([liveness_ops, hot_ops], frame_names)

    # Coalesce FIRST, over every frame local: group by exact type and greedily
    # colour each type-class against the interference graph, so non-overlapping
    # same-typed locals share one slot. THEN route slots by type — a slot whose
    # type is strictly object_t* goes to the GC-scanned trailing array (so even
    # the pointer roots are coalesced, shrinking the array to the peak live
    # count); every other slot is an inline field.
    by_type: dict[Type, list[str]] = {}
    for name, typ in field_types.items():
        by_type.setdefault(typ, []).append(name)

    ptr_slots: dict[str, int] = {}
    inline_slots: dict[str, str] = {}
    slot_fields: list[tuple[str, Type]] = []
    decomposed: dict[str, int] = {}
    n_array = 0
    for type_index, (typ, names) in enumerate(by_type.items()):
        colour = __colour(names, graph)
        leaves = __ptr_leaves(typ)
        if isinstance(typ, DataPointer):
            base = n_array
            for name in names:
                ptr_slots[name] = base + colour[name]
            n_array += len(set(colour.values()))
        elif leaves is not None:
            # All-pointer struct: decomposed into the maskless trailing array
            # (see FrameLayout.decomposed), coalesced like any other slot.
            width = len(leaves)
            colour_base = {c: n_array + i * width
                           for i, c in enumerate(sorted(set(colour.values())))}
            for name in names:
                decomposed[name] = colour_base[colour[name]]
            n_array += width * len(colour_base)
        else:
            for c in sorted(set(colour.values())):
                slot_fields.append((f"$slot${type_index}${c}", typ))
            for name in names:
                inline_slots[name] = f"$slot${type_index}${colour[name]}"

    return FrameLayout(ptr_slots, inline_slots, tuple(slot_fields), n_array,
                       decomposed)


def __ptr_leaves(typ: Type) -> list[tuple[str, ...]] | None:
    """Leaf field paths when every leaf of `typ` is a strict pointer; None
    otherwise (or when it isn't a struct at all)."""
    if not isinstance(typ, Struct):
        return None
    out: list[tuple[str, ...]] = []
    for fname, ftype in typ.fields:
        if isinstance(ftype, DataPointer):
            out.append((fname,))
        elif isinstance(ftype, Struct):
            inner = __ptr_leaves(ftype)
            if inner is None:
                return None
            out.extend((fname,) + path for path in inner)
        else:
            return None
    return out if out else None


def __array_elem(state_param: RValue, state_name: str, index: int) -> ObjectField:
    return ObjectField(DataPointer(), state_param, state_name, "array",
                       Integer(index, 32))


def __store_var(var: StackVariable, state_param: RValue, state_name: str,
                layout: FrameLayout) -> list[Operation]:
    """local → state; a decomposed struct stores one leaf per array element."""
    if var.name in layout.decomposed:
        base = layout.decomposed[var.name]
        paths = __ptr_leaves(var.get_type())
        ops: list[Operation] = []
        for i, path in enumerate(paths):
            src: RValue = var
            for f in path:
                src = StructField(src, f)
            ops.append(Move(__array_elem(state_param, state_name, base + i), src))
        return ops
    return [Move(__state_field(var.name, var.get_type(), state_param,
                               state_name, layout), var)]


def __load_var(var: StackVariable, state_param: RValue, state_name: str,
               layout: FrameLayout) -> list[Operation]:
    """state → local; a decomposed struct is rebuilt from its array elements."""
    if var.name in layout.decomposed:
        base = layout.decomposed[var.name]
        typ = var.get_type()

        def build(t: Struct, idx: list[int]) -> RValue:
            values = []
            for fname, ftype in t.fields:
                if isinstance(ftype, Struct):
                    values.append((fname, build(ftype, idx)))
                else:
                    values.append((fname, __array_elem(state_param, state_name,
                                                       base + idx[0])))
                    idx[0] += 1
            return NewStruct(tuple(values))

        return [Move(var, build(typ, [0]))]
    return [Move(var, __state_field(var.name, var.get_type(), state_param,
                                    state_name, layout))]


def __state_field(name: str, typ: Type, state_param: RValue,
                  state_name: str, layout: FrameLayout) -> ObjectField:
    """Reference to a frame local: a slot in the trailing pointer array when the
    local is strictly `object_t*`, its shared inline slot when it is a coalesced
    inline local, otherwise a plain named field."""
    if name in layout.ptr_slots:
        return ObjectField(DataPointer(), state_param, state_name, "array",
                           Integer(layout.ptr_slots[name], 32))
    if name in layout.inline_slots:
        return ObjectField(typ, state_param, state_name, layout.inline_slots[name], None)
    return ObjectField(typ, state_param, state_name, name, None)


def __expand_sync_call(op: Call, wrap_name: str) -> tuple[list[Operation], list[tuple[str, Type]]]:
    """A call proven sync is a plain call: no block split, no test. It
    keeps the uniform task-carrying return ABI — its callee may also be
    reached from a may-suspend site — so a primitive result is received in
    its wrapped shape (`wrap_name`) and unwrapped, and every result passes
    a debug-build AssertNotTask. Returns the ops and any locals they add."""
    if op.register is not None:
        result_type = op.register.get_type()
    elif op.result_type is not None and not isinstance(op.result_type, Void):
        result_type = op.result_type
    else:
        return [op], []     # void: nothing comes back to check
    wrapped = wrap_return_type(result_type)
    if op.register is not None and wrapped is result_type:
        return [op, AssertNotTask(is_task_param(op.register, wrapped))], []
    received = StackVariable(wrapped, wrap_name)
    ops: list[Operation] = [dataclasses.replace(op, register=received),
                     AssertNotTask(is_task_param(received, wrapped))]
    if op.register is not None:
        ops.append(Move(op.register, unwrap_value(received, result_type)))
    return ops, [(wrap_name, wrapped)]


def __expand_sync_calls(fn: Function) -> Function:
    """Expand every non-tail sync Call (`__expand_sync_call`). Runs after
    tail discovery, so a sync call in tail position stays a musttail that
    passes its callee's result straight through."""
    new_ops: list[Operation] = []
    new_vars: list[tuple[str, Type]] = []
    for index, op in enumerate(fn.ops):
        if isinstance(op, Call) and not op.musttail and op.is_sync:
            wrap_name = f"$syncwrap${op.register.name}" if isinstance(op.register, StackVariable) \
                else f"$syncwrap${index}"
            ops, added = __expand_sync_call(op, wrap_name)
            new_ops.extend(ops)
            new_vars.extend(added)
        else:
            new_ops.append(op)
    if len(new_ops) == len(fn.ops):
        return fn
    return dataclasses.replace(fn, ops=tuple(new_ops),
                               stack_vars=fn.stack_vars + Struct(tuple(new_vars)))


# ─────────────────────────────────────────────────────────────────────────────
# Deferred awaits (lowering/defer_awaits.py places them)
#
# An `Await` realises a deferred call's result where it is used: it parks only
# on a task still running; a completed one is read in place, so every later
# use is a test. A `returned` Await is for a Return of the whole value: the hot
# path hands the pending value to the caller as it stands.
# ─────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Site:
    """Where a function may suspend: after a call, or at the await of an earlier
    one. `pending` is the result as the callee returned it, a value or a task."""
    number: int                      # from 0
    pending: StackVariable
    pending_type: Type
    result: StackVariable | None     # takes the value; None when nobody reads it
    result_type: Type
    last: bool                       # nothing awaits the task after this


def __site(number: int, bb: BasicBlock, copies: dict[str, str]) -> Site | None:
    """The site that ends `bb`; None after a call that returns nothing, which is
    never a task."""
    op = bb.ops[-1]
    if isinstance(op, Await):
        return Site(number, op.source, op.source.get_type(), op.register, op.register.get_type(),
                    __awaited_for_the_last_time(op, bb.live, copies))
    result_type = op.register.get_type() if op.register is not None else op.result_type
    if result_type is None:
        return None
    pending_type = wrap_return_type(result_type)
    return Site(number, StackVariable(pending_type, f"$wrap${number}"), pending_type,
                op.register, result_type, True)


def __take_result(site: Site, park: Iterable[Operation]) -> tuple[list[Operation], list[Operation]]:
    """In line, a test and the value as returned. Out of the way, for a task: its
    value if it has completed, else `park`. Both go on at `$resume$N`, as does a
    suspended function when it comes back."""
    task = pending_task_of(site.pending, site.pending_type)
    wait, parked, resume = f"$wait${site.number}", f"$park${site.number}", f"$resume${site.number}"
    inline: list[Operation] = [JumpIf(wait, RuntimeInvoke(
        "UNLIKELY", NewStruct((("x", is_task_param(site.pending, site.pending_type)),)), Int(32)))]
    aside: list[Operation] = [Label(wait), JumpIf(parked, RuntimeInvoke(
        "TASK_RUNNING", NewStruct((("task", task),)), Int(32)))]
    if site.result is not None:
        inline.append(Move(site.result, unwrap_value(site.pending, site.result_type)))
        aside.append(Move(site.result, __extract_from_task(
            task, site.result_type, __task_subtype_name(site.result_type))))
    if site.last:
        aside.append(__release(task))
    inline.append(Label(resume))
    aside.extend([Jump(resume), Label(parked), *park])
    return inline, aside


def __return_unparked(fn: Function) -> Function:
    """When a function's only suspension points are `returned` Awaits it never
    parks: each such Await, with the projection and Return that follow it,
    becomes the Return of the pending value itself, and the function needs
    no state machine."""
    if not any(isinstance(op, Await) and op.returned for op in fn.ops):
        return fn
    if any((isinstance(op, Call) and op.may_suspend) or (isinstance(op, Await) and not op.returned)
           for op in fn.ops):
        return fn
    new_ops: list[Operation] = []
    skipping = False
    for op in fn.ops:
        if skipping:
            skipping = not isinstance(op, Return)
        elif isinstance(op, Await):
            new_ops.append(Return(op.source))
            skipping = True
        else:
            new_ops.append(op)
    return dataclasses.replace(fn, ops=tuple(new_ops))


def __unroll_musttail_for_state_machine(fn: Function) -> Function:
    """Re-expand `Call(musttail=True)` back into `Call(register=tmp) + Return(tmp)`
    (or `Call + ReturnVoid` for void calls) so the state-machine code generation
    can finish the frame via its existing terminal-Return handling.

    The hot path keeps the original musttail Call so its C codegen emits
    `return foo(...)` and clang TCOs it. Only the state-machine path needs
    the re-expansion: after a suspension+resume, control re-enters via the
    dispatch — there is no tail position from C's perspective — so the call
    must be a regular non-tail call whose result the frame takes.

    The fresh temp becomes a basic-block result, which the state machine
    declares — unless the call is sync, when it is expanded in place
    (`__expand_sync_call`) and never splits a block.
    """
    new_ops: list[Operation] = []
    new_vars: list[tuple[str, Type]] = []
    counter = 0
    for op in fn.ops:
        if isinstance(op, Call) and op.musttail:
            counter += 1
            if op.result_type is None or isinstance(op.result_type, Void):
                new_ops.append(dataclasses.replace(op, musttail=False))
                new_ops.append(ReturnVoid())
            else:
                tmp = StackVariable(op.result_type, f"$musttail$ret${counter}")
                call = dataclasses.replace(op, musttail=False, register=tmp)
                if call.is_sync:
                    # Not a block boundary, so no block result declares
                    # `tmp` — declare it (and any wrap local) here.
                    ops, added = __expand_sync_call(call, f"$syncwrap${tmp.name}")
                    new_ops.extend(ops)
                    new_vars.extend([(tmp.name, tmp.type)] + added)
                else:
                    new_ops.append(call)
                new_ops.append(Return(tmp))
        else:
            new_ops.append(op)
    return dataclasses.replace(fn, ops=tuple(new_ops),
                               stack_vars=fn.stack_vars + Struct(tuple(new_vars)))


def __create_basic_blocks(fn: Function, state_name: str) -> list[BasicBlock]:
    liveness_fn = __calculate_saved_vars(fn)
    partitions = langtools.partition(liveness_fn.ops,
                                     lambda op: (isinstance(op, Call) and op.may_suspend)
                                                 or isinstance(op, Await))

    def make_block(index: int, ops: list[Operation]) -> BasicBlock:
        name = f"cont${index}"
        last_op = ops[-1]
        result = last_op.register if isinstance(last_op, (Call, Await)) else None
        augmented = ops
        return BasicBlock(name, augmented, last_op.saved_vars, result)

    return [make_block(i, ops) for i, ops in enumerate(partitions)]


# ─────────────────────────────────────────────────────────────────────────────
# Return-type helpers
# ─────────────────────────────────────────────────────────────────────────────

# `task_subtype_name` moved to `task_abi` so other passes (notably
# `lazy_thunks`) can share the canonical naming and avoid casting one
# task subtype to a different one with merely-matching layout.
__task_subtype_name = task_subtype_name


def __extract_from_task(completed_task: RValue, callee_result_type: Type,
                        task_subtype_name: str | None) -> RValue:
    """Read the result from a completed task object."""
    if is_unit(callee_result_type):
        return ZeroOf(callee_result_type)
    if task_subtype_name is None or isinstance(callee_result_type, Void):
        return NullPointer()
    return ObjectField(callee_result_type, completed_task, task_subtype_name, "result", None)


def __zero_val(t: Type) -> RValue:
    """Explicit zero/null initialiser for a field (never rely on object_create zero-fill)."""
    if isinstance(t, DataPointer):
        return NullPointer()
    if isinstance(t, Int):
        return Integer(0, t.precision)
    return ZeroOf(t)


# ─────────────────────────────────────────────────────────────────────────────
# State object generation
# ─────────────────────────────────────────────────────────────────────────────

def __create_state_object(fn: Function, state_name: str,
                           layout: FrameLayout) -> Object:
    """Object that stores all state needed across async suspensions, and the
    task that the function's caller awaits: its class extends the task class of
    the function's result.

    Layout:
        type, state, …, next, result  — the task's own fields (task_abi)
        <inline pointer-bearing slots: fun_t, pointer-carrying structs, …>
        idx, $ptr_count, <pure non-pointer slots>   — moved to the end
        array[N] : object_t*          — every strictly-`object_t*` local
    Each inline slot is a coalesced field shared by same-typed, non-overlapping
    locals (see __compute_frame_layout). Pointer-bearing slots are kept ahead of
    the non-pointer remainder so their offsets — and hence their
    `object_pointer_locations` bits — stay low, independent of how many primitive
    slots follow. The strict-pointer bulk lives in the trailing array and is
    GC-scanned by length, not by mask bit.
    """
    inline_ptr = tuple((n, t) for n, t in layout.slot_fields if t.has_pointers)
    non_ptr    = tuple((n, t) for n, t in layout.slot_fields if not t.has_pointers)

    subtype = __task_subtype_name(fn.result)
    heap_fields: tuple[tuple[str, Type], ...] = TASK_FIELDS + (
        (("result", fn.result),) if subtype is not None else ()
    ) + inline_ptr + (
        ("idx",        Int(32)),      # which call site we're suspended at
        ("$ptr_count", Int(32)),      # array length, for the GC scan
    ) + non_ptr + (
        ("array", Array(DataPointer(), 0)),   # strict object_t* locals
    )
    return Object(state_name, (subtype, "task") if subtype is not None else ("task",), (),
                  ImmediateStruct(heap_fields),
                  length_field="$ptr_count", comment=fn.comment,
                  is_mutable=True)   # idx + live vars rewritten at every suspension


# ─────────────────────────────────────────────────────────────────────────────
# Hot-path function
# ─────────────────────────────────────────────────────────────────────────────

def __create_hot_path_func(fn: Function, basic_blocks: list[BasicBlock]) -> Function:
    """
    Original function signature (return type possibly wrapped for primitives).
    Where it may suspend, `__take_result`; and to suspend, a tail call to the
    site's `__create_suspend_func`, which has nothing of the function's own to
    preserve. A sync function has been proven not to suspend, so for one to get
    there means that a downstream call broke that contract: better to crash
    than corrupt state.
    """
    wrapped_result = wrap_return_type(fn.result)
    extra: list[tuple[str, Type]] = []
    hot_ops: list[Operation] = []
    aside: list[Operation] = []

    # A sync function never holds a pending result.
    block_ops = [bb.ops for bb in basic_blocks] if fn.sync else __announced(basic_blocks)
    copies = __copies(op for bb in basic_blocks for op in bb.ops)

    for i, bb in enumerate(basic_blocks[:-1]):
        *before, last_op = block_ops[i]
        hot_ops.extend(__convert_returns_for_hot_path(before, fn.result))

        if isinstance(last_op, Await) and last_op.returned:
            # Returned whole: the caller takes the pending value as it stands.
            hot_ops.append(Return(last_op.source))
            continue
        site = __site(i, bb, copies)
        if site is None:
            hot_ops.append(last_op)
            continue
        if isinstance(last_op, Call):
            hot_ops.append(dataclasses.replace(last_op, register=site.pending))
            extra.append((site.pending.name, site.pending_type))
        if fn.sync:
            site = dataclasses.replace(site, last=False)   # no task, so nothing to release
            park: list[Operation] = [Abort(reason="sync function met a running task")]
        else:
            live = sorted(bb.live, key=lambda v: v.name)
            park = [Call(function=GlobalFunction(f"{fn.name}$suspend${i + 1}",
                                                 pending_task_of(site.pending, site.pending_type)),
                         parameters=NewStruct(tuple((v.name, v) for v in live)),
                         musttail=True, result_type=wrapped_result)]
        inline, out_of_line = __take_result(site, park)
        hot_ops.extend(inline)
        aside.extend(out_of_line)

    # Terminal block: same Return + musttail conversion as the per-call-site
    # bodies above. The terminal block is just the block whose last op isn't
    # a non-tail Call; structurally it has no special status.
    hot_ops.extend(__convert_returns_for_hot_path(block_ops[-1], fn.result))

    if not fn.sync:
        extra.append((__sv_discard.name, DataPointer()))
    return dataclasses.replace(fn,
                               result=wrapped_result,
                               ops=tuple(hot_ops) + tuple(aside),
                               stack_vars=fn.stack_vars + Struct(tuple(extra)))


def __create_suspend_func(fn: Function, state_name: str, site: int, bb: BasicBlock,
                          layout: FrameLayout) -> Function:
    """What the hot path does at `site` when the call's task is still running:
    save the locals that live on in a new frame, suspend it, and return it as
    the caller's task.

    The first C parameter of every function is its object's slot, where the
    task rides. Only the site's live set is saved: inline slots are shared
    between locals with disjoint live ranges. frame_new zero-fills, so a slot
    that this site does not write stays a GC-safe NULL, and initialises the
    task."""
    wrapped_result = wrap_return_type(fn.result)
    task = StackVariable(DataPointer(), "$task")
    live = sorted(bb.live, key=lambda v: v.name)
    # The frame carries a trailing object_t* array (one slot per
    # strictly-pointer local), hence the size argument.
    ops: list[Operation] = [NewObject(state_name, __sv_state, Integer(layout.n_array, 32), frame=True)]
    for var in live:
        ops.extend(__store_var(var, __sv_state, state_name, layout))
    ops.extend(__suspend(__sv_state, state_name, site, task, fn.name))
    ops.append(Return(TagTask(__sv_state, wrapped_result)))
    return Function(
        name=f"{fn.name}$suspend${site + 1}",
        params=Struct(((task.name, DataPointer()),) + tuple((v.name, v.get_type()) for v in live)),
        result=wrapped_result,
        stack_vars=Struct(((__sv_state.name, DataPointer()), (__sv_discard.name, DataPointer()))),
        ops=tuple(ops),
        comment=fn.comment,
    )


# A function this large doesn't get the full duplicated linear launch body:
# the hot path and the state machine are near-identical twins, and past this
# size the twin costs more (binary size, clang's register allocator working
# the same giant body twice) than the sync fast path is worth. Instead a
# small STUB allocates the heap frame immediately, stores the parameters,
# and transfers control to the state machine via its entry case — which now
# runs on locals at hot-path speed anyway (see __create_state_machine_func).
_STUB_THRESHOLD_OPS = 256

# DISABLED pending a sync-entry bug: a stubbed function driven to completion
# on the caller's stack (Json::prettyString via collect — no IO anywhere)
# aborts at runtime; the IO-driven path works. Suspect the entry-case /
# completion interaction when the machine never actually parks. Flip once
# diagnosed — tests/test_json_string.py pins the failing case at -O3.
_STUB_ENABLED = True


def __augment_layout_with_params(layout: FrameLayout, parameters) -> FrameLayout:
    """Stub mode: every parameter needs a state field (the stub stores them,
    the entry case reloads them), not just those live across a suspension."""
    ptr_slots = dict(layout.ptr_slots)
    inline_slots = dict(layout.inline_slots)
    slot_fields = list(layout.slot_fields)
    n_array = layout.n_array
    decomposed = dict(layout.decomposed)
    placed = (set(ptr_slots) | set(inline_slots) | set(decomposed)
              | {n for n, _ in slot_fields})
    for name, typ in parameters.fields:
        if name in placed:
            continue
        leaves = __ptr_leaves(typ)
        if isinstance(typ, DataPointer):
            ptr_slots[name] = n_array
            n_array += 1
        elif leaves is not None:
            decomposed[name] = n_array
            n_array += len(leaves)
        else:
            inline_slots[name] = name
            slot_fields.append((name, typ))
    return FrameLayout(ptr_slots, inline_slots, tuple(slot_fields), n_array,
                       decomposed)


def __create_stub_launch_func(fn: Function, state_name: str,
                               layout: FrameLayout, entry_idx: int) -> Function:
    """The linear-launch replacement for oversized functions: allocate the
    frame, park the parameters, and run the state machine's entry case on this
    C stack. Sync completion still works — the caller receives a task that is
    already complete, and reads its result in place."""
    wrapped_result = wrap_return_type(fn.result)
    ops: list[Operation] = [NewObject(state_name, __sv_state, Integer(layout.n_array, 32), frame=True)]
    for name, typ in fn.params.fields:
        ops.extend(__store_var(StackVariable(typ, name), __sv_state, state_name, layout))
    ops.append(Move(
        ObjectField(Int(32), __sv_state, state_name, "idx", None),
        Integer(entry_idx, 32)))
    # The machine's C signature is ($state, $completed_task); a Call's first
    # argument slot is the callee object, so the state rides there.
    ops.append(Call(
        function=GlobalFunction(f"{fn.name}$async", __sv_state),
        parameters=NewStruct((("$completed_task", NullPointer()),)),
        register=None))
    ops.append(Return(TagTask(__sv_state, wrapped_result)))
    return dataclasses.replace(
        fn, result=wrapped_result, ops=tuple(ops),
        stack_vars=Struct((("$sv_state", DataPointer()),)))


# ─────────────────────────────────────────────────────────────────────────────
# State-machine function
# ─────────────────────────────────────────────────────────────────────────────

def __create_state_machine_func(fn: Function, state_name: str,
                                 task_subtype_name: str | None,
                                 basic_blocks: list[BasicBlock],
                                 layout: FrameLayout,
                                 with_entry_case: bool = False) -> Function:
    """
    void foo$async(object_t* $state, object_t* $completed_task)

    Dispatches on $state->idx, extracts the result from $completed_task, then
    runs the remainder of the function as a state machine.

    The body runs on ORDINARY C LOCALS, exactly like the hot path: state
    fields are touched only at the two suspension boundaries. Each dispatch
    case loads its site's live set (field → local) and jumps to the resume
    point; each suspend edge stores it back (local → field) before parking.
    The sync fall-through — a call that completed without suspending — pays
    nothing. This keeps the machine's heap traffic (and every GC write
    barrier it implies) proportional to suspensions taken, not to ops
    executed; the fused-drain regression this replaced was per-op field
    addressing making the whole hot loop barrier-bound once the first
    suspension parked the loop in this function.

    The resume label therefore joins two edges that deliver the same
    variables by NAME (sync defs vs dispatch loads) without a Phi — this
    function is deliberately phi-lowered at those joins, and ssa_validate
    exempts `$async` functions from the single-definition check for exactly
    this reason.
    """
    non_terminal = basic_blocks[:-1]   # blocks that end with a non-tail call
    n = len(non_terminal)

    # Park stores skip values the machine can only ever have LOADED: a var
    # with no definition anywhere in the body (a loop-invariant — stream
    # handle, config) reached this park holding exactly the value its field
    # already holds, because the only way into the machine is a dispatch
    # load. (Slot coalescing cannot have clobbered the field in between:
    # slots are shared only between non-overlapping live ranges, and this
    # var was live throughout.) Loads must stay unfiltered — the field is
    # always current, the local only exists after a load.
    body_defs: set[str] = set()
    for bb_scan in basic_blocks:
        for op_scan in bb_scan.ops:
            for sv in op_scan.get_live_vars()[1]:
                body_defs.add(sv.name)

    block_ops = __announced(basic_blocks)
    copies = __copies(op for bb in basic_blocks for op in bb.ops)
    sites = [__site(i, bb, copies) for i, bb in enumerate(non_terminal)]

    sm_ops: list[Operation] = []
    cold_ops: list[Operation] = []

    # ── Dispatch: switch on idx (1-based); every valid resume has a case
    #    mapped to a label in dispatch_ops; idx==0 (uninitialised state) and
    #    any out-of-range value hit the default abort. ──────────────────────
    cases = tuple((i + 1, f"$case${i + 1}") for i in range(n))
    if with_entry_case:
        # Stub mode (oversized function, no linear launch body): the stub
        # parks the parameters and sets idx to the entry case, which reloads
        # them and starts the body from the top on this C stack.
        cases += ((n + 1, "$case$entry"),)
    sm_ops.append(SwitchJump(ObjectField(Int(32), __state_param_var, state_name, "idx", None), cases))
    if with_entry_case:
        sm_ops.append(Label("$sm$body"))

    # ── Body: bb[0]..bb[N-1] ops, with StackVariable → state field substitution.
    #    bb[0] (the pre-first-suspend entry block) is included even though the
    #    dispatch never falls into it (the switch's default aborts): a [tail]
    #    loop whose body suspends has its loop head in bb[0], and the back-edge
    #    `recur` jumps to it, re-running the head→suspend region each iteration.
    #    For non-loop functions bb[0] is unreachable here and is pruned. Its
    #    `$resume$0` label is emitted by the i==0 iteration below.
    for i, bb in enumerate(non_terminal):
        *before, last_op = block_ops[i]
        site = sites[i]

        # Body ops run on their original locals — only the boundaries below
        # touch the state object. Early Returns still finish the frame.
        sm_ops.extend(__convert_returns_for_state_machine(before, fn.result, task_subtype_name))

        if site is None:
            sm_ops.extend([last_op, Label(f"$resume${i}")])
            continue
        if isinstance(last_op, Call):
            sm_ops.append(dataclasses.replace(last_op, register=site.pending))

        # local → field, in the suspend function's deterministic order;
        # never-defined (loaded-only) values are already current in the state.
        # This is the ONLY place block i's locals reach the state object — going
        # on without a suspension never does.
        park: list[Operation] = [op for var in sorted(bb.live, key=lambda v: v.name)
                                 if var.name in body_defs
                                 for op in __store_var(var, __state_param_var, state_name, layout)]
        park.extend(__suspend(__state_param_var, state_name, i,
                              pending_task_of(site.pending, site.pending_type), fn.name))
        park.append(ReturnVoid())
        inline, out_of_line = __take_result(site, park)
        sm_ops.extend(inline)
        cold_ops.extend(out_of_line)

    # ── Terminal block ────────────────────────────────────────────────────────
    # Same Return-conversion logic as the per-call-site bodies above. The
    # terminal block is just the block whose last op happens to not be a
    # non-tail Call; structurally it has no special status.
    terminal_bb = basic_blocks[-1]
    sm_ops.extend(__convert_returns_for_state_machine(
        block_ops[-1], fn.result, task_subtype_name))

    # ── Dispatch targets for idx 1..N (at tail, after cold blocks). Case
    #    (i+1) handles completion of non_terminal[i]'s call: reload the site's
    #    live set (field → local), extract that call's result from the
    #    completed task into its local register, then jump to $resume$i.
    dispatch_ops: list[Operation] = []
    for i in range(n):
        bb = non_terminal[i]
        dispatch_ops.append(Label(f"$case${i + 1}"))
        for var in sorted(bb.live, key=lambda v: v.name):
            dispatch_ops.extend(__load_var(var, __state_param_var, state_name, layout))
        if bb.result is not None and isinstance(bb.result, StackVariable):
            callee_task_name = __task_subtype_name(bb.result.get_type())
            extract = __extract_from_task(__completed_param_var, bb.result.get_type(),
                                           callee_task_name)
            dispatch_ops.append(Move(bb.result, extract))
        if sites[i] is not None and sites[i].last:
            dispatch_ops.append(__release(__completed_param_var))
        dispatch_ops.append(Jump(f"$resume${i}"))
    if with_entry_case:
        # The entry case defines the parameters (parked by the stub) AND every
        # park-stored local from its zero-filled field: a first-iteration park
        # may store a local whose definition lives on a later-iteration path,
        # and the zero it reloads here is exactly what the field-addressed
        # machine used to read. Runs once per activation.
        dispatch_ops.append(Label("$case$entry"))
        entry_defined: set[str] = set()
        for name, typ in fn.params.fields:
            entry_defined.add(name)
            dispatch_ops.extend(__load_var(StackVariable(typ, name),
                                           __state_param_var, state_name, layout))
        for bb in non_terminal:
            for var in sorted(bb.live, key=lambda v: v.name):
                if var.name not in entry_defined:
                    entry_defined.add(var.name)
                    dispatch_ops.extend(__load_var(var, __state_param_var, state_name, layout))
        dispatch_ops.append(Jump("$sm$body"))

    all_ops = _prune_unreachable_phi_sources(tuple(sm_ops) + tuple(cold_ops) + tuple(dispatch_ops))

    # The original function's PARAMETERS become plain locals here (the SM's
    # own signature is just $state/$completed_task): a param live across a
    # suspension is reloaded by the dispatch like any other local, so it
    # needs a local slot to land in. Likewise block RESULT registers that
    # exist nowhere else — the musttail-unroll's `$musttail$ret$N` temps are
    # minted during this pass and were previously "declared" by the very
    # field substitution this design removed.
    declared = {n for n, _ in fn.stack_vars.fields}
    extra_locals: list[tuple[str, Type]] = []
    for name, typ in fn.params.fields:
        if name not in declared:
            declared.add(name)
            extra_locals.append((name, typ))
    for bb in basic_blocks:
        if isinstance(bb.result, StackVariable) and bb.result.name not in declared:
            declared.add(bb.result.name)
            extra_locals.append((bb.result.name, bb.result.get_type()))
    param_locals = Struct(tuple(extra_locals))
    extra_stack = Struct(((__sv_discard.name, DataPointer()),) + tuple(
        (site.pending.name, site.pending_type)
        for site, bb in zip(sites, non_terminal) if site is not None and isinstance(bb.ops[-1], Call)))

    return Function(
        name=f"{fn.name}$async",
        params=Struct((("$state", DataPointer()), ("$completed_task", DataPointer()))),
        result=Void(),
        stack_vars=fn.stack_vars + param_locals + extra_stack,
        ops=all_ops,
        comment=fn.comment,
    )


def _prune_unreachable_phi_sources(ops: tuple[Operation, ...]) -> tuple[Operation, ...]:
    """Block splitting across the hot path / state-machine boundary leaves
    Phi nodes whose source labels refer to predecessors now living in a
    different function. Drop those sources here so each remaining Phi has
    one source per actual predecessor in this function's CFG."""
    # Collect actual predecessor labels for every Phi block.
    block_predecessors: dict[str, set[str]] = {}
    current_block: str | None = None
    for i, op in enumerate(ops):
        if isinstance(op, Label):
            # Fall-through edge from the previous op's block (if any).
            if i > 0 and current_block is not None and ops[i - 1].falls_through():
                block_predecessors.setdefault(op.name, set()).add(current_block)
            current_block = op.name
        elif current_block is not None:
            for target in op.branch_targets():
                block_predecessors.setdefault(target, set()).add(current_block)

    out: list[Operation] = []
    current_block = None
    for op in ops:
        if isinstance(op, Label):
            current_block = op.name
            out.append(op)
            continue
        if isinstance(op, Phi) and current_block is not None:
            preds = block_predecessors.get(current_block, set())
            kept = tuple((lbl, v) for lbl, v in op.sources if lbl in preds)
            if kept == op.sources:
                out.append(op)
            elif kept:
                out.append(dataclasses.replace(op, sources=kept))
            # else: every source pruned → drop the Phi entirely (the target
            # is written elsewhere — e.g. in the hot-path function for an
            # arm that doesn't suspend).
            continue
        out.append(op)
    return tuple(out)


# ─────────────────────────────────────────────────────────────────────────────
# Per-function conversion
# ─────────────────────────────────────────────────────────────────────────────

def __convert_function_to_task_convention(
        fn: Function) -> tuple[dict[str, Function], dict[str, Object]]:
    """
    Sync calls are plain calls (`__expand_sync_calls`); only a may-suspend
    call is a suspension point. If the function has none: just wrap its
    return type. Otherwise: produce the hot-path function and, for non-sync
    functions, its ways out, the state-machine function and a state Object.
    Sync functions reuse the same hot path, which aborts instead of suspending.
    """
    # Skip __entrypoint__ – it bridges thread_start (legacy) to the new world
    if fn.name == "__entrypoint__":
        return {fn.name: fn}, {}

    # Functions explicitly marked bypass_async (hand-crafted trampoline
    # helpers, etc.) pass through unchanged — their ops are already in
    # final form and need no IS_TASK insertion, state machine, or wrap.
    if fn.bypass_async:
        return {fn.name: fn}, {}

    after_tail = __return_unparked(__expand_sync_calls(__discover_tail_calls(fn)))
    state_name = f"{fn.name}$state"
    basic_blocks = __create_basic_blocks(after_tail, state_name)

    # Functions with at most one block (no non-tail calls) need only
    # their return type adjusted (or kept as-is if it stays pointer-typed).
    if len(basic_blocks) < 2:
        ops = after_tail.ops if fn.sync else tuple(op for block in __announced(basic_blocks) for op in block)
        simple = dataclasses.replace(
            after_tail, result=wrap_return_type(fn.result),
            ops=tuple(__convert_returns_for_hot_path(ops, fn.result)),
            stack_vars=(after_tail.stack_vars if len(ops) == len(after_tail.ops)
                        else after_tail.stack_vars + Struct((("$sv_discard", DataPointer()),))))
        return {simple.name: simple}, {}

    task_subtype_name = __task_subtype_name(fn.result)

    # The state-machine view (musttail calls unrolled to Call+Return) defines the
    # authoritative frame layout — it may carry extra result temps the hot path
    # never materialises. Compute the frame layout (array slots + coalesced inline
    # slots) from it once and share it across the hot path, state object, and
    # state machine so every local lands in the same slot everywhere.
    if any(isinstance(op, Call) and op.musttail for op in after_tail.ops):
        sm_fn = __unroll_musttail_for_state_machine(after_tail)
        sm_basic_blocks = __create_basic_blocks(sm_fn, state_name)
    else:
        sm_fn = after_tail
        sm_basic_blocks = basic_blocks
    layout = __compute_frame_layout(sm_basic_blocks, basic_blocks,
                                    __calculate_saved_vars(sm_fn).ops)

    # Stub only when a PARK SITE lies inside a loop as well as the body being
    # large: a straight-line body runs once and the linear launch completes it
    # synchronously with no state/task allocation at all — the stub would pay
    # that on every call. A body that parks INSIDE a loop lives in the machine
    # anyway, so the duplicated launch body is pure size. A back edge alone is
    # NOT enough: a compute-only loop (hash6's MD5 rounds after -O3 inlining)
    # never parks at runtime, and stubbing it turns a zero-allocation call
    # into a heap state allocation per call — measured on the bootstrap
    # self-compile as 2.9x page allocations and 2.3x wall.
    def has_parking_loop(ops) -> bool:
        # park ops = exactly what __create_basic_blocks splits on
        park_prefix = [0]
        for op in ops:
            is_park = ((isinstance(op, Call) and op.may_suspend)
                       or isinstance(op, Await))
            park_prefix.append(park_prefix[-1] + (1 if is_park else 0))
        label_at: dict[str, int] = {}
        for i, op in enumerate(ops):
            if isinstance(op, Label):
                label_at[op.name] = i
                continue
            for tname in op.branch_targets():
                j = label_at.get(tname)
                # Back edge (target already seen) whose span contains a park.
                if j is not None and park_prefix[i + 1] - park_prefix[j] > 0:
                    return True
        return False

    # A stub defers ALL work to the state machine + state object, so it only
    # applies to functions that HAVE them: never a sync function (no
    # suspensions → no machine → nothing to duplicate, so the code-size
    # rationale doesn't even arise). Large + park-in-loop + genuinely-async.
    use_stub = (_STUB_ENABLED and not fn.sync
                and len(sm_fn.ops) > _STUB_THRESHOLD_OPS
                and has_parking_loop(sm_fn.ops))
    if use_stub:
        layout = __augment_layout_with_params(layout, fn.params)
        hot_fn = __create_stub_launch_func(after_tail, state_name, layout,
                                            entry_idx=len(sm_basic_blocks))
    else:
        hot_fn = __create_hot_path_func(after_tail, basic_blocks)

    if fn.sync:
        # Sync function: it never suspends, so no state machine, no state object.
        return {hot_fn.name: hot_fn}, {}

    # sm_fn / sm_basic_blocks (and the shared frame layout) were computed above so
    # the hot path and state machine agree on the frame layout. The state-machine
    # view re-expands musttail Calls to Call+Return so the existing terminal-Return
    # → task_finish logic fires; the hot path keeps the musttail.
    state_obj  = __create_state_object(sm_fn, state_name, layout)
    machine_fn = __create_state_machine_func(sm_fn, state_name,
                                              task_subtype_name, sm_basic_blocks, layout,
                                              with_entry_case=use_stub)
    suspend_fns = [] if use_stub else [
        __create_suspend_func(after_tail, state_name, i, bb, layout)
        for i, bb in enumerate(basic_blocks[:-1])
        if __site(i, bb, {}) is not None and not (isinstance(bb.ops[-1], Await) and bb.ops[-1].returned)]
    return ({f.name: f for f in (hot_fn, machine_fn, *suspend_fns)}, {state_obj.name: state_obj})


# ─────────────────────────────────────────────────────────────────────────────
# Task-subtype Object generation (collected across all functions)
#
# `TASK_FIELDS` is defined in `lowering.task_abi` and shared with passes
# that synthesise task-aware code (e.g. tail_trampoline). Subtypes inherit
# those fields the normal YAFL way so `((task_t*)subtype)` hits each prefix
# field at the same offset by construction.
# ─────────────────────────────────────────────────────────────────────────────

# `_task_object` and `_task_subtype_object` were moved to task_abi.py
# (as `make_task_foreign_object` and `make_task_subtype_object`) so
# other passes (notably `lazy_thunks`) can pre-register subtypes under
# the canonical names without import-cycling through async_lower.
_task_object = make_task_foreign_object
_task_subtype_object = make_task_subtype_object


def collect_task_subtypes(app: Application) -> dict[str, Object]:
    """
    Scan all functions and collect the unique task-subtype objects that need
    to be generated (one per distinct non-Void codegen-level return type).

    Registers the foreign 'task' Object so that the trim pass and codegen can
    resolve the extends=("task",) reference on every generated subtype.
    """
    seen: dict[str, Type] = {}
    for fn in app.functions.values():
        if isinstance(fn.result, Void):
            continue
        name = __task_subtype_name(fn.result)
        if name and name not in seen:
            # Use the actual inner type for TaskWrapper; the raw type otherwise
            inner = fn.result.inner if isinstance(fn.result, TaskWrapper) else fn.result
            seen[name] = inner

    objs: dict[str, Object] = {name: _task_subtype_object(name, t)
                               for name, t in seen.items()}
    objs["task"] = _task_object()
    return objs


def __zero_init_unwritten_saves(fn: Function) -> Function:
    """Aggressive IR inlining (-O3) can place a suspension inside a loop
    whose body defines a live range crossing the back-edge: the state-save
    at the suspension then reads the variable BEFORE any write on the
    first-iteration path (it holds a real value only from iteration two).
    The value saved on that first pass is never consumed — but saving
    indeterminate memory is still wrong, and uninit_check rightly rejects
    it. Zero-init exactly those variables at entry so every save stores a
    DEFINED value. Only what a suspension saves is repaired — a general repair
    would mask the real read-before-write bugs the checker exists for."""
    from lowering.uninit_check import compute_entry_sets
    entry = compute_entry_sets(fn)
    offenders: dict[str, Type] = {}
    for i, op in enumerate(fn.ops):
        e = entry[i]
        if e is None:
            continue
        saved: tuple[RValue, ...] = ()
        if (isinstance(op, Move) and isinstance(op.target, ObjectField)
                and isinstance(op.target.pointer, StackVariable) and op.target.pointer.name == "$state"):
            saved = (op.source,)
        elif isinstance(op, Call) and op.musttail and isinstance(op.function, GlobalFunction) \
                and op.function.name.startswith(f"{fn.name}$suspend$"):
            saved = tuple(value for _, value in op.parameters.values)
        for src in saved:
            if isinstance(src, StackVariable) and src.name not in e:
                offenders[src.name] = src.get_type()
    if not offenders:
        return fn
    inits = tuple(Move(StackVariable(t, name), __zero_val(t))
                  for name, t in sorted(offenders.items()))
    return dataclasses.replace(fn, ops=inits + tuple(fn.ops))


def __without_saved_vars(fn: Function) -> Function:
    """`saved_vars` is this pass's liveness, a live-out on EVERY op, not a save.
    Once lowered, what a suspension saves is an explicit store into the state
    object, so the sets mean nothing further — and read as saves they made a
    construction's first store publish its own object (lowering/fast_stores.py)."""
    if not any(op.saved_vars for op in fn.ops):
        return fn
    return dataclasses.replace(fn, ops=tuple(
        dataclasses.replace(op, saved_vars=frozenset()) if op.saved_vars else op
        for op in fn.ops))


# ─────────────────────────────────────────────────────────────────────────────
# Public entry point
# ─────────────────────────────────────────────────────────────────────────────

def lower_async(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """Each function in the task convention, with its state machine and state
    object in its own file; and `task_finish` and the task subtypes the
    program's return types need, in the program's own file."""
    def lowered(app: Application) -> Application:
        results = [__convert_function_to_task_convention(function) for function in app.functions.values()]
        functions = reduce(lambda merged, result: merged | result[0], results, {})
        functions = {name: __without_saved_vars(__zero_init_unwritten_saves(function))
                     for name, function in functions.items()}
        made = reduce(lambda merged, result: merged | result[1], results, {})
        return dataclasses.replace(app, functions=functions, objects=app.objects | {
            name: entity for name, entity in made.items() if name not in app.objects})

    converted = each_file(files, lowered)
    # After conversion, so the return types are final.
    program = program_application(converted)
    subtypes = collect_task_subtypes(program)
    return added_to_program(converted, functions=[__finish_function],
                            objects=[entity for name, entity in subtypes.items() if name not in program.objects])
