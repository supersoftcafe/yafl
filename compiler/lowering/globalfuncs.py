from __future__ import annotations

import dataclasses

from codegen.application_files import ApplicationFile, each_function, scan_each_file_to_list
from codegen.param import GlobalFunction, VirtualFunction, StackVariable, StructField, NewStruct, RValue
from codegen.ops import Call, Move
from codegen.ir import Function
from langtools import group_by_key


def _fun_value_map(func: Function) -> dict[str, RValue]:
    """Single-assigned StackVariable name → source, for tracing an indirect call's
    fun_t value back to the known function it holds."""
    counts: dict[str, int] = {}
    values: dict[str, RValue] = {}
    for op in func.ops:
        for written in op.get_live_vars()[1]:
            if isinstance(op, Move):
                counts[written.name] = counts.get(written.name, 0) + 1
                values[written.name] = op.source
            else:
                counts[written.name] = counts.get(written.name, 0) + 2  # opaque
    return {n: v for n, v in values.items() if counts[n] == 1}


def _resolve_fun(rp: RValue, vmap: dict[str, RValue], depth: int = 16) -> GlobalFunction | None:
    """Chase an indirect call's fun_t expression through single-assignment
    copies (and fields of known structs) to a GlobalFunction, or None."""
    while depth > 0:
        depth -= 1
        if isinstance(rp, GlobalFunction):
            return rp
        if isinstance(rp, StackVariable):
            nxt = vmap.get(rp.name)
            if nxt is None:
                return None
            rp = nxt
            continue
        if isinstance(rp, StructField):
            base = rp.struct
            if isinstance(base, StackVariable):
                base = vmap.get(base.name)
            if isinstance(base, NewStruct):
                val = next((v for n, v in base.values if n == rp.field), None)
                if val is not None:
                    rp = val
                    continue
            return None
        return None
    return None


def __optimize_call(call: Call, slots: dict[str, list[str]], vmap: dict[str, RValue]) -> Call:
    func_expr = call.function
    if isinstance(func_expr, VirtualFunction):
        globals = slots[func_expr.name]
        if len(globals) == 1:
            global_function = GlobalFunction(globals[0], func_expr.object)
            return dataclasses.replace(call, function=global_function)
    # An indirect fun_t call whose value traces to one known function — e.g.
    # the array fill loop calling its init closure — becomes a direct call,
    # which the inliner can then absorb (an indirect call inside a loop
    # blocks clang's vectoriser outright).
    elif isinstance(func_expr, (StackVariable, StructField)):
        resolved = _resolve_fun(func_expr, vmap)
        if resolved is not None:
            return dataclasses.replace(call, function=resolved)
    return call

def __optimize_function_calls(func: Function, slots: dict[str, list[str]]) -> Function:
    vmap = _fun_value_map(func)
    ops = tuple((__optimize_call(op, slots, vmap) if isinstance(op, Call) else op) for op in func.ops)
    return dataclasses.replace(func, ops=ops)


# Convert call sites to Call of GlobalFunction where possible
# - If the slot only ever has one implementing function
# - If an indirect fun_t call's value traces to a single known function
def discover_global_function_calls(files: list[ApplicationFile]) -> list[ApplicationFile]:
    # Slot name -> implementing function names, across every file's objects.
    all_slots = scan_each_file_to_list(files, lambda application: [
        slot for entity in application.objects.values() for slot in entity.functions])
    slots = group_by_key(all_slots, lambda slot: slot[0], lambda group: [function for _, function in group])
    return each_function(files, lambda function: __optimize_function_calls(function, slots))
