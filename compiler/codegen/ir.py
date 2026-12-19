from __future__ import annotations

import dataclasses
from enum import Enum
from typing import Callable, Any
from dataclasses import dataclass, field
from codegen.tools import mangle_name, to_pointer_mask, to_pointer_mask_window

from codegen.ops import Operation, Move, Call, Jump, JumpIf, Return, ReturnVoid, Label, Phi, ProfileEnter, ProfileLeave

import codegen.typedecl as t
import codegen.param as p

# What the `[inline]` attribute asks of the inliners. EARLY (bare `[inline]`) is
# a structural hint: the AST inliner takes the function at every level regardless
# of size, so lambdas handed to it (e.g. to `?>`) are beta-reduced rather than
# lifted to closures; the codegen inliner treats it as AUTO. ALWAYS
# (`[inline(always)]`) makes the codegen inliner inline at every call site
# regardless of size, at -O3 only, so a chain of marked functions fuses into its
# consumer (pre-async). NEVER (`[inline(never)]`) keeps every call a call, size
# rule included.
class InlineMode(Enum):
    AUTO = "auto"
    EARLY = "early"
    ALWAYS = "always"
    NEVER = "never"


@dataclass(frozen=True)
class Function:
    name: str
    params: t.Struct            # First parameter must be DataPointer and must be named 'this'
    result: t.Type
    stack_vars: t.Struct
    ops: tuple[Operation, ...]
    comment: str = ""
    foreign_symbol: str | None = None
    sync: bool = False
    tail: bool = False          # `[tail]`: queue-dispatch trampoline lowering applies.
    bypass_async: bool = False  # Skip async_lower; ops are already in their final hand-crafted form.
    inline: InlineMode = InlineMode.AUTO  # the `[inline]` attribute (InlineMode above)
    future: bool = False        # `[future]`: the body runs on a worker; a call answers with a task
                                # (lowering/future_functions.py). Never inlined: the body is the unit.
    source_file: str = ""       # --profile descriptors; "" / 0 for synthesised functions
    source_line: int = 0        # (their names self-describe: $async, lazy_*, __entrypoint__).
    # How many static globals literal discovery and static promotion have made
    # from this function, so the next continues from there: they are named
    # after the function (`$si$<digest of its name>$N`), not numbered across
    # the program, so no function waits on another. Bookkeeping, not identity.
    statics_made: int = field(default=0, compare=False)

    def __post_init__(self):
        if len(self.params.fields) == 0:
            raise ValueError("Functions require a first parameter")
        name, field_type = self.params.fields[0]
        if not isinstance(field_type, t.DataPointer):
            raise ValueError("First parameter to a function must be a DataPointer")

    def __declare_vars(self, type_cache: dict[t.Type, tuple[str, str]], sep: str, p: t.Struct, end: str) -> str:
        return sep.join(f'{ptype.declare(type_cache)} {mangle_name(pname)}{end}' for pname, ptype in p.fields)

    def __prototype(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return (f"NOINLINE\n"
                f"{self.result.declare(type_cache)} {mangle_name(self.name)}("
                f"{self.__declare_vars(type_cache, ', ', self.params, '')}"
                f")")

    @property
    def comment_line(self):
        return f"// {self.comment}\n" if self.comment else ""

    def to_c_extern(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        """Emit an extern declaration for the underlying C symbol, using the YAFL calling convention."""
        return (f"extern {self.result.declare(type_cache)} "
                f"{self.foreign_symbol}({self.__declare_vars(type_cache, ', ', self.params, '')});\n")

    def to_c_prototype(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"{self.comment_line}{self.__prototype(type_cache)};\n"

    def to_c_implement(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        vars_decl = self.__declare_vars(type_cache, '    ', self.stack_vars, ';\n')
        vars_section = f"    {vars_decl}\n" if vars_decl else ""
        return (f"{self.comment_line}{self.__prototype(type_cache)}\n"
                f"{{\n"
                f"{vars_section}"
                f"{''.join(op.to_c(type_cache) for op in self.ops)}"
                f"}}\n")

    def instrument_profile(self, fn_id: int) -> Function:
        """--profile: ProfileEnter first, ProfileLeave before every exit — Return,
        ReturnVoid, and musttail Call (the frame is replaced, so it leaves).
        Runs AFTER the emission cleanup chain, so no optimisation pass ever
        sees these ops and the pairing cannot be broken. Abort is deliberately
        not bracketed: abort() skips the atexit dump, nothing to balance."""
        def is_exit(op: Operation) -> bool:
            return (isinstance(op, (Return, ReturnVoid))
                    or (isinstance(op, Call) and op.musttail))
        new_ops: list[Operation] = [ProfileEnter(fn_id)]
        for op in self.ops:
            if is_exit(op):
                new_ops.append(ProfileLeave())
            new_ops.append(op)
        return dataclasses.replace(self, ops=tuple(new_ops))

    def lower_phis(self) -> Function:
        """Return a copy of this function with every `Phi` replaced by per-edge
        `Move`s on each predecessor's exit to the Phi's block. This is the
        SSA → imperative translation; it must run before any CFG-modifying
        transformation (those are Phi-unaware)."""
        new_ops = self.__lower_phis_for_emission()
        if new_ops is self.ops:
            return self
        return dataclasses.replace(self, ops=new_ops)

    def __lower_phis_for_emission(self) -> tuple[Operation, ...]:
        """Return this function's ops with every `Phi` replaced by per-edge
        `Move`s. The Phi op disappears from the emitted stream; the Moves
        are inserted on each predecessor's exit to the Phi's block.

        - For a predecessor reaching the block via `Jump(L)`: insert
          `Move(target, source)` immediately before that Jump.
        - For a fall-through edge (the op before `Label(L)` is not a
          terminator): insert the Move immediately before `Label(L)`.

        Asserts loudly on shapes the generators are expected to avoid:
          - `Phi` somewhere other than the top of a labelled block.
          - `JumpIf` targeting a Phi-containing block (would need block
            splitting to attach a conditional Move).
          - Missing source for an actual predecessor.
        """
        phis_at: dict[str, list[Phi]] = {}
        current_label: str | None = None
        in_phi_region = False
        for op in self.ops:
            if isinstance(op, Label):
                current_label = op.name
                in_phi_region = True
            elif isinstance(op, Phi):
                if not in_phi_region or current_label is None:
                    raise AssertionError(
                        f"{self.name}: Phi for target {op.target.name!r} is "
                        f"not at the top of a labelled block.")
                phis_at.setdefault(current_label, []).append(op)
            else:
                in_phi_region = False

        if not phis_at:
            return self.ops

        def source_for(phi: Phi, pred_label: str | None) -> p.RValue:
            for lbl, val in phi.sources:
                if lbl == pred_label:
                    return val
            raise AssertionError(
                f"{self.name}: Phi @ {self.__phi_target_name(phi)} expected a "
                f"source from predecessor {pred_label!r}; "
                f"sources are {[s for s, _ in phi.sources]}.")

        out: list[Operation] = []
        cur: str | None = None
        for op in self.ops:
            if isinstance(op, Phi):
                continue  # already lowered into Moves on predecessor edges

            if isinstance(op, Jump):
                for phi in phis_at.get(op.name, ()):
                    out.append(Move(phi.target, source_for(phi, cur)))
                out.append(op)

            elif isinstance(op, JumpIf):
                if op.label in phis_at:
                    raise AssertionError(
                        f"{self.name}: JumpIf(label={op.label!r}) targets a "
                        f"Phi-containing block. Generators must route through "
                        f"an intermediate branch label so the Phi sees an "
                        f"unconditional predecessor.")
                out.append(op)

            elif isinstance(op, Label):
                if op.name in phis_at and out and out[-1].falls_through():
                    for phi in phis_at[op.name]:
                        out.append(Move(phi.target, source_for(phi, cur)))
                out.append(op)
                cur = op.name

            else:
                out.append(op)

        return tuple(out)

    @staticmethod
    def __phi_target_name(phi: Phi) -> str:
        return phi.target.name if isinstance(phi.target, p.StackVariable) else "<?>"

    def replace_params(self, replacer: Callable[[p.RValue], p.RValue]) -> Function:
        return dataclasses.replace(self, ops=tuple(op.replace_params(replacer) for op in self.ops))

    def strip_unused_operations(self) -> Function:
        labels: dict[str, int] = {op.name: index for index, op in enumerate(self.ops) if isinstance(op, Label)}
        n = len(self.ops)

        def successors(index: int) -> list[int]:
            op = self.ops[index]
            fallthrough = [index + 1] if index + 1 < n and op.falls_through() else []
            return [labels[target] for target in op.branch_targets()] + fallthrough

        seen: set[int] = {0}
        worklist: list[int] = [0]
        while worklist:
            for succ in successors(worklist.pop()):
                if succ not in seen:
                    seen.add(succ)
                    worklist.append(succ)

        stripped = dataclasses.replace(self, ops=tuple(op for i, op in enumerate(self.ops) if i in seen))
        return stripped.__without_stale_phi_sources()

    def __without_stale_phi_sources(self) -> Function:
        """Drop each Phi source whose block no longer reaches the Phi's block:
        stripping unreachable ops deletes edges, and a Phi must name exactly
        its block's predecessors (lowering/ssa_validate.py)."""
        if not any(isinstance(op, Phi) for op in self.ops):
            return self
        preds = self.block_predecessors()
        ops: list[Operation] = []
        current: str | None = None
        for op in self.ops:
            if isinstance(op, Label):
                current = op.name
            elif isinstance(op, Phi):
                live = preds.get(current, set())
                kept = tuple((label, value) for label, value in op.sources if label in live)
                if len(kept) != len(op.sources):
                    op = dataclasses.replace(op, sources=kept)
            ops.append(op)
        return dataclasses.replace(self, ops=tuple(ops))

    def block_predecessors(self) -> dict[str, set[str | None]]:
        """For each labelled block, the labels of the blocks (None for the
        implicit entry block) that reach it by a branch or by falling through."""
        preds: dict[str, set[str | None]] = {}
        current: str | None = None

        def add(target: str, src: str | None) -> None:
            preds.setdefault(target, set()).add(src)

        for i, op in enumerate(self.ops):
            if isinstance(op, Label):
                prev = self.ops[i - 1] if i > 0 else None
                if prev is not None and prev.falls_through():
                    add(op.name, current)
                current = op.name
                preds.setdefault(op.name, set())
            for target in op.branch_targets():
                add(target, current)
        return preds

@dataclass(frozen=True)
class Object:
    name: str
    extends: tuple[str, ...]                # Full list of everything from which this inherits, all the way up to root
    functions: tuple[tuple[str, str], ...]  # Virtual name to global name lookup including inherited members
    fields: t.ImmediateStruct               # All fields of this and parent objects in the correct order
    length_field: str|None = None           # Name of field that is the Int(32) length
    comment: str = ""
    is_foreign: bool = False
    # True for objects MUTATED after construction (state machines, task
    # subtypes, lazy stubs). The GC places them on mutable pages,
    # which are exempt from compaction — relocating an object that is still
    # being written loses the writes that land in the stale copy. Ordinary
    # YAFL objects are immutable after construction and stay compactable.
    is_mutable: bool = False
    # True for [pinnable] objects: immutable EXCEPT inside a late pin, which
    # publishes into a write-once field. They relocate like any other
    # immutable object, so a pointer taken before a relocation reads stale
    # fields — reads therefore resolve first (lowering/pinnable_reads.py).
    is_pinnable: bool = False
    # True for [shareable] objects: [pinnable] ones whose identity nobody
    # can see, so one static may stand for every construction of a literal
    # (lowering/literal_discovery.py). Without it a [pinnable] construction
    # is built afresh by each run.
    is_shareable: bool = False
    # Globally unique discriminator id (the union/variant registry). Enum
    # variants carry their own vtables, so match dispatch reads this — once
    # per TYPE — instead of a tag byte stored in every instance. 0 for
    # objects that never appear in a dispatch.
    discriminator: int = 0
    # Name of the Int(32) field that sizes the storage past the length (a
    # [capacity] field), or None. The vtable's array_cap_offset: compaction
    # copies `length` elements and resets the capacity to the length.
    capacity_field: str|None = None

    def __post_init__(self):
        if not isinstance(self.fields, t.ImmediateStruct):
            raise ValueError("Fields parameter must be ImmediateStruct")
        if len(self.fields.fields) == 0:
            raise ValueError("Object cannot have empty fields array")
        else:
            name, field_type = self.fields.fields[0]
            if name != "type":
                raise ValueError("The first field of an object must be named 'type'")
            if not isinstance(field_type, t.DataPointer):
                raise ValueError("The first field of an object must be DataPointer")
            if any(1 for name, field_type in self.fields.fields[:-1] if isinstance(field_type, t.Array)):
                raise ValueError("An object may only have one array field and it must come last")
            name, field_type = self.fields.fields[-1]
            if isinstance(field_type, t.Array):
                if field_type.length > 0:
                    raise ValueError("The final array field must have length 0")
                if name != "array":
                    raise ValueError("The final array field must be named 'array'")
        if self.length_field is not None:
            if self.array_type is None:
                raise ValueError("Length field requires that there is an array field")
            if not any(1 for name, field_type in self.fields.fields if name == self.length_field):
                raise ValueError("Length field does not exist")
        if self.array_type is not None:
            if self.length_field is None:
                raise ValueError("Array field requires that there is a length field")

    @property
    def array_type(self) -> t.Type|None:
        f = self.fields.fields
        if len(f) > 0:
            f = f[-1][1]
            if isinstance(f, t.Array):
                return f.type
        return None

    @property
    def comment_line(self):
        return f"// {self.comment}\n" if self.comment else ""

    def __mask_fields(self) -> "t.Struct":
        # Skip the leading "type" vtable field (the GC handles it via the
        # vtable header, not through the per-object mask) and the trailing
        # array field (whose mask is computed separately).
        fields = self.fields.fields[1:]
        if self.array_type:
            fields = fields[:-1]
        return t.Struct(fields)

    def get_pointer_mask(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # Window 0 of the pointer map (slots 0..63). maskof_w rather than
        # maskof so an object whose fields pass slot 63 folds those fields to
        # 0 here and carries them in the window array instead (see
        # get_pointer_mask_window_count) — never a shift-overflow error.
        return to_pointer_mask_window(self.__mask_fields(), f"{mangle_name(self.name)}_t", 0)

    def get_pointer_mask_window_count(self) -> int:
        # 64-slot windows covering every field, counted from the object base
        # (the +1 is the leading vtable word). words_upper_bound only ever
        # overshoots, and an extra window is an all-zero mask the GC skips.
        return (1 + self.__mask_fields().words_upper_bound() + 63) // 64

    def get_pointer_mask_window(self, window: int) -> str:
        return to_pointer_mask_window(self.__mask_fields(), f"{mangle_name(self.name)}_t", window)

    def get_array_pointer_mask(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        array_type = self.array_type
        if not array_type: return "0"
        return to_pointer_mask(array_type, array_type.declare(type_cache))

    def get_object_size(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        type_str = f"{mangle_name(self.name)}_t"
        return f"offsetof({type_str}, {mangle_name(self.fields.fields[-1][0])})" if self.array_type else f"sizeof({type_str})"

    def get_array_el_size(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        a = self.array_type
        return f"sizeof({a.declare(type_cache)})" if a else "0"

    def get_array_length_offset(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        l = self.length_field
        if l is not None:
            return f"offsetof({mangle_name(self.name)}_t, {mangle_name(l)})"
        return "0"

    def get_array_capacity_offset(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        c = self.capacity_field
        if c is not None:
            return f"offsetof({mangle_name(self.name)}_t, {mangle_name(c)})"
        return "0"


@dataclass(frozen=True)
class Global:
    name: str
    type: t.Type
    init: p.RValue|None = None    # How to initialise it. If DataPointer, this is NewStruct
    object_name: str|None = None  # Which object type
    lazy_init_function: str|None = None # If initialisation is more complex, the function that will do it
    lazy_init_flag: str|None = None

    def to_c_name(self) -> str:
        return mangle_name(self.name)

    def __prototype(self, type_cache: dict[t.Type, tuple[str, str]], storage: str) -> str:
        """The declarator. `storage` is "extern " in the shared header and ""
        at the definition: a global is defined once, in the data unit, and
        every unit of a split compile reads it through the header."""
        if self.object_name and self.init:
            if not isinstance(self.init, p.NewStruct):
                raise ValueError("init must be NewStruct")
            if self.init.values and isinstance(self.init.values[-1][1], p.InitArray):
                # An array instance: its own data type, the object's fields
                # with the trailing storage sized to the elements it holds.
                # Declared once, with the prototype, so the definition and
                # every `&<name>_data` read it the same way.
                typedef = ""
                if storage:
                    fields = "".join(f"    {self.__field_decl(type_cache, name, value)};\n"
                                     for name, value in self.init.values)
                    typedef = (f"typedef struct {{\n    object_t* type;\n{fields}}} ALIGNED "
                               f"{self.to_c_name()}_data_t;\n")
                return (f"{typedef}{storage}{self.to_c_name()}_data_t {self.to_c_name()}_data;\n"
                        f"{storage}object_t* {self.to_c_name()}")
            # Static object globals are declared as object_t* pointing to a named
            # struct. Tentatively declare the data struct too, so one static's
            # initialiser can take another's address regardless of emission
            # order (constant object graphs reference each other via
            # `&<name>_data`, and the alias global reads it the same way).
            return (f"{storage}{mangle_name(self.object_name)}_t {self.to_c_name()}_data;\n"
                    f"{storage}object_t* {self.to_c_name()}")
        return f"{storage}{self.type.declare(type_cache)} {self.to_c_name()}"

    @staticmethod
    def __field_decl(type_cache: dict[t.Type, tuple[str, str]], name: str, value: p.RValue) -> str:
        if isinstance(value, p.InitArray):
            return (f"struct {{ {value.member_type.declare(type_cache)} a[{len(value.values)}]; }} "
                    f"{mangle_name(name)}")
        return f"{value.get_type().declare(type_cache)} {mangle_name(name)}"

    def to_c_prototype(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"{self.__prototype(type_cache, 'extern ')};\n"

    def to_c_implement(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        if not self.init:
            return f"{self.__prototype(type_cache, '')};\n"
        if self.object_name:
            if not isinstance(self.init, p.NewStruct):
                raise ValueError("init must be NewStruct")
            # The struct's first field is its vtable slot, declared in the IR
            # as `("type", DataPointer())` — i.e. typed `object_t*` at the C
            # level. It must hold the VALUE of `obj_<name>` (the vtable
            # pointer), so `static->vtable` reads the real vtable — exactly
            # what a heap instance holds. (It previously stored `&obj_<name>`,
            # the address of the pointer VARIABLE: a static whose vtable was
            # garbage. Latent while enum statics were matched via a payload
            # tag; fatal once the vtable's discriminator became the
            # dispatch.) Reading another static const's value in an
            # initializer is the same clang constant-expression extension the
            # vtables' implements_array uses — valid because vtables are
            # emitted before globals, in extends order.
            #
            # The stored word carries VTABLE_TAG_BIT, exactly as a heap
            # instance's does (yafl.h object_new): an untagged header word
            # means "forwarding pointer". Written as `(char*)obj_X + 2` and
            # not `| 2` because only pointer arithmetic on an address
            # constant is a C constant expression.
            data_name = f"{self.to_c_name()}_data"
            if self.init.values and isinstance(self.init.values[-1][1], p.InitArray):
                body = ("    (object_t*)((char*)obj_{} + VTABLE_TAG_BIT)\n".format(mangle_name(self.object_name))
                        + "".join(f"  , {value.to_c(type_cache)}\n" for _, value in self.init.values))
                return (f"{data_name}_t {data_name} = {{\n{body}}};\n"
                        f"object_t* {self.to_c_name()} = (object_t*)&{data_name};\n")
            # Generate a named struct for the data, then a pointer to it.
            struct_body = ("    (object_t*)((char*)obj_{} + VTABLE_TAG_BIT)\n".format(mangle_name(self.object_name))
                           + "".join(f"  , {value.to_c(type_cache)}\n" for _, value in self.init.values))
            return (f"{mangle_name(self.object_name)}_t {data_name} = {{\n"
                    f"{struct_body}"
                    f"}};\n"
                    f"object_t* {self.to_c_name()} = (object_t*)&{data_name};\n")
        else:
            return f"{self.__prototype(type_cache, '')} = {self.init.to_c(type_cache)};"

