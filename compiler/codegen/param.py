from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Callable

import langtools
from codegen.tools import mangle_name, to_pointer_mask
import codegen.typedecl as t


@dataclass(frozen=True)
class RValue:
    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self]

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self)

    def get_type(self) -> t.Type:
        raise ValueError()

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return self

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(self)

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return ""

    def function_word(self, part: str, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        """The C of one of the two words of a function value: "f", its code, or "o", its environment."""
        text = self.to_c(type_cache)
        return f"((intptr_t)({text}).f)" if part == "f" else f"(({text}).o)"

    def arguments_to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        """The fields of a struct as the arguments of a call in C, such as `x.width, x.height`."""
        return ", ".join(f"{self.to_c(type_cache)}.{name}" for name, _ in self.get_type().fields)

    def get_live_vars(self) -> frozenset[StackVariable]:
        return frozenset()


@dataclass(frozen=True)
class InitArray(RValue): # Only for static initialisation of array types
    member_type: t.Type
    values: tuple[RValue, ...]

    def get_type(self) -> t.Type:
        return t.Array(self.member_type, len(self.values))

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + [p for param in self.values for p in param.flatten()]

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or any(1 for v in self.values if v.test(predicate))

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self, values = tuple(x.rename_vars(renames) for x in self.values))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, values=tuple(x.replace_params(replacer) for x in self.values)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return "{" + ", ".join(x.to_c(type_cache) for x in self.values) + "}"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return frozenset(y for x in self.values for y in x.get_live_vars())


@dataclass(frozen=True)
class NewStruct(RValue): # Create a new blank instance of the defined struct
    values: tuple[tuple[str, RValue], ...]

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + [p for name, param in self.values for p in param.flatten()]

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or any(1 for _, p in self.values if p.test(predicate))

    def get_type(self) -> t.Struct:
        return t.Struct(tuple((name, rparam.get_type()) for name, rparam in self.values))

    def rename_vars(self, renames: dict[str, str]) -> NewStruct:
        return dataclasses.replace(self, values = tuple((name, rparam.rename_vars(renames)) for name, rparam in self.values))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, values=tuple((xn, xp.replace_params(replacer)) for xn, xp in self.values)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        xtype = self.get_type()
        type_name = xtype.declare(type_cache)
        if len(self.values) <= 2:
            fields = ", ".join(f".{t.mangle_name(name)} = {expression.to_c(type_cache)}" for name, expression in self.values)
            return f"({type_name}){{{fields}}}"
        fields = "".join(f"\n        .{t.mangle_name(name)} = {expression.to_c(type_cache)}," for name, expression in self.values)
        return f"({type_name}){{{fields}\n    }}"

    def arguments_to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # Its values are the arguments, without making the struct first.
        return ", ".join(value.to_c(type_cache) for _, value in self.values)

    def get_live_vars(self) -> frozenset[StackVariable]:
        return frozenset(y for xname, x in self.values for y in x.get_live_vars())

    def __add__(self, other: NewStruct) -> NewStruct:
        return NewStruct(self.values + other.values)


@dataclass(frozen=True)
class RuntimeInvoke(RValue):
    function: str
    parameters: RValue
    type: t.Type

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + self.parameters.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.parameters.test(predicate)

    def get_type(self) -> t.Type:
        return self.type

    def rename_vars(self, renames: dict[str, str]) -> RuntimeInvoke:
        return dataclasses.replace(self, parameters = self.parameters.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, parameters=self.parameters.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        if not isinstance(self.parameters.get_type(), t.Struct):
            raise ValueError("parameters must be a struct type")
        return f"{self.function}({self.parameters.arguments_to_c(type_cache)})"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.parameters.get_live_vars()


@dataclass(frozen=True)
class StructField(RValue):
    struct: RValue
    field: str

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + self.struct.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.struct.test(predicate)

    def get_type(self) -> t.Type:
        xtype = self.struct.get_type()
        if isinstance(xtype, t.Struct):
            fields = xtype.fields
        elif isinstance(xtype, t.TaskWrapper):
            fields = (("value", xtype.inner), ("task", t.DataPointer()))
        elif isinstance(xtype, t.FunctionPointer):
            fields = (("o", t.DataPointer()), ("f", t.DataPointer()))
        elif isinstance(xtype, t.Str):
            fields = (("head", t.DataPointer()),)   # the only word the compiler names
        else:
            raise ValueError(f"StructField requires a Struct, got {xtype}")
        result = next((ftype for name, ftype in fields if name == self.field), None)
        if result is None:
            raise ValueError(f"Field '{self.field}' not found")
        return result

    def rename_vars(self, renames: dict[str, str]) -> StructField:
        return dataclasses.replace(self, struct = self.struct.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, struct=self.struct.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"({self.struct.to_c(type_cache)}.{mangle_name(self.field)})"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.struct.get_live_vars()


@dataclass(frozen=True)
class FunctionField(RValue):
    """One primitive of a closure value, for union slotting. A closure IS a
    struct (fun_t {f, o} — the enum-encoding principle): "f" is the code
    pointer read as a NON-GC word (the union slot is intptr_t, never
    scanned), "o" the environment as a GC pointer. The slot machinery
    deconstructs a closure through this; MakeFunction is the inverse."""
    fun: RValue
    part: str   # "f" or "o"

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.fun.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.fun.test(predicate)

    def get_type(self) -> t.Type:
        if self.part == "f":
            fun_type = self.fun.get_type()
            return t.IntPointer(nonnull=isinstance(fun_type, t.FunctionPointer) and fun_type.nonnull)
        return t.DataPointer()

    def rename_vars(self, renames: dict[str, str]) -> FunctionField:
        return dataclasses.replace(self, fun=self.fun.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, fun=self.fun.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return self.fun.function_word(self.part, type_cache)

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.fun.get_live_vars()


@dataclass(frozen=True)
class NarrowInteger(RValue):
    """A small integer read back out of the larger union slot it was merged
    into (codegen.typedecl.compute_union_slots: truncate on read). Typed as
    the integer itself, so it is a value of that width wherever it goes — a
    call argument included, where no typed local would narrow it."""
    value: RValue
    value_type: t.Int

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.value.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.value.test(predicate)

    def get_type(self) -> t.Type:
        return self.value_type

    def rename_vars(self, renames: dict[str, str]) -> NarrowInteger:
        return dataclasses.replace(self, value=self.value.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, value=self.value.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"(({self.value_type.declare(type_cache)})({self.value.to_c(type_cache)}))"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.value.get_live_vars()


@dataclass(frozen=True)
class MakeFunction(RValue):
    """Reassemble a closure from its two union-slot primitives (the inverse
    of FunctionField): the non-GC code word and the GC environment pointer."""
    code: RValue
    env: RValue

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.code.flatten() + self.env.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.code.test(predicate) or self.env.test(predicate)

    def get_type(self) -> t.Type:
        return t.FunctionPointer()

    def rename_vars(self, renames: dict[str, str]) -> MakeFunction:
        return dataclasses.replace(self, code=self.code.rename_vars(renames),
                                   env=self.env.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(
            self, code=self.code.replace_params(replacer),
            env=self.env.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return (f"((fun_t){{.f=(void*)({self.code.to_c(type_cache)}),"
                f".o={self.env.to_c(type_cache)}}})")

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.code.get_live_vars() | self.env.get_live_vars()


@dataclass(frozen=True)
class String(RValue):
    value: str

    def get_type(self) -> t.Str:
        return t.Str()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return t.str_literal(self.value)


@dataclass(frozen=True)
class Integer(RValue):
    value: int
    precision: int

    def get_type(self) -> t.Type:
        return t.DataPointer() if self.precision == 0 else t.Int(self.precision)

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        if self.precision == 0:
            return t.bigint_literal(self.value)
        return t.Int(self.precision).initialise(type_cache, self.value)


@dataclass(frozen=True)
class Float(RValue):
    value: float
    precision: int

    def get_type(self) -> t.Float:
        return t.Float(self.precision)

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return self.get_type().initialise(type_cache, self.value)


@dataclass(frozen=True)
class IntegerEqualsConstant(RValue):
    """Emits `(value == const_val)` — used for $tag comparison in match arms."""
    value: RValue
    const_val: int

    def get_type(self) -> t.Int:
        return t.Int(32)

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.value.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.value.test(predicate)

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self, value=self.value.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, value=self.value.replace_params(replacer)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.value.get_live_vars()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # The value can itself be a comparison — a member tested by elimination
        # wraps a unit member's own `word == 0` guard — so parenthesise it:
        # GCC rejects `a == 0 == 0` under -Wparentheses.
        value = self.value.to_c(type_cache)
        if isinstance(self.value, IntegerEqualsConstant):
            value = f"({value})"
        # No outer parens: the only consumer is a JumpIf, which already wraps the
        # condition in `if (...)` / `!(...)`. Wrapping here too produces
        # `if ((x == 0))`, which clang flags as -Wparentheses-equality.
        return f"{value} == {self.const_val}"


@dataclass(frozen=True)
class NullPattern(RValue):
    """Emits `(w0 == 0 && w1 != 0 ...)` — a flat enum's variant test where the
    enum has no $tag and its NULL slots say which variant a value holds
    (codegen.typedecl.compute_enum_slots). `tests` pairs each slot word with
    whether it must be NULL."""
    tests: tuple[tuple[RValue, bool], ...]

    def get_type(self) -> t.Int:
        return t.Int(32)

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + [x for word, _ in self.tests for x in word.flatten()]

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or any(word.test(predicate) for word, _ in self.tests)

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self, tests=tuple(
            (word.rename_vars(renames), is_null) for word, is_null in self.tests))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, tests=tuple(
            (word.replace_params(replacer), is_null) for word, is_null in self.tests)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return frozenset(v for word, _ in self.tests for v in word.get_live_vars())

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # No outer parens around the whole pattern: the consumer is a JumpIf. A
        # word can itself be a comparison (IntegerEqualsConstant), so each word
        # is parenthesised here: GCC rejects `a == 0 == 0` under -Wparentheses.
        # A String slot is tested by its first word, `head`.
        return " && ".join(f"{_null_test_word(word, type_cache)} {'==' if is_null else '!='} 0"
                           for word, is_null in self.tests)


def _null_test_word(word: RValue, type_cache: dict[t.Type, tuple[str, str]]) -> str:
    c = word.to_c(type_cache)
    return f"({c}).head" if isinstance(word.get_type(), t.Str) else f"({c})"


@dataclass(frozen=True)
class NullPointer(RValue):
    """A null data pointer — used when boxing unit/None into a DataPointer union."""
    def get_type(self) -> t.DataPointer:
        return t.DataPointer()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return "((object_t*)0)"


@dataclass(frozen=True)
class StaticObjectReference(RValue):
    """The address of a STATIC object instance (`&<global>_data`), usable
    inside another static's C initialiser. A plain GlobalVariable read of the
    object-pointer variable is not a C constant expression; taking the data
    struct's address is. `name` is the referenced Global's (unmangled) name;
    that Global must be a static class instance (object_name set, init
    present) emitted before this one."""
    name: str

    def get_type(self) -> t.DataPointer:
        return t.DataPointer()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"((object_t*)&{mangle_name(self.name)}_data)"


@dataclass(frozen=True)
class VtableDiscriminator(RValue):
    """Reads `value->vtable->discriminator` — the globally unique variant id
    stored once per TYPE in the vtable (see Object.discriminator). Complex
    enum match dispatch compares this against the arm leaves' registry ids;
    the per-instance $tag byte it replaces no longer exists. `value` must be
    a real heap object pointer (complex enum values always are)."""
    value: RValue

    def get_type(self) -> t.Int:
        return t.Int(32)

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.value.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.value.test(predicate)

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self, value=self.value.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, value=self.value.replace_params(replacer)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.value.get_live_vars()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # object_get_vtable, NOT a raw ->vtable read: a compacted object's
        # vtable word holds the forwarding address (a heap pointer), and the
        # accessor follows it — the same contract object_is_instance uses.
        return f"(object_get_vtable({self.value.to_c(type_cache)})->discriminator)"


@dataclass(frozen=True)
class ObjectVtableEquals(RValue):
    """Emits `object_is_instance(p, target)` — libyafl's tag-aware "is-a"
    test that handles NULL, tagged integer/string pointers, exact vtable
    identity, and transitive matches against the vtable's implements_array.

    Exactly one of `class_name` or `extern_symbol` must be set:
      * `class_name` — the yafl class name (e.g. "System::IO::_IO@hash");
        the target is `obj_` + mangle_name(class_name), and the trim pass
        treats the class as live.
      * `extern_symbol` — a library-provided C symbol (e.g.
        "STR_HEAD_VTABLE", "INTEGER_VTABLE"); address-of is applied since
        these are declared as structs in libyafl.

    `among`, for a class test, names every class the test must tell apart:
    the other class members of the union it dispatches over. None when that
    set is open (an interface subject, an enum or interface member) or not
    known. It constrains representation dedup — two classes this test
    separates must never merge — and is no part of the value: it takes no
    part in equality, and emission ignores it."""
    value: RValue
    class_name: str | None = None
    extern_symbol: str | None = None
    among: tuple[str, ...] | None = field(default=None, compare=False)

    def __post_init__(self):
        if (self.class_name is None) == (self.extern_symbol is None):
            raise ValueError("ObjectVtableEquals: exactly one of class_name / extern_symbol must be set")

    def get_type(self) -> t.Int:
        return t.Int(8)

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.value.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.value.test(predicate)

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self, value=self.value.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, value=self.value.replace_params(replacer)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.value.get_live_vars()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        if self.class_name is not None:
            target = f"obj_{mangle_name(self.class_name)}"
        else:
            target = f"(vtable_t*)&{self.extern_symbol}"
        return f"object_is_instance({self.value.to_c(type_cache)}, {target})"


@dataclass(frozen=True)
class SyncWrap(RValue):
    """Wrap a synchronous return value in a TaskWrapper with task=NULL.

    Used on the sync return path of a hot-path function whose return type has
    been promoted to TaskWrapper(inner).  The caller checks .task != NULL to
    detect async; NULL means the result is in .value.
    """
    value: RValue
    wrapper_type: t.TaskWrapper

    def get_type(self) -> t.TaskWrapper:
        return self.wrapper_type

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.value.flatten(is_reader)

    def test(self, predicate) -> bool:
        return predicate(self) or self.value.test(predicate)

    def rename_vars(self, renames: dict[str, str]) -> SyncWrap:
        return dataclasses.replace(self, value=self.value.rename_vars(renames))

    def replace_params(self, replacer) -> RValue:
        return replacer(dataclasses.replace(self, value=self.value.replace_params(replacer)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.value.get_live_vars()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        value_c = self.value.to_c(type_cache)
        type_name = self.wrapper_type.declare(type_cache)
        return f"(({type_name}){{.value={value_c},.task=((object_t*)0)}})"


@dataclass(frozen=True)
class FieldOffset(RValue):
    """The byte offset of a field within its object: a constant, for a runtime
    call that must find the field in whichever copy of the object it ends up
    holding (object_pin_set, for `__builtin_pin_set__`), so an address taken
    from the caller's copy would not do."""
    object_name: str
    field: str

    def get_type(self) -> t.Type:
        return t.Int(64)

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"offsetof({mangle_name(self.object_name)}_t, {mangle_name(self.field)})"


@dataclass(frozen=True)
class ZeroOf(RValue):
    """Zero value of a specific type. Emits (TypeName){0} for struct/compound types.

    Use this instead of NewStruct when zero-initialising a field whose type must
    be preserved exactly — e.g. a Struct field in a state object where the field's
    C typedef must match the assignment target.
    """
    value_type: t.Type

    def get_type(self) -> t.Type:
        return self.value_type

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        vt = self.value_type
        if isinstance(vt, t.DataPointer):
            return "((object_t*)0)"
        if isinstance(vt, t.Int):
            return "0"
        if isinstance(vt, t.FunctionPointer):
            return "((fun_t){0})"
        type_name = vt.declare(type_cache)
        # Empty struct: {0} is technically "excess initializers"; use {} instead.
        init = "{}" if isinstance(vt, t.Struct) and not vt.fields else "{0}"
        return f"(({type_name}){init})"


@dataclass(frozen=True)
class NewStructTyped(RValue):
    """Compound literal with an explicit type — required when the inferred type of the values
    would differ from the intended container type (e.g. a DataPointer value stored in a Str slot).

    Always constructed via union_struct(), which zero-fills every unspecified slot so all
    pointer slots are null-initialised for GC safety.
    """
    struct_type: t.Struct
    values: tuple[tuple[str, RValue], ...]

    def __post_init__(self):
        expected = {name for name, _ in self.struct_type.fields}
        provided = {name for name, _ in self.values}
        assert expected == provided, \
            f"NewStructTyped: missing fields {expected - provided}, unexpected {provided - expected}"

    def get_type(self) -> t.Type:
        return self.struct_type

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + [p for _, v in self.values for p in v.flatten()]

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or any(v.test(predicate) for _, v in self.values)

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self, values=tuple((n, v.rename_vars(renames)) for n, v in self.values))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, values=tuple((n, v.replace_params(replacer)) for n, v in self.values)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return frozenset(lv for _, v in self.values for lv in v.get_live_vars())

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        type_name = self.struct_type.declare(type_cache)
        if len(self.values) <= 2:
            fields = ", ".join(f".{t.mangle_name(name)} = {v.to_c(type_cache)}" for name, v in self.values)
            return f"({type_name}){{{fields}}}"
        fields = "".join(f"\n        .{t.mangle_name(name)} = {v.to_c(type_cache)}," for name, v in self.values)
        return f"({type_name}){{{fields}\n    }}"


def _zero_for(field_type: t.Type) -> RValue:
    """Return a zero-valued RValue for the given primitive slot type."""
    if isinstance(field_type, t.DataPointer):
        return NullPointer()
    if isinstance(field_type, t.Int):
        return Integer(0, field_type.precision)
    if isinstance(field_type, t.IntPointer):
        return Integer(0, 64)
    if isinstance(field_type, t.Float):
        return Float(0.0, field_type.precision)
    if isinstance(field_type, t.Str):
        return ZeroOf(field_type)
    raise ValueError(f"No zero value defined for slot type {field_type}")


def union_struct(container: t.Struct, named_values: dict[str, RValue]) -> NewStructTyped:
    """Build an exhaustive NewStructTyped for a union slot struct, zero-filling any unspecified fields."""
    return NewStructTyped(container, tuple(
        (name, named_values[name] if name in named_values else _zero_for(field_type))
        for name, field_type in container.fields
    ))


@dataclass(frozen=True)
class TagTask(RValue):
    """Returns the correct 'this is actually a task' value for a given return type.

    For pointer types:    (RetType)((uintptr_t)task | PTR_TAG_TASK)
    For TaskWrapper:      (WrapperType){ .value = <zero>, .task = task }
    For struct-with-ptr:  (StructType){ .first_ptr = tagged_task, other=0... }
    """
    task: RValue
    target_type: t.Type

    def get_type(self) -> t.Type:
        return self.target_type

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.task.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.task.test(predicate)

    def rename_vars(self, renames: dict[str, str]) -> TagTask:
        return dataclasses.replace(self, task=self.task.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, task=self.task.replace_params(replacer)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.task.get_live_vars()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        task_c = self.task.to_c(type_cache)
        typ = self.target_type
        if isinstance(typ, t.DataPointer):
            return f"((object_t*)((uintptr_t){task_c} | PTR_TAG_TASK))"
        if isinstance(typ, t.FunctionPointer):
            return f"((fun_t){{.f=NULL,.o=(void*)((uintptr_t){task_c} | PTR_TAG_TASK)}})"
        if isinstance(typ, t.Str):
            return f"str_word((object_t*)((uintptr_t){task_c} | PTR_TAG_TASK))"
        if isinstance(typ, t.TaskWrapper):
            inner_zero = ZeroOf(typ.inner).to_c(type_cache)
            type_name = typ.declare(type_cache)
            return f"(({type_name}){{.value={inner_zero},.task={task_c}}})"
        if isinstance(typ, t.Struct):
            fname = t.first_pointer_field(typ)
            if fname is None:
                raise ValueError(f"TagTask: struct {typ} has no pointer field")
            type_name = typ.declare(type_cache)
            # Non-tagged fields zero via ZeroOf: a bare `= 0` is wrong when
            # the field is itself a struct (e.g. a tuple member holding an
            # enum container) — it initialises only the first sub-field and
            # -Wmissing-field-initializers rejects it.
            fields = ", ".join(
                f".{mangle_name(n)} = (object_t*)((uintptr_t){task_c} | PTR_TAG_TASK)" if n == fname
                else f".{mangle_name(n)} = {ZeroOf(ft).to_c(type_cache)}"
                for n, ft in typ.fields
            )
            return f"(({type_name}){{{fields}}})"
        raise ValueError(f"TagTask: unsupported target type {typ}")


@dataclass(frozen=True)
class GlobalFunction(RValue):
    name: str
    object: RValue|None = None
    external: bool = False
    c_symbol: str | None = None
    impure: bool = False
    sync: bool = False  # the target provably never suspends (lowering/sync_inference.py)

    def __post_init__(self):
        if not isinstance(self.name, str):
            raise ValueError()

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + (self.object.flatten() if self.object else [])

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or (self.object and self.object.test(predicate))

    def get_type(self) -> t.FunctionPointer:
        return t.FunctionPointer(sync=self.sync)

    def rename_vars(self, renames: dict[str, str]) -> GlobalFunction:
        return dataclasses.replace(self, object = self.object and self.object.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, object=self.object and self.object.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        f_ref = self.c_symbol if self.c_symbol else mangle_name(self.name)
        return f"((fun_t){{.f={f_ref},.o={self.object.to_c(type_cache) if self.object else 'NULL'}}})"

    def function_word(self, part: str, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # Its words are constants, which a static initialiser takes (a closure
        # written into static data).
        if part == "f":
            return f"((intptr_t){self.c_symbol or mangle_name(self.name)})"
        return self.object.to_c(type_cache) if self.object else "NULL"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.object.get_live_vars() if self.object else set()


@dataclass(frozen=True)
class VirtualFunction(RValue):
    name: str
    object: RValue
    fast_lookup: bool = False
    sync: bool = False  # every implementation provably never suspends (lowering/sync_inference.py)

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + self.object.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.object.test(predicate)

    def get_type(self) -> t.FunctionPointer:
        return t.FunctionPointer(sync=self.sync)

    def rename_vars(self, renames: dict[str, str]) -> VirtualFunction:
        return dataclasses.replace(self, object = self.object.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, object=self.object.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        # TODO: If this specific use of the slot, on all classes that might apply here:
        #  1. Is always at the first try position:-
        #       We can use a faster lookup that doesn't loop.
        #  2. Is always provided by the same backing function:-
        #       We can avoid a lookup at all.
        # For this to work we must pre-calculate all vtables, and have all of them available here to examine.
        return f"(vtable_lookup({self.object.to_c(type_cache)}, __FUNCTION_ID__{mangle_name(self.name)}))"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.object.get_live_vars()


@dataclass(frozen=True)
class PointerTo(RValue):
    value: LValue

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] + self.value.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.value.test(predicate)

    def get_type(self) -> t.DataPointer:
        return t.DataPointer()

    def rename_vars(self, renames: dict[str, str]) -> PointerTo:
        return dataclasses.replace(self, value = self.value.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self, value=self.value.replace_params(replacer)))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return f"(object_t*)&{self.value.to_c(type_cache)}"

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.value.get_live_vars()


@dataclass(frozen=True)
class LValue(RValue):
    type: t.Type

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return [self] if is_reader else []

    def get_type(self) -> t.Type:
        return self.type

    def rename_vars(self, renames: dict[str, str]) -> LValue:
        return self

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> LValue:
        return langtools.checked_cast(LValue, replacer(self))

    def to_c_store(self, type_cache: dict[t.Type, tuple[str, str]], value: str) ->str:
        return f"    {self.to_c(type_cache)} = {value};\n"


@dataclass(frozen=True)
class StackVariable(LValue):
    name: str

    def rename_vars(self, renames: dict[str, str]) -> StackVariable:
        return dataclasses.replace(self, name = renames.get(self.name, self.name))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return mangle_name(self.name)

    def get_live_vars(self) -> frozenset[StackVariable]:
        return frozenset({self})


@dataclass(frozen=True)
class GlobalVariable(LValue):
    name: str   # Object globals resolve to a pointer

    def rename_vars(self, renames: dict[str, str]) -> GlobalVariable:
        return self

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        return mangle_name(self.name)


@dataclass(frozen=True)
class ObjectField(LValue):
    pointer: RValue
    object_name: str         # Which object type
    field: str               # Which named field
    index: RValue|None       # If 'field' is an array, this is required
    # True for a FRESH-OBJECT initialisation store: emitted straight-line after
    # the object's NewObject, before anything can publish it. Skips the write
    # barrier — sound because the field's prior value is NULL by construction
    # (the allocator zero-fills), so there is no old edge for the snapshot to
    # preserve, and the object is invisible to the marker until after these
    # stores (its bump page stays thread-private until the next safe point,
    # which cannot fall inside straight-line initialisation). Skipping the
    # barrier also makes this field's zero-fill store dead, so the C compiler
    # elides it. Provenance, not identity: compare-excluded.
    fresh: bool = dataclasses.field(default=False, compare=False)
    # True for a FILL store: NULL -> value into a slot written exactly once, but
    # across safe points (array tabulation, builder pushes), so not fresh. The
    # snapshot barrier owes nothing (no old value): only the publication fence
    # remains (GC_FILL_STORE_IN). Provenance: compare-excluded.
    fill: bool = dataclasses.field(default=False, compare=False)

    def flatten(self, is_reader:bool=True) -> list[RValue]:
        return ([self] if is_reader else []) + self.pointer.flatten() + (self.index.flatten() if self.index else [])

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.pointer.test(predicate) or (self.index and self.index.test(predicate))

    def rename_vars(self, renames: dict[str, str]) -> ObjectField:
        return dataclasses.replace(self, pointer = self.pointer.rename_vars(renames), index = self.index and self.index.rename_vars(renames))

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        pointer = self.pointer.to_c(type_cache)
        base = f"(({mangle_name(self.object_name)}_t*){pointer})->{mangle_name(self.field)}"
        # An indexed field is the trailing variable-length array, declared via
        # `cg_t.Array` as `struct { elem a[N]; } field`, so the elements live in
        # the `.a` member.
        if self.index is not None:
            return f"{base}.a[{self.index.to_c(type_cache)}]"
        return base

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> LValue:
        return langtools.checked_cast(LValue, replacer(dataclasses.replace(self, pointer=self.pointer.replace_params(replacer), index=self.index and self.index.replace_params(replacer))))

    def to_c_store(self, type_cache: dict[t.Type, tuple[str, str]], value: str) ->str:
        pointer = self.pointer.to_c(type_cache)
        field_ref = f"(({mangle_name(self.object_name)}_t*){pointer})->{mangle_name(self.field)}"
        if self.index is not None:
            field_ref = f"{field_ref}.a[{self.index.to_c(type_cache)}]"
        if self.type.has_pointers and not self.fresh:
            mask = to_pointer_mask(self.type, self.type.declare(type_cache))
            # The store macro does the store (yafl.h, "Pointer stores").
            macro = "GC_FILL_STORE_IN" if self.fill else "GC_STORE_IN"
            return f"    {macro}({pointer}, {field_ref}, {mask}, {value});\n"
        else:
            return f"    {field_ref} = {value};\n"



    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.pointer.get_live_vars() | (self.index.get_live_vars() if self.index else frozenset())


@dataclass(frozen=True)
class ArrayElement(RValue):
    """Bounds-checked read of one element from an array class's trailing storage.

    The storage is the 0-length `cg_t.Array` field (laid out as
    `struct { elem a[N]; } array`, so the elements live in `->array.a[]`), sized
    by the Int32 `length_field`. `array_bounds_check(index, length, base)` is the
    runtime helper: it returns `base` when the index is in range and aborts
    otherwise. We cast its result to the element pointer type and index it.

    `pointer` and `index` are materialised into StackVars by the caller, so each
    appears once here as a plain variable — no re-evaluation despite the helper
    seeing both the base and the index.

    `checked=False` (set only by lowering/bounds_elim.py on PROOF that the
    index is in range) emits the raw indexed read: the abort branch inside a
    loop is what stops clang's vectoriser."""
    element_type: t.Type
    pointer: RValue
    object_name: str
    field: str
    length_field: str
    index: RValue
    checked: bool = True

    def flatten(self, is_reader: bool = True) -> list[RValue]:
        return [self] + self.pointer.flatten() + self.index.flatten()

    def test(self, predicate: Callable[[RValue], bool]) -> bool:
        return predicate(self) or self.pointer.test(predicate) or self.index.test(predicate)

    def get_type(self) -> t.Type:
        return self.element_type

    def rename_vars(self, renames: dict[str, str]) -> RValue:
        return dataclasses.replace(self,
            pointer=self.pointer.rename_vars(renames),
            index=self.index.rename_vars(renames))

    def replace_params(self, replacer: Callable[[RValue], RValue]) -> RValue:
        return replacer(dataclasses.replace(self,
            pointer=self.pointer.replace_params(replacer),
            index=self.index.replace_params(replacer)))

    def get_live_vars(self) -> frozenset[StackVariable]:
        return self.pointer.get_live_vars() | self.index.get_live_vars()

    def to_c(self, type_cache: dict[t.Type, tuple[str, str]]) -> str:
        obj = f"(({mangle_name(self.object_name)}_t*){self.pointer.to_c(type_cache)})"
        idx = self.index.to_c(type_cache)
        base = f"{obj}->{mangle_name(self.field)}.a"
        elem_ptr = f"{self.element_type.declare(type_cache)}*"
        if not self.checked:
            return f"(({elem_ptr}){base})[{idx}]"
        length = f"{obj}->{mangle_name(self.length_field)}"
        return f"(({elem_ptr})array_bounds_check({idx}, {length}, {base}))[{idx}]"
