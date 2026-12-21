from __future__ import annotations

from dataclasses import dataclass, field

from codegen.tools import mangle_name

from codegen.perfecthash import create_perfect_lookups
from codegen.ir import Function, Global, Object
from codegen.typedecl import DataPointer, FunctionPointer, Struct, Type, Void



def _gen_function_ids(global_ids: dict[str, int]) -> str:
    if not global_ids: return ""
    entries = ",".join("\n    __FUNCTION_ID__" + mangle_name(name) + f" = rotate_function_id({id})"
                       for name, id in global_ids.items())
    return "enum {" + entries + "\n};\n"


# Generated code is held to -Wall -Wextra -Werror, but two warning families
# are inherent to the lowering and not defects (verified):
#  - the async state-machine promotes live values to the heap state object,
#    leaving the function-scope locals unused; side-effecting calls are
#    anchored through a discarded result var (unused-*);
#  - aggregates are zero-initialised with the universal `{0}` idiom
#    (missing-braces).
# These are silenced here (recognised by both gcc and clang); genuine
# emit-quality issues are fixed in codegen, not suppressed.
_DIAGNOSTICS = "\n".join(f'#pragma GCC diagnostic ignored "{w}"' for w in (
    "-Wunused-variable", "-Wunused-but-set-variable",
    "-Wunused-parameter", "-Wunused-const-variable", "-Wmissing-braces"))


@dataclass
class Application:
    """One file's functions, objects and globals, or the whole program's
    (codegen/application_files.py)."""
    functions: dict[str, Function] = field(default_factory=dict)
    objects: dict[str, Object] = field(default_factory=dict)
    globals: dict[str, Global] = field(default_factory=dict)


@dataclass(frozen=True)
class _Vtable:
    """An object's vtable: what it extends, which must come before it, and
    its C (a pointer-mask window array, then the VTABLE_DECLARE)."""
    extends: tuple[str, ...]
    texts: list[str]


@dataclass(frozen=True)
class _FileC:
    """One file's C, in the categories the merge treats differently. Its
    struct shapes' declarations (`types`) are shared: a shape is named after
    its body, so one the files share has the same declaration in each, and is
    declared once. Its vtables are ordered by `extends` across every file. The
    rest is appended in file order."""
    types: list[str]
    typedefs: list[str]
    forwards: list[str]
    vtables: dict[str, _Vtable]
    variables: list[str]
    roots: list[str]
    functions: list[str]


def gen(applications: list[Application], headers: tuple[str, ...], profile: bool) -> list[str]:
    """The C text of the program, its files' applications in file order. Each
    file's C is made on its own, then merged.

    The text is ONE translation unit that can also be compiled as K (clang
    -DYAFL_UNITS=K -DYAFL_UNIT=i, once per i): the header sections are shared,
    the data (vtables, globals, roots, main) belongs to unit 0, and each
    file's function bodies go whole to one unit, the files dealt round robin.
    Without the defines every guard is true and the file is the whole program.

    The output is a flat list of modest fragments, never one giant string: the
    caller streams them to its sink in order. The join shape ("\n" within a
    section, "\n\n" between sections) is encoded as explicit separator
    elements so the concatenation of the parts is byte-identical to a single
    join. This exists for the bootstrap port's benefit — assembling the whole
    text needed one ~83MB contiguous allocation at the end of a compiler-sized
    run — and the reference mirrors the shape per the parity rule."""
    _check_each_name_in_one_file(applications)
    functions = {name: function for application in applications for name, function in application.functions.items()}
    objects = {name: entity for application in applications for name, entity in application.objects.items()}
    _check_entry_point(functions)

    vtables = {name: [signature for signature, _ in entity.functions]
               for name, entity in objects.items() if not entity.is_foreign}
    global_ids, vtable_sizes = create_perfect_lookups(vtables)

    # --profile: number the non-foreign functions 0..N-1 in emission order,
    # file by file. Foreign functions have no body to instrument and no
    # descriptor.
    profile_ids: dict[str, int] | None = None
    if profile:
        profile_ids = {name: i for i, name in enumerate(
            name for name, function in functions.items() if not function.foreign_symbol)}

    files = [_FileEmitter(objects, global_ids, vtable_sizes, profile_ids).emit(application)
             for application in applications]

    types = list(dict.fromkeys(declaration for file in files for declaration in file.types))
    all_vtables = {name: vtable for file in files for name, vtable in file.vtables.items()}
    variables = ([text for name in _in_extends_order(all_vtables) for text in all_vtables[name].texts]
                 + [variable for file in files for variable in file.variables])
    # The descriptor table comes after the files' variables, and uses only
    # named C types, so it never touches a type cache.
    if profile_ids is not None:
        variables.append(_gen_profile_table(functions, profile_ids))

    sections: list[list[str]] = [
        [f"#include <{header}>" for header in headers],
        [_DIAGNOSTICS],
        [_gen_function_ids(global_ids)],
        types,
        [typedef for file in files for typedef in file.typedefs],
        [forward for file in files for forward in file.forwards],
        ["#if !defined(YAFL_UNITS) || YAFL_UNIT == 0"],
        variables,
        [_declare_roots([root for file in files for root in file.roots])],
        [_declare_main(functions, profile)],
        ["#endif"],
    ]
    parts: list[str] = []
    for section_index, items in enumerate(sections):
        if section_index:
            parts.append("\n\n")
        for item_index, item in enumerate(items):
            if item_index:
                parts.append("\n")
            parts.append(item)
    bodies = [file.functions for file in files if file.functions]
    for unit, file_bodies in enumerate(bodies):
        parts.append(f"\n\n#if !defined(YAFL_UNITS) || {unit} % YAFL_UNITS == YAFL_UNIT\n")
        parts.append("\n".join(file_bodies))
        parts.append("\n#endif")
    return parts


def _check_each_name_in_one_file(applications: list[Application]) -> None:
    """A name held by two files is a compiler bug: each file would declare
    it, and the program view keeps only one. Stop here, naming the files,
    rather than let the C compiler reject a duplicate declaration."""
    file_of: dict[str, int] = {}
    errors: list[str] = []
    for position, application in enumerate(applications):
        for kind in (application.functions, application.objects, application.globals):
            for name in kind:
                # A function and an object of one file may share a name (a
                # lambda and its closure class).
                if file_of.setdefault(name, position) != position:
                    errors.append(f"compiler bug: '{name}' is in files {file_of[name]} and {position}")
    if errors:
        raise ValueError("\n".join(errors))


def _check_entry_point(functions: dict[str, Function]) -> None:
    entry_point_name = "__entrypoint__"
    if entry_point_name not in functions:
        raise ValueError(f"A function called '{entry_point_name}' is required")
    entry_point = functions[entry_point_name]
    if entry_point.params != Struct( fields = ( ("this", DataPointer()), ("$continuation", FunctionPointer())) ):
        raise ValueError(f"Function '{entry_point_name}' is required to take a single 'this' parameter only")
    if entry_point.result != Void():
        raise ValueError(f"Function '{entry_point_name}' is required to return Void")


def _in_extends_order(vtables: dict[str, _Vtable]) -> list[str]:
    """The vtables' names ordered so that everything a vtable `extends` comes
    before it, in whichever file. A vtable's `.implements_array` reads the
    interface objects' `obj_*` const-pointer VALUES inside a static
    initializer; clang only treats that as a constant expression once the
    referenced definition has been seen, so a use-before-definition is a
    compile error ("initializer element is not a compile-time constant").
    Depth-first over `extends` with file order as the tie-break —
    deterministic, no hash-order dependence."""
    emitted: set[str] = set()
    ordered: list[str] = []

    def visit(name: str) -> None:
        if name in emitted:
            return
        # Pre-mark so extends cycles terminate; this also covers parents
        # with no vtable here (foreign objects), which are marked and
        # skipped rather than emitted.
        emitted.add(name)
        vtable = vtables.get(name)
        if vtable is None:
            return
        for parent in vtable.extends:
            visit(parent)
        ordered.append(name)

    for name in vtables:
        visit(name)
    return ordered


def _declare_roots(roots: list[str]) -> str:
    # Cast each `&<path>` to `(object_t**)` so paths into fun_t's
    # `.o` (typed `void*`) accept the declare signature too — paths
    # already typed `object_t**` (the common case) are identity-cast.
    declarations = ";\n    ".join([f"declare((object_t**)&{root})" for root in roots])
    return (f"static roots_declaration_func_t _previous_declare_roots;\n"
            f"static void _declare_roots(void(*declare)(object_t**)) {{\n"
            f"    _previous_declare_roots(declare);\n"
            f"    {declarations};\n"
            f"}}\n")


def _gen_profile_table(functions: dict[str, Function], profile_ids: dict[str, int]) -> str:
    """--profile: the id -> (name, file, line) descriptor table handed to
    yafl_prof_init. Ordered by id (the dict preserves numbering order)."""
    def c_string(text: str) -> str:
        return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
    rows = ",\n".join(
        f"    {{ {c_string(name)}, {c_string(functions[name].source_file)}, {functions[name].source_line} }}"
        for name in profile_ids)
    return (f"static const yafl_prof_fn_t yafl_prof_fns[{len(profile_ids)}] = {{\n"
            f"{rows}\n"
            f"}};\n")


def _declare_main(functions: dict[str, Function], profile: bool) -> str:
    # --profile: init BEFORE thread_start, so the profiler precedes every
    # worker registration and every instrumented call.
    profiled = sum(1 for function in functions.values() if not function.foreign_symbol)
    profile_init = (f"    yafl_prof_init(yafl_prof_fns, {profiled}u);\n"
                 if profile else "")
    return ("int main(int argc, char** argv) {\n"
            "    _yafl_argc = argc;\n"
            "    _yafl_argv = argv;\n"
            f"{profile_init}"
            "    _previous_declare_roots = add_roots_declaration_func(_declare_roots);\n"
            "    thread_start(__entrypoint__);\n"
            "    return 0;\n"
            "}\n")


class _FileEmitter:
    """Makes one file's C (_FileC), through a type cache of its own. `objects`
    is every file's, for a static instance's class; `global_ids` and
    `vtable_sizes` are the program's vtable hashing, and `profile_ids` its
    --profile numbering."""
    def __init__(self, objects: dict[str, Object], global_ids: dict[str, int], vtable_sizes: dict[str, int],
                 profile_ids: dict[str, int] | None):
        self.__objects = objects
        self.__global_ids = global_ids
        self.__vtable_sizes = vtable_sizes
        self.__profile_ids = profile_ids
        self.__type_cache: dict[Type, tuple[str, str]] = {}
        self.__typedefs: list[str] = []
        self.__forwards: list[str] = []
        self.__vtables: dict[str, _Vtable] = {}
        self.__variables: list[str] = []
        self.__functions: list[str] = []
        self.__gc_roots: list[str] = []

    def emit(self, application: Application) -> _FileC:
        for name, function in application.functions.items():
            if function.foreign_symbol:
                self.__forwards.append(function.to_c_extern(self.__type_cache))
            else:
                self.__gen_function(name, function,
                                    self.__profile_ids[name] if self.__profile_ids is not None else None)
        for name, entity in application.objects.items():
            if not entity.is_foreign:
                self.__gen_object(name, entity)
        for name, global_ in application.globals.items():
            self.__gen_global(name, global_)
        return _FileC([declaration for _name, declaration in self.__type_cache.values()], self.__typedefs,
                     self.__forwards, self.__vtables, self.__variables, self.__gc_roots, self.__functions)

    def __gen_function(self, name: str, function: Function, profile_id: int | None = None):
        # Functions arrive cleaned (lowering/cleanup.py: Phis lowered, the
        # cleanup chain applied). --profile instrumentation goes in here,
        # after it, so nothing can merge, move or delete the enter/leave
        # pairing (CSE would otherwise be entitled to coalesce identical
        # leaves).
        if profile_id is not None:
            function = function.instrument_profile(profile_id)
        self.__forwards.append(function.to_c_prototype(self.__type_cache))
        self.__functions.append(function.to_c_implement(self.__type_cache))

    def __gen_object(self, name: str, entity: Object):
        type_cache = self.__type_cache
        global_ids = self.__global_ids
        vtable_sizes = self.__vtable_sizes
        texts: list[str] = []

        # Build up the hashed vtable
        default_entry = {"i": -1, "f": "(void*)&abort_on_vtable_lookup"}
        vtable_size = vtable_sizes[name]
        vtable_array = [default_entry] * vtable_size
        for slot_id, target in entity.functions:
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
        implements_array = [f"obj_{mangle_name(e)}" for e in entity.extends]
        implements_str = ", ".join(implements_array)
        vtable_str = ",".join(f"\n        {{ .i = {entry['i']}, .f = {entry['f']} }}" for entry in vtable_array)

        self.__typedefs.append(
            f"{entity.comment_line}typedef {entity.fields.declare(type_cache)} ALIGNED {mangled_name}_t;\n")
        obj_size_str = entity.get_object_size(type_cache)
        arr_el_size_str = entity.get_array_el_size(type_cache)
        arr_len_offset_str = entity.get_array_length_offset(type_cache)
        arr_cap_offset_str = entity.get_array_capacity_offset(type_cache)
        ptr_mask_str = entity.get_pointer_mask(type_cache)
        arr_el_ptr_mask_str = entity.get_array_pointer_mask(type_cache)

        # Objects wider than 64 slots carry the rest of their pointer map in
        # a static window array next to the vtable (window 0 duplicates the
        # inline word; extra all-zero windows from the conservative count are
        # skipped by the walkers).
        nwindows = entity.get_pointer_mask_window_count()
        masks_init = ""
        if nwindows > 1:
            masks_name = f"pmasks_{mangled_name}"
            windows_str = ",\n    ".join(entity.get_pointer_mask_window(w) for w in range(nwindows))
            texts.append(
                f"{entity.comment_line}static const ptr_mask_t {masks_name}[{nwindows}] = {{\n    {windows_str}\n}};\n")
            masks_init = (f"    .object_pointer_masks = {masks_name},\n"
                          f"    .object_pointer_mask_words = {nwindows},\n")

        self.__forwards.append(f"{entity.comment_line}extern vtable_t* const obj_{mangled_name};\n")
        texts.append(
            f"{entity.comment_line}vtable_t* const obj_{mangle_name(name)} = VTABLE_DECLARE({len(vtable_array)}){{\n" +
            f"    .object_size = {obj_size_str},\n"
            f"    .array_el_size = {arr_el_size_str},\n"
            f"    .functions_mask = rotate_function_id({vtable_size-1}),\n"
            f"    .object_pointer_locations = {ptr_mask_str},\n"
            f"    .array_el_pointer_locations = {arr_el_ptr_mask_str},\n" + masks_init +
            f"    .array_len_offset = {arr_len_offset_str},\n"
            f"    .array_cap_offset = {arr_cap_offset_str},\n"
            f"    .is_mutable = {1 if entity.is_mutable else 0},\n"
            f"    .discriminator = {entity.discriminator},\n"
            f"    .name = \"{name}\",\n"
            f"    .implements_array = VTABLE_IMPLEMENTS({len(implements_array)}, {implements_str}),\n"
            f"    .lookup = {{ {vtable_str} }},\n"
            f"}};\n")
        self.__vtables[name] = _Vtable(entity.extends, texts)

    def __gen_global(self, name: str, global_: Global):
        self.__forwards.append(global_.to_c_prototype(self.__type_cache))
        self.__variables.append(global_.to_c_implement(self.__type_cache))
        if not global_.object_name and global_.lazy_init_function is not None:
            # Old-style lazy global: the value lives directly in the
            # global's slot.  Register the slot itself.
            self.__gc_roots.extend(global_.type.get_pointer_paths(global_.to_c_name()))
        elif global_.object_name and global_.init is not None:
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
            if global_.lazy_init_function is None and name.startswith("$strings::"):
                return
            owner = self.__objects.get(global_.object_name)
            if owner is not None and len(owner.fields.fields) > 1:
                trailing = Struct(owner.fields.fields[1:])
                self.__gc_roots.extend(
                    trailing.get_pointer_paths(f"{global_.to_c_name()}_data"))

