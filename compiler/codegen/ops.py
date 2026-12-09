from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Callable, Any
from codegen.param import RValue, LValue, StackVariable, NewStruct, GlobalFunction
import codegen.typedecl as t
from codegen.tools import mangle_name


@dataclass(frozen=True)
class Operation:
    saved_vars: frozenset[StackVariable] = field(default=frozenset(), kw_only=True) # Which locals need to persist across this call

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return False

    def rename_vars(self, renames: dict[str, str]) -> Operation:
        return self

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> Operation:
        return self

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        raise NotImplementedError()

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return frozenset(), frozenset()

    def all_params(self) -> list[RValue]:
        return []

    # Control flow. Every op answers for itself; there is no default, so a
    # new op cannot inherit a wrong answer.
    def falls_through(self) -> bool:
        """Control can pass from this op to the next op in the stream."""
        raise NotImplementedError()

    def branch_targets(self) -> tuple[str, ...]:
        """The labels this op can transfer control to, besides falling through."""
        raise NotImplementedError()

    def targets(self) -> tuple[LValue, ...]:
        """Every place this op writes: locals, globals and heap fields alike."""
        raise NotImplementedError()


@dataclass(frozen=True)
class Label(Operation):
    name: str

    def rename_vars(self, renames: dict[str, str]) -> Label:
        return dataclasses.replace(self, name=renames.get(self.name, self.name))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"{mangle_name(self.name)}:\n"

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class Move(Operation):
    target: LValue
    source: RValue
    # Set when this Move exists *to anchor a side-effecting call* —
    # the target's value is intentionally never read; the only reason
    # the Move exists is to keep deadstores from dropping `source`
    # (typically a RuntimeInvoke into a runtime function such as
    # `task_on_complete`).  Pure helpers should leave this False so
    # genuinely dead stores still get cleaned up.
    keep: bool = False

    def all_params(self) -> list[RValue]:
        return self.target.flatten(is_reader=False) + self.source.flatten()

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.target) or predicate(self.source)

    def rename_vars(self, renames: dict[str, str]) -> Move:
        return dataclasses.replace(self, target=self.target.rename_vars(renames), source=self.source.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> Move:
        return dataclasses.replace(self, target=self.target.replace_params(replacer), source=self.source.replace_params(replacer))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return self.target.to_c_store(type_cache, self.source.to_c(type_cache))

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        live = self.source.get_live_vars()
        return (live, frozenset({self.target})) if isinstance(self.target, StackVariable) else (live | self.target.get_live_vars(), frozenset())

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return (self.target,)


@dataclass(frozen=True)
class Jump(Operation):
    name: str

    def rename_vars(self, renames: dict[str, str]) -> Jump:
        return dataclasses.replace(self, name=renames.get(self.name, self.name))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"    goto {mangle_name(self.name)};\n"

    def falls_through(self) -> bool:
        return False

    def branch_targets(self) -> tuple[str, ...]:
        return (self.name,)

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class JumpIf(Operation):
    label: str
    condition: RValue
    invert: bool = False

    def all_params(self) -> list[RValue]:
        return self.condition.flatten()

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.condition)

    def rename_vars(self, renames: dict[str, str]) -> JumpIf:
        return dataclasses.replace(self, condition=self.condition.rename_vars(renames), label=renames.get(self.label, self.label))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> JumpIf:
        return dataclasses.replace(self, condition=self.condition.replace_params(replacer))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        cond = self.condition.to_c(type_cache)
        test = f"!({cond})" if self.invert else cond
        return f"    if ({test}) goto {mangle_name(self.label)};\n"

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return self.condition.get_live_vars(), frozenset()

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return (self.label,)

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class IfTask(Operation):
    """Emit an UNLIKELY IS_TASK guard that extracts the task pointer, records
    the call-site index, and jumps to the shared async-common block.

    Replaces the JumpIf + separate cold-block pattern with a single compact op.
    """
    condition: RValue   # IS_TASK expression (without UNLIKELY wrapper)
    task_source: RValue # expression from which TASK_UNTAG extracts the pointer
    task_lhs: LValue    # where to store the untagged task pointer
    call_id_lhs: LValue # where to store the call-site index
    call_id: int        # the call-site index value
    target: str         # label to jump to (always "$asynccommon")

    def all_params(self) -> list[RValue]:
        return (self.condition.flatten()
                + self.task_source.flatten()
                + self.task_lhs.flatten(is_reader=False)
                + self.call_id_lhs.flatten(is_reader=False))

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.condition) or predicate(self.task_source)

    def rename_vars(self, renames: dict[str, str]) -> IfTask:
        return dataclasses.replace(self,
            condition=self.condition.rename_vars(renames),
            task_source=self.task_source.rename_vars(renames),
            task_lhs=self.task_lhs.rename_vars(renames),
            call_id_lhs=self.call_id_lhs.rename_vars(renames),
            target=renames.get(self.target, self.target))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> IfTask:
        return dataclasses.replace(self,
            condition=self.condition.replace_params(replacer),
            task_source=self.task_source.replace_params(replacer),
            task_lhs=self.task_lhs.replace_params(replacer),
            call_id_lhs=self.call_id_lhs.replace_params(replacer))

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return self.condition.get_live_vars() | self.task_source.get_live_vars(), frozenset()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        cond      = self.condition.to_c(type_cache)
        task_dst  = self.task_lhs.to_c(type_cache)
        task_src  = self.task_source.to_c(type_cache)
        cid_dst   = self.call_id_lhs.to_c(type_cache)
        dst_type  = self.task_lhs.get_type().declare(type_cache)
        return (f"    if (UNLIKELY({cond})) {{\n"
                f"        {task_dst} = ({dst_type})TASK_UNTAG({task_src});\n"
                f"        {cid_dst} = ((int32_t){self.call_id});\n"
                f"        goto {mangle_name(self.target)};\n"
                f"    }}\n")

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return (self.target,)

    def targets(self) -> tuple[LValue, ...]:
        return (self.task_lhs, self.call_id_lhs)


@dataclass(frozen=True)
class AssertNotTask(Operation):
    """Follows a call proven sync (lowering/sync_inference.py): its result
    must not be a task. A misclassification aborts here in a debug build
    rather than running on with a task pointer as its value; an optimised
    build compiles the check away (`YAFL_ASSERT_NOT_TASK`, yafl.h)."""
    condition: RValue   # IS_TASK expression over the call's result

    def all_params(self) -> list[RValue]:
        return self.condition.flatten()

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.condition)

    def rename_vars(self, renames: dict[str, str]) -> AssertNotTask:
        return dataclasses.replace(self, condition=self.condition.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> AssertNotTask:
        return dataclasses.replace(self, condition=self.condition.replace_params(replacer))

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return self.condition.get_live_vars(), frozenset()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"    YAFL_ASSERT_NOT_TASK({self.condition.to_c(type_cache)});\n"

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class Await(Operation):
    """Realises a deferred call's result (lowering/defer_awaits.py): the
    suspension point the call no longer is. `source` holds the result as the
    call returned it, in its task-carrying shape — the collector reads a
    task-tagged word as a reference to its task (`gc_ref`, yafl.h). Parks on
    the task while it is still running; otherwise takes the value, from the
    completed task or as returned, into `register`. Lives only inside
    async_lower; never reaches C. `returned`: the op it realises for is a
    Return of the whole value, so the hot path hands `source` to the caller
    unawaited (the state machine, whose task the caller already holds, parks
    as usual)."""
    register: StackVariable
    source: StackVariable
    returned: bool = False

    def all_params(self) -> list[RValue]:
        return self.register.flatten(is_reader=False) + self.source.flatten()

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.register) or predicate(self.source)

    def rename_vars(self, renames: dict[str, str]) -> Await:
        return dataclasses.replace(self, register=self.register.rename_vars(renames),
                                   source=self.source.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> Await:
        return dataclasses.replace(self, register=self.register.replace_params(replacer),
                                   source=self.source.replace_params(replacer))

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return frozenset({self.source}), frozenset({self.register})

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return (self.register,)


@dataclass(frozen=True)
class SwitchJump(Operation):
    """Dispatch to labeled targets based on an integer condition value.

    `cases` is a tuple of (int_value, label_name) pairs. A value not listed
    aborts, so control never falls through to the next instruction.
    """
    condition: RValue
    cases: tuple[tuple[int, str], ...]

    def all_params(self) -> list[RValue]:
        return self.condition.flatten()

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.condition)

    def rename_vars(self, renames: dict[str, str]) -> SwitchJump:
        return dataclasses.replace(self,
            condition=self.condition.rename_vars(renames),
            cases=tuple((v, renames.get(lbl, lbl)) for v, lbl in self.cases))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> SwitchJump:
        return dataclasses.replace(self, condition=self.condition.replace_params(replacer))

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return self.condition.get_live_vars(), frozenset()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        cond  = self.condition.to_c(type_cache)
        cases = "\n".join(f"        case {v}: goto {mangle_name(lbl)};" for v, lbl in self.cases)
        # Default aborts: idx==0 must never reach this dispatch (heap memory
        # is zero-initialised, so idx==0 would be uninitialised state). Every
        # valid resume point must have a case; anything else is a compiler
        # bug that we want to fail fast on.
        return f"    switch ({cond}) {{\n{cases}\n        default: abort();\n    }}\n"

    def falls_through(self) -> bool:
        # Its C ends `default: abort()`: an unlisted value never falls through.
        return False

    def branch_targets(self) -> tuple[str, ...]:
        return tuple(lbl for _, lbl in self.cases)

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class NewObject(Operation): # Create a new blank instance of the named object
    name: str
    register: LValue
    size: RValue|None = None
    # Born PINNED: the vtable word is installed with the pin bit already set,
    # so compaction leaves the object where it is until object_unpin. For an
    # object filled in after allocation across safe points (array tabulation,
    # builders, list-builder cells); the pin costs nothing at birth.
    pinned: bool = False

    def all_params(self) -> list[RValue]:
        return self.register.flatten(is_reader=False) + (self.size.flatten() if self.size else [])

    def get_type(self) -> t.DataPointer:
        return t.DataPointer()

    def rename_vars(self, renames: dict[str, str]) -> NewObject:
        return dataclasses.replace(self,
                register=self.register.rename_vars(renames),
                size=self.size and self.size.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> NewObject:
        return dataclasses.replace(self,
                register=self.register.replace_params(replacer),
                size=self.size and self.size.replace_params(replacer))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # Store through to_c_store so a pointer-bearing heap-slot register is
        # write-barriered (the freshly created object is a pointer; the slot's
        # prior value must be marked when it is a reused/coalesced slot).
        pinned = "true" if self.pinned else "false"
        if self.size is not None:
            value = f"array_create(obj_{mangle_name(self.name)}, {self.size.to_c(type_cache)}, {pinned})"
        else:
            # object_new is the INLINE fast path (yafl.h): with the vtable
            # constant visible in this TU, the C compiler folds object_size and
            # is_mutable per site and elides whichever zero-fill stores the
            # immediate field writes below make dead.
            value = f"object_new(obj_{mangle_name(self.name)}, {pinned})"
        return self.register.to_c_store(type_cache, value)

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        live = self.size.get_live_vars() if self.size else frozenset()
        return (live, frozenset({self.register})) if isinstance(self.register, StackVariable) else (live | self.register.get_live_vars(), frozenset())

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return (self.register,)


@dataclass(frozen=True)
class Call(Operation):
    function: RValue # Must evaluate to a function
    parameters: RValue # Must evaluate to a struct
    register: LValue|None = None # Target of operation result, unless musttail == True
    musttail: bool = False # Current function will end here and the return value is the return of this call
    impure: bool = False   # If True, this call must never be eliminated even if the result is unused
    result_type: t.Type|None = None # Actual return type when register is None (preserves ABI on sret platforms)
    # Its await is deferred (lowering/defer_awaits.py): `register` holds the
    # result in its task-carrying shape, and an `Await` realises it later.
    deferred: bool = False

    def all_params(self) -> list[RValue]:
        return self.function.flatten() + self.parameters.flatten() + (self.register.flatten(is_reader=False) if self.register else [])

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.function) or predicate(self.parameters) or (self.register and predicate(self.register))

    def is_direct_call(self) -> bool:
        return isinstance(self.function, GlobalFunction)

    @property
    def is_sync(self) -> bool:
        """Every function the called value can hold provably never suspends
        (`FunctionPointer.sync`, set by lowering/sync_inference.py)."""
        fn_type = self.function.get_type()
        return isinstance(fn_type, t.FunctionPointer) and fn_type.sync

    @property
    def may_suspend(self) -> bool:
        """A suspension point for the task lowering: a non-tail call through
        a function value not proven sync, whose await is not deferred."""
        return not self.musttail and not self.is_sync and not self.deferred

    def rename_vars(self, renames: dict[str, str]) -> Call:
        return dataclasses.replace(self,
            function = self.function.rename_vars(renames),
            parameters = self.parameters.rename_vars(renames),
            register = self.register and self.register.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> Call:
        return dataclasses.replace(self,
            function = self.function.replace_params(replacer),
            parameters = self.parameters.replace_params(replacer),
            register = self.register and self.register.replace_params(replacer))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        rg = self.register
        if rg:
            return_type = rg.get_type().declare(type_cache)
        elif self.result_type is not None:
            return_type = self.result_type.declare(type_cache)
        else:
            return_type = "void"
        tailreturn = "return " if self.musttail else ""

        prms = self.parameters
        ptype = prms.get_type()
        if not isinstance(ptype, t.Struct):
            raise ValueError("parameters must be a struct type")

        if isinstance(prms, NewStruct):
            types = tuple(prm.get_type().declare(type_cache) for _, prm in prms.values)
            params = tuple(prm.to_c(type_cache) for _, prm in prms.values)
            unpack = ""
        else:
            types = tuple(typ.declare(type_cache) for _, typ in ptype.fields)
            params = tuple(f"prm.{name}" for name, _ in ptype.fields)
            unpack = f"        {ptype.declare(type_cache)} prm = {prms.to_c(type_cache)};\n" if ptype.fields else ""

        types_str  = "".join(f", {typ}" for typ in types)
        params_str = "".join(f", {prm}" for prm in params)

        if isinstance(self.function, GlobalFunction) and not unpack:
            fn = self.function
            f_ref = fn.c_symbol if fn.c_symbol else mangle_name(fn.name)
            obj = fn.object.to_c(type_cache) if fn.object else "NULL"
            call = f"(({return_type}(*)(object_t*{types_str})){f_ref})({obj}{params_str})"
            if rg:
                # Store through to_c_store so a pointer-bearing heap-slot register
                # gets a GC write barrier (marks the overwritten value). A raw
                # `rg = call` is only safe for write-once slots; coalesced slots
                # are reused, so the old value must be barrier-marked.
                return rg.to_c_store(type_cache, call)
            return f"    {tailreturn}{call};\n"

        fun_decl = f"        fun_t fun = {self.function.to_c(type_cache)};\n"
        call = f"(({return_type}(*)(object_t*{types_str}))fun.f)(fun.o{params_str})"
        if rg:
            assign = rg.to_c_store(type_cache, call)
        else:
            assign = f"        {tailreturn}{call};\n"
        return f"    {{\n{fun_decl}{unpack}{assign}    }}\n"

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        live = self.function.get_live_vars() | self.parameters.get_live_vars()
        dead = self.register.get_live_vars() if self.register else set()
        return (live, dead) if isinstance(self.register, StackVariable) else (live | dead, frozenset())

    def falls_through(self) -> bool:
        # A musttail call is emitted as `return f(...)`: the frame is replaced.
        return not self.musttail

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return (self.register,) if self.register is not None else ()


@dataclass(frozen=True)
class ReturnVoid(Operation):
    """Emit a bare 'return;' for void functions (e.g. the async state machine)."""
    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return "    return;\n"

    def falls_through(self) -> bool:
        return False

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class Abort(Operation):
    """Terminates the program unconditionally.

    Has no successor in the CFG — placed wherever the lowering proves that
    control flow cannot legitimately continue (e.g. the fall-through past
    an exhaustive set of match arms).  The compiled form is a libc `abort()`
    call; under normal circumstances it is unreachable at runtime.
    """
    reason: str = ""

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        note = f"  // {self.reason}" if self.reason else ""
        return f"    abort();{note}\n"

    def falls_through(self) -> bool:
        return False

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class Return(Operation):
    value: RValue

    def __post_init__(self):
        if self.value is None:
            raise ValueError()

    def all_params(self) -> list[RValue]:
        return self.value.flatten()

    def test_params(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self.value)

    def rename_vars(self, renames: dict[str, str]) -> Return:
        return dataclasses.replace(self, value=self.value.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> Return:
        return dataclasses.replace(self, value=self.value.replace_params(replacer))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"    return {self.value.to_c(type_cache)};\n"

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        return self.value.get_live_vars(), frozenset()

    def falls_through(self) -> bool:
        return False

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class ProfileEnter(Operation):
    """--profile: bump the function's exact call counter and push its id on the
    thread's shadow stack (the yafl.h inline fast path). Injected by
    Function.instrument_profile AFTER the emission cleanup chain, so no
    optimisation pass ever sees it."""
    fn_id: int

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"    yafl_prof_enter({self.fn_id}u);\n"

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()


@dataclass(frozen=True)
class ProfileLeave(Operation):
    """--profile: pop the shadow stack. Injected before every function exit."""
    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return "    yafl_prof_leave();\n"

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return ()







@dataclass(frozen=True)
class Phi(Operation):
    """SSA φ-node: at a control-flow join, writes `target` with the value
    from whichever predecessor actually arrived. `sources` is a tuple of
    (predecessor_label_name, value_from_that_predecessor) pairs.

    Lives only in SSA form. The IR stays in SSA from AST generation all the
    way through async lowering; `Function.lower_phis()` converts each Phi
    to per-edge Moves immediately before C emission. The assert in `to_c`
    fires if a Phi survives past that point.

    `target` is any `LValue` (StackVariable, ObjectField, or GlobalVariable). It is
    usually a StackVariable but async lowering can promote it to an ObjectField
    on the task-heap state object when the value spans a suspension.
    """
    target: LValue
    sources: tuple[tuple[str, RValue], ...]

    def all_params(self) -> list[RValue]:
        return [p for _, v in self.sources for p in v.flatten()] + self.target.flatten(is_reader=False)

    def rename_vars(self, renames: dict[str, str]) -> Phi:
        return dataclasses.replace(self,
            target=self.target.rename_vars(renames),
            sources=tuple((renames.get(lbl, lbl), v.rename_vars(renames)) for lbl, v in self.sources))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> Phi:
        new_target = replacer(self.target)
        # The Phi target is the value's definition site; it must remain a
        # writable location.
        if not isinstance(new_target, LValue):
            raise TypeError(f"Phi target must remain an LValue after replace_params; got {type(new_target).__name__}")
        return dataclasses.replace(self,
            target=new_target,
            sources=tuple((lbl, v.replace_params(replacer)) for lbl, v in self.sources))

    def get_live_vars(self) -> tuple[frozenset[StackVariable], frozenset[StackVariable]]:
        # Phi sources are conditional: each is consumed only on the edge
        # from its labelled predecessor. For users that need precise
        # per-edge attribution (uninit_check) we expose `.sources` directly.
        # For users that just need "is this variable live somewhere"
        # (trim, etc.) we report sources as plain reads — overly broad but
        # never wrong for liveness.
        reads: frozenset[StackVariable] = frozenset()
        for _, v in self.sources:
            reads = reads | v.get_live_vars()
        target_writes = frozenset({self.target}) if isinstance(self.target, StackVariable) else frozenset()
        target_reads = frozenset() if isinstance(self.target, StackVariable) else self.target.get_live_vars()
        return reads | target_reads, target_writes

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        raise AssertionError(
            f"Phi op reached codegen for target {self.target.name!r} — "
            f"from_ssa must lower all Phis to per-edge Moves before codegen.")

    def falls_through(self) -> bool:
        return True

    def branch_targets(self) -> tuple[str, ...]:
        return ()

    def targets(self) -> tuple[LValue, ...]:
        return (self.target,)
