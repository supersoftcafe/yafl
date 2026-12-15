from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Callable, Any
from pathlib import Path

from codegen.tools import mangle_name

from codegen.perfecthash import create_perfect_lookups
from codegen.ir import Function, Global, Object
from codegen.typedecl import DataPointer, FunctionPointer, Struct, Type, Void


def _c_string(text: str) -> str:
    """`text` as a C string literal: backslashes and quotes escaped."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _gen_function_ids(global_ids: dict[str, int]) -> str:
    if not global_ids: return ""
    entries = ",".join("\n    __FUNCTION_ID__" + mangle_name(name) + f" = rotate_function_id({id})"
                       for name, id in global_ids.items())
    return "enum {" + entries + "\n};\n"


# Bytes of function bodies per chunk of the split-compile text (see gen()).
_UNIT_CHUNK_BYTES = 256 * 1024


def _chunks(items: list[str], limit: int) -> list[list[str]]:
    """Consecutive runs of `items`, each closed once it reaches `limit` bytes of UTF-8."""
    out: list[list[str]] = []
    run: list[str] = []
    size = 0
    for item in items:
        run.append(item)
        size += len(item.encode("utf-8"))
        if size >= limit:
            out.append(run)
            run, size = [], 0
    if run:
        out.append(run)
    return out


# Aggregates all application data for code generation
@dataclass
class Application:
    functions: dict[str, Function] = field(default_factory=dict)
    objects: dict[str, Object] = field(default_factory=dict)
    globals: dict[str, Global] = field(default_factory=dict)
    union_discriminators: dict[str, int] = field(default_factory=dict)  # as_unique_id_str() → global discriminator ID
    headers: tuple[str, ...] = ("yafl.h",)  # headers to #include; yafl.h is the runtime baseline, libraries append theirs
    profile: bool = False                   # --profile: instrument every function and emit the descriptor table

    def __post_init__(self):
        self.__type_cache: dict[Type, tuple[str, str]] = {}
        self.__typedefs: list[str] = []
        self.__forwards: list[str] = []
        self.__vtables: list[str] = []
        self.__variables: list[str] = []
        self.__functions: list[str] = []
        self.__gc_roots: list[str] = []


    def __gen_function(self, name: str, f: Function, prof_id: int | None = None):
        # Functions arrive cleaned (lowering/cleanup.py: Phis lowered, the
        # cleanup chain applied). --profile instrumentation goes in here,
        # after it, so nothing can merge, move or delete the enter/leave
        # pairing (CSE would otherwise be entitled to coalesce identical
        # leaves).
        if prof_id is not None:
            f = f.instrument_profile(prof_id)
        self.__forwards.append(f.to_c_prototype(self.__type_cache))
        self.__functions.append(f.to_c_implement(self.__type_cache))

    def __gen_object(
            self, name: str, o: Object,
            global_ids: dict[str, int],
            vtable_sizes: dict[str, int]):
        type_cache = self.__type_cache

        # Build up the hashed vtable
        default_entry = {"i": -1, "f": "(void*)&abort_on_vtable_lookup"}
        vtable_size = vtable_sizes[name]
        vtable_array = [default_entry] * vtable_size
        for slot_id, target in o.functions:
            id = global_ids[slot_id]
            index = id & (vtable_size-1)
            while vtable_array[index]["i"] != -1:
                index += 1
                if index >= len(vtable_array):
                    vtable_array.append(default_entry)
            vtable_array[index] = {"i": f"__FUNCTION_ID__{mangle_name(slot_id)}", "f": f"(void*)&{mangle_name(target)}"}

        # Ensure last entry is empty as a final catch-all
        if vtable_array[-1]["i"] != -1:
            vtable_array.append(default_entry)

        mangled_name = mangle_name(name)
        implements_array = [f"obj_{mangle_name(e)}" for e in o.extends]
        implements_str = ", ".join(implements_array)
        vtable_str = ",".join(f"\n        {{ .i = {entry['i']}, .f = {entry['f']} }}" for entry in vtable_array)

        self.__typedefs.append(f"{o.comment_line}typedef {o.fields.declare(type_cache)} ALIGNED {mangled_name}_t;\n")
        obj_size_str = o.get_object_size(type_cache)
        arr_el_size_str = o.get_array_el_size(type_cache)
        arr_len_offset_str = o.get_array_length_offset(type_cache)
        arr_cap_offset_str = o.get_array_capacity_offset(type_cache)
        ptr_mask_str = o.get_pointer_mask(type_cache)
        arr_el_ptr_mask_str = o.get_array_pointer_mask(type_cache)

        # Objects wider than 64 slots carry the rest of their pointer map in
        # a static window array next to the vtable (window 0 duplicates the
        # inline word; extra all-zero windows from the conservative count are
        # skipped by the walkers).
        nwindows = o.get_pointer_mask_window_count()
        masks_init = ""
        if nwindows > 1:
            masks_name = f"pmasks_{mangled_name}"
            windows_str = ",\n    ".join(o.get_pointer_mask_window(w) for w in range(nwindows))
            self.__variables.append(
                f"{o.comment_line}static const ptr_mask_t {masks_name}[{nwindows}] = {{\n    {windows_str}\n}};\n")
            masks_init = (f"    .object_pointer_masks = {masks_name},\n"
                          f"    .object_pointer_mask_words = {nwindows},\n")

        self.__forwards.append(f"{o.comment_line}extern vtable_t* const obj_{mangled_name};\n")
        self.__variables.append(
            f"{o.comment_line}vtable_t* const obj_{mangle_name(name)} = VTABLE_DECLARE({len(vtable_array)}){{\n" +
            f"    .object_size = {obj_size_str},\n"
            f"    .array_el_size = {arr_el_size_str},\n"
            f"    .functions_mask = rotate_function_id({vtable_size-1}),\n"
            f"    .object_pointer_locations = {ptr_mask_str},\n"
            f"    .array_el_pointer_locations = {arr_el_ptr_mask_str},\n" + masks_init +
            f"    .array_len_offset = {arr_len_offset_str},\n"
            f"    .array_cap_offset = {arr_cap_offset_str},\n"
            f"    .is_mutable = {1 if o.is_mutable else 0},\n"
            f"    .discriminator = {o.discriminator},\n"
            f"    .name = \"{name}\",\n"
            f"    .implements_array = VTABLE_IMPLEMENTS({len(implements_array)}, {implements_str}),\n"
            f"    .lookup = {{ {vtable_str} }},\n"
            f"}};\n")

    def __objects_in_extends_order(self) -> list[tuple[str, "Object"]]:
        """Objects ordered so that everything an object `extends` is emitted
        before it. A vtable's `.implements_array` reads the interface
        objects' `obj_*` const-pointer VALUES inside a static initializer;
        clang only treats that as a constant expression once the referenced
        definition has been seen, so a use-before-definition is a compile
        error ("initializer element is not a compile-time constant").
        Depth-first over `extends` with the original insertion order as the
        tie-break — deterministic, no hash-order dependence."""
        emitted: set[str] = set()
        ordered: list[tuple[str, Object]] = []

        def visit(name: str) -> None:
            if name in emitted:
                return
            # Pre-mark so extends cycles terminate; this also covers parents
            # not in the registry (foreign/extern vtables), which are marked
            # and skipped rather than emitted.
            emitted.add(name)
            o = self.objects.get(name)
            if o is None:
                return
            for parent in o.extends:
                visit(parent)
            ordered.append((name, o))

        for name in self.objects:
            visit(name)
        return ordered

    def __gen_global(self, name: str, g: Global):
        self.__forwards.append(g.to_c_prototype(self.__type_cache))
        self.__variables.append(g.to_c_implement(self.__type_cache))
        if not g.object_name and g.lazy_init_function is not None:
            # Old-style lazy global: the value lives directly in the
            # global's slot.  Register the slot itself.
            self.__gc_roots.extend(g.type.get_pointer_paths(g.to_c_name()))
        elif g.object_name and g.init is not None:
            # Static class-instance global (`[lazy]` global lowers here):
            # the actual storage is `<name>_data`, a static struct whose
            # individual fields hold heap pointers the GC must trace.
            # `<name>` is just `(object_t*)&<name>_data` and points at
            # static memory the GC rejects — register the in-struct
            # pointer-field addresses instead.  Skip the leading vtable
            # `type` field (`Object.get_pointer_mask` applies the same
            # exclusion for the live-object scan).
            #
            # INTERNED STRING LITERALS are not roots: compile-time
            # constants whose bytes live in .data, never written after
            # static initialisation — they alone put thousands of dead
            # roots into EVERY cycle's scan (measured: 29% of a
            # self-compile in the root callback). NOTE: pruning ALL
            # frozen statics (no lazy hook) broke the runtime — some
            # non-string static does hold a heap pointer; tracked
            # separately before widening this.
            if g.lazy_init_function is None and name.startswith("$strings::"):
                return
            cls = self.objects.get(g.object_name)
            if cls is not None and len(cls.fields.fields) > 1:
                trailing = Struct(cls.fields.fields[1:])
                self.__gc_roots.extend(
                    trailing.get_pointer_paths(f"{g.to_c_name()}_data"))

    def __declare_roots(self) -> str:
        # Cast each `&<path>` to `(object_t**)` so paths into fun_t's
        # `.o` (typed `void*`) accept the declare signature too — paths
        # already typed `object_t**` (the common case) are identity-cast.
        declarations = ";\n    ".join([f"declare((object_t**)&{r})" for r in self.__gc_roots])
        return (f"static roots_declaration_func_t _previous_declare_roots;\n"
                f"static void _declare_roots(void(*declare)(object_t**)) {{\n"
                f"    _previous_declare_roots(declare);\n"
                f"    {declarations};\n"
                f"}}\n")

    def __gen_prof_table(self, prof_ids: dict[str, int]) -> str:
        """--profile: the id -> (name, file, line) descriptor table handed to
        yafl_prof_init. Ordered by id (the dict preserves numbering order)."""
        rows = ",\n".join(
            f"    {{ {_c_string(name)}, {_c_string(function.source_file)}, {function.source_line} }}"
            for name, function in ((name, self.functions[name]) for name in prof_ids))
        return (f"static const yafl_prof_fn_t yafl_prof_fns[{len(prof_ids)}] = {{\n"
                f"{rows}\n"
                f"}};\n")

    def __declare_main(self, has_holders: bool, has_values: bool) -> str:
        # --profile: init BEFORE thread_start, so the profiler precedes every
        # worker registration and every instrumented call.
        n_prof = sum(1 for f in self.functions.values() if not f.foreign_symbol)
        prof_init = (f"    yafl_prof_init(yafl_prof_fns, {n_prof}u);\n"
                     if self.profile else "")
        # The lazy values' holders and names likewise, before any worker looks
        # for a value that waits for itself.
        register_holders = (
            "    lazy_register_holders(yafl_lazy_holders, sizeof yafl_lazy_holders / sizeof yafl_lazy_holders[0]);\n"
            if has_holders else "")
        register_values = (
            "    lazy_register_values(yafl_lazy_values, sizeof yafl_lazy_values / sizeof yafl_lazy_values[0]);\n"
            if has_values else "")
        return ("int main(int argc, char** argv) {\n"
                "    _yafl_argc = argc;\n"
                "    _yafl_argv = argv;\n"
                f"{prof_init}"
                f"{register_holders}"
                f"{register_values}"
                "    _previous_declare_roots = add_roots_declaration_func(_declare_roots);\n"
                "    thread_start(__entrypoint__);\n"
                "    return 0;\n"
                "}\n")

    def gen(self, just_testing = False) -> list[str]:
        entry_point_name = "__entrypoint__"
        if entry_point_name not in self.functions:
            raise ValueError(f"A function called '{entry_point_name}' is required")
        ep = self.functions[entry_point_name]
        if ep.params != Struct( fields = ( ("this", DataPointer()), ("$continuation", FunctionPointer())) ):
            raise ValueError(f"Function '{entry_point_name}' is required to take a single 'this' parameter only")
        if ep.result != Void():
            raise ValueError(f"Function '{entry_point_name}' is required to return Void")

        vtables = {name: [signature for signature, _ in o.functions]
                   for name, o in self.objects.items() if not o.is_foreign}
        global_ids, vtable_sizes = create_perfect_lookups(vtables)

        # --profile: number the non-foreign functions 0..N-1 in emission order
        # (ASCII-sorted by yafl name — the final trim rebuilt the dict sorted,
        # so ids are deterministic). Foreign functions have no body to
        # instrument and no descriptor.
        prof_ids: dict[str, int] | None = None
        if self.profile:
            prof_ids = {name: i for i, name in enumerate(
                name for name, f in self.functions.items() if not f.foreign_symbol)}

        for name, f in self.functions.items():
            if f.foreign_symbol:
                self.__forwards.append(f.to_c_extern(self.__type_cache))
            else:
                self.__gen_function(name, f, prof_ids[name] if prof_ids is not None else None)
        for name, o in self.__objects_in_extends_order():
            if not o.is_foreign:
                self.__gen_object(name, o, global_ids, vtable_sizes)
        for name, g in self.globals.items():
            self.__gen_global(name, g)

        # The descriptor table is appended AFTER the emission loops: the lazy
        # struct_anon numbering is settled by then, and the table itself uses
        # only named C types so it can never touch the type cache.
        if prof_ids is not None:
            self.__variables.append(self.__gen_prof_table(prof_ids))
        # The lazy machinery's tables (yafllib lazy.c): the functions that
        # resume a suspended stub initialiser, `lazy_initialise$<T>$async`, by which
        # the runtime finds a lazy value that waits for itself; and each
        # value's initialiser, with the value's name as written and where it is
        # declared, by which it names one.
        holders = [mangle_name(name) for name, function in self.functions.items()
                   if name.startswith("lazy_initialise$") and name.endswith("$async") and not function.foreign_symbol]
        values = [(mangle_name(name), function) for name, function in self.functions.items()
                  if function.lazy_value and not name.endswith("$async") and not function.foreign_symbol]
        if holders:
            rows = ",\n".join(f"    (const void*){symbol}" for symbol in holders)
            self.__variables.append(f"static const void* const yafl_lazy_holders[] = {{\n{rows}\n}};\n")
        if values:
            rows = ",\n".join(
                f"    {{ (const void*){symbol}, {_c_string(function.lazy_value)}, "
                f"{_c_string(function.source_file)}, {function.source_line} }}"
                for symbol, function in values)
            self.__variables.append(f"static const lazy_value_t yafl_lazy_values[] = {{\n{rows}\n}};\n")

        # Generated code is held to -Wall -Wextra -Werror, but two warning
        # families are inherent to the lowering and not defects (verified):
        #  - the async state-machine promotes live values to the heap state
        #    object, leaving the function-scope locals unused; side-effecting
        #    calls are anchored through a discarded result var (unused-*);
        #  - aggregates are zero-initialised with the universal `{0}` idiom
        #    (missing-braces).
        # These are silenced here (recognised by both gcc and clang); genuine
        # emit-quality issues are fixed in codegen, not suppressed.
        diagnostics = "\n".join(f'#pragma GCC diagnostic ignored "{w}"' for w in (
            "-Wunused-variable", "-Wunused-but-set-variable",
            "-Wunused-parameter", "-Wunused-const-variable", "-Wmissing-braces"))

        # The text is ONE translation unit that can also be compiled as K
        # (clang -DYAFL_UNITS=K -DYAFL_UNIT=i, once per i): the header section
        # is shared, the data (vtables, globals, roots, main) belongs to unit
        # 0, and the function bodies come in fixed-size chunks dealt round
        # robin across the units. Without the defines every guard is true and
        # the file is the whole program. Chunk size is a property of the
        # text, not of K, so the text is the same however it is compiled.
        #
        # The output is a flat list of modest fragments, never one giant
        # string: the caller streams them to its sink in order. The join
        # shape ("\n" within a section, "\n\n" between sections) is encoded
        # as explicit separator elements so the concatenation of the parts is
        # byte-identical to a single join. This exists for the
        # bootstrap port's benefit — assembling the whole text needed one
        # ~83MB contiguous allocation at the end of a compiler-sized run —
        # and the reference mirrors the shape per the parity rule.
        sections: list[list[str]] = [
            [f"#include <{h}>" for h in self.headers],
            [diagnostics],
            [_gen_function_ids(global_ids)],
            [declaration for name, declaration in self.__type_cache.values()],
            list(self.__typedefs),
            list(self.__forwards),
            ["#if !defined(YAFL_UNITS) || YAFL_UNIT == 0"],
            list(self.__vtables),
            list(self.__variables),
            [self.__declare_roots()],
            [self.__declare_main(bool(holders), bool(values))],
            ["#endif"],
        ]
        parts: list[str] = []
        for si, items in enumerate(sections):
            if si:
                parts.append("\n\n")
            for ii, item in enumerate(items):
                if ii:
                    parts.append("\n")
                parts.append(item)
        for ci, chunk in enumerate(_chunks(self.__functions, _UNIT_CHUNK_BYTES)):
            parts.append(f"\n\n#if !defined(YAFL_UNITS) || {ci} % YAFL_UNITS == YAFL_UNIT\n")
            parts.append("\n".join(chunk))
            parts.append("\n#endif")
        return parts
