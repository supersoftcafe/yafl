"""Literal discovery (#159): constructions become literals, literals statics.

Code builds values with operations a compiler cannot see through: an append
pins, finds the end, maybe writes, unpins; a Dict put walks and rebalances a
tree. Given a LITERAL — an object the function builds from constants — and
one such operation, the result is again a literal. This pass works in those
pairs, repeated:

  * Stage 1 (`fold_literal_calls`, after inlining): a call whose arguments are
    literals is run by a small interpreter over the IR, and its value written
    back into the function as plain constructions — a NewObject and its fresh
    initialisation stores per object, an array's elements stored one by one,
    no fill loop, no pin. That construction is a literal for the next call to
    consume. Inputs the run did not write are reused, not rebuilt.
  * Stage 2 (lowering/staticinit.py, `settle_globals` here): a construction
    of literals becomes a static global; a lazy global whose initialiser is
    now just a constant is that constant.

A settled global is a constant for every initialiser and call that reads it
(#169), so both stages run again while globals settle (compiler.py). Each file
is worked on by itself, against the program as the round began: what one file
folds or settles, the others see from the next round on. A runtime operation in
the code itself on constants (str_concat_n for an interpolation, str_ascii and
str_wchar for String(Int)) folds too, not only a call (`fold_invoke`).

Fills: a run may late-write an empty field of a [shareable] static — an
append linking onto a list global's last node — so lists built from list
globals share their nodes. A fill's life, in order:

  * the run records it (`Machine.fills`, set by the pin_set case of
    `Machine._execute`) and reads it back (`Machine.read`); every run starts
    with none (`Machine.fresh`), and a failed one's are dropped;
  * a kept fold writes it into the static's initialiser, its value made
    static too (`_Stage1.emit_fills`), and the value written back reads such
    an object as the static (`Builder.object`);
  * the constructions the code now builds hold that static, not the run's
    object (`_Stage1.commit_into`, `_as_statics`), so a later run reaching it
    through them fills the static, as at run time;
  * when two files fill the same static, the earlier file's folds stand, and
    the later file's wait for the next round, which sees the fill
    (`fold_literal_calls`).

A call that aborts, has an effect (an `[impure]` or foreign-impure call, a
write to a global or a static), runs out of budget, reaches an operation the
interpreter does not model, or makes too much data stays exactly where it is:
nothing is ever run ahead of where the program runs it.

The interpreter executes the pre-async IR as C would: fixed-width integers
wrap; a failed bounds check or a division by zero aborts. Int (bigint) add,
subtract, multiply, divide and compare are exact. String hashing and equality
are the runtime's (yafllib str_hash, str_eq), so a Dict or Set keyed by
strings is a literal too; joining strings (str_append, str_concat_n) or
slicing one (str_slice) makes a new string literal, and so does one byte or
codepoint made a string (str_ascii, str_wchar, so String(Int) folds); a
string's byte length and bytes (str_length_int, str_byte_at) are read as the
runtime reads them — so a parser over a constant, a Regex among them, runs.
The stdlib's pin and unpin are a lock the run needs no part of, and a late
write under the pin (object_pin_set) fills an empty field as the runtime
does. Values are Python ints, `Ref` (a static object), `Obj` (one the run
built), `Fun` (a closure), `Code` (a closure's code word, as an enum packs a
closure into two words), `Struct`, `Atom` (a constant it carries whole: a
bigint or string literal, a float, a zero) and `NULL`.

A loop of a function's own code (one inlining moved there) is run the same
way, when its starting values are constants: what it leaves, each variable
it defines that the code after it reads, is written back as constructions,
and the loop goes.

A [pinnable] object that is not [shareable] and that the run did not build
belongs to the program: a static, or a construction in the code. The program
may late-write it at run time, before the call or after, so a run that
late-writes it, or reads an empty field of it, stops (an effect, or an
unknown value), and the call stays.

Promotion merges identity: one static stands for what every run built
afresh. So a construction goes static only when its identity cannot be seen:
an object that is neither [mutable] nor [pinnable], or a [pinnable] one whose
class says, by [shareable], that a late write into a shared copy is fine (a
list node, whose `_next` an append may still link; an array buffer). A
[shareable] array buffer is trimmed to its length first — exactly what the
runtime's compaction does — so it has no room a late write could fill, and an
append copies it. Any other [pinnable] object (a memo cache, a user's own
cell) is a literal in code, built afresh by each run, but never a static.
"""
from __future__ import annotations

import dataclasses
import re

from codegen.application_files import (ApplicationFile, added_to_program, each_file_with, each_function,
                                       program_application, scan_each_file)
from codegen.gen import Application
from codegen.ir import Function, Global, Object
from codegen.ops import Call, Jump, JumpIf, Label, Move, NewObject, Operation, Phi, Return
from codegen.param import (ArrayElement, FunctionField, GlobalFunction, GlobalVariable, InitArray,
                           IntegerEqualsConstant, Integer, MakeFunction, NewStruct, NewStructTyped,
                           NullPattern, NullPointer, ObjectField, ObjectVtableEquals, RValue,
                           RuntimeInvoke, StackVariable, StaticObjectReference, String, Float, StructField,
                           VirtualFunction, VtableDiscriminator, ZeroOf, FieldOffset)
from codegen.typedecl import Array, DataPointer, FunctionPointer, Int, IntPointer, Str, Struct, Type
import lowering.eager_globals
from parsing.tokenizer import digest

STEP_LIMIT = 10_000       # interpreted operations per evaluated call, by default (--literal-step-budget)
DEPTH_LIMIT = 200         # nested calls per evaluated call
DATA_LIMIT = 64 * 1024    # bytes of new static data per evaluated call

_STUB_PREFIX = "Lazy$"
_FETCH_PREFIX = "lazy_fetch$"
_STATIC_PREFIX = "$literal$"
_VARIABLE_PREFIX = "$lit$"      # the variables a fold adds to its function


# ── Names of what is emitted ─────────────────────────────────────────────────
# Named after where they come from or what they are, never numbered across the
# program, so that no function's names wait on another's (#246).

def static_name_start(kind: str, owner: str) -> str:
    """The start of the name of each static made from `owner` (a function, or
    a lazy global's stub): `kind`, then a digest of the owner's unique name, so
    two owners never share a name; the owner's own count completes it."""
    return f"{kind}{digest(owner)}$"


def literal_name(literal: Integer | String) -> str:
    """The global that holds bigint or string literal `literal`, named by its value:
    every function, and every pass, that needs the same literal arrives at the
    same global, whatever the order."""
    return f"{_STATIC_PREFIX}{'i' if isinstance(literal, Integer) else 's'}{digest(str(literal.value))}"


# ── Why a run stopped ────────────────────────────────────────────────────────

ABORT = "abort"        # the call aborts
EFFECT = "effect"      # the call has an effect
BUDGET = "budget"      # too many steps: it may never finish
SHARED = "shared"      # it builds an object no two callers may share
OPAQUE = "opaque"      # an operation the interpreter does not model
LARGE = "large"        # its data is too large to emit


class Stop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ── Values ───────────────────────────────────────────────────────────────────

class _Null:
    def __repr__(self) -> str:
        return "NULL"


NULL = _Null()


@dataclasses.dataclass(frozen=True)
class Ref:
    """An existing static object: the Global named `name`."""
    name: str


class Obj:
    """An object the interpreter knows: one a run built (`born_in`, the
    run's number), or a construction in the code (`born_in` None)."""
    def __init__(self, cls: str, items: list | None, born_in: int | None = None):
        self.cls = cls
        self.fields: dict[str, object] = {}
        self.items = items
        self.pinned = False
        self.born_in = born_in


@dataclasses.dataclass(frozen=True)
class Fun:
    """A closure: code `name` over environment `env` (NULL for none)."""
    name: str | None
    env: object


@dataclasses.dataclass(frozen=True)
class Code:
    """A closure's code word read on its own (FunctionField "f"): the code of
    function `name`, or None for no closure."""
    name: str | None


@dataclasses.dataclass(frozen=True)
class Atom:
    """A constant the interpreter carries but cannot look inside, and the
    global that holds it (`home`), if one does. A bigint or string literal
    is static data in an initialiser but a compound literal — stack storage —
    in code, so code reads it from a global."""
    rparam: RValue
    home: str | None = None


def _big(v: object) -> int | None:
    """The value of a bigint (Int) constant, or None."""
    if isinstance(v, Atom) and isinstance(v.rparam, Integer) and v.rparam.precision == 0:
        return v.rparam.value
    return None


def _big_atom(value: int) -> Atom:
    return Atom(Integer(value, 0))


@dataclasses.dataclass
class Struct_:
    fields: dict[str, object]


def _wrap(value: int, bits: int) -> int:
    mask = (1 << bits) - 1
    value &= mask
    return value - (1 << bits) if value >> (bits - 1) else value


def _zero(ty: Type) -> object:
    if isinstance(ty, Int):
        return 0
    if isinstance(ty, IntPointer):
        return 0
    if isinstance(ty, DataPointer):
        return NULL
    if isinstance(ty, FunctionPointer):
        return Fun(None, NULL)
    if isinstance(ty, Struct):
        return Struct_({n: _zero(ft) for n, ft in ty.fields})
    return Atom(ZeroOf(ty))


# ── Runtime operations the interpreter models ────────────────────────────────

_INT_OP = re.compile(r"^int(8|16|32|64)_(add|sub|mul|neg|inv|and|or|xor|andnot|shl|shr|div|rem|"
                     r"test_lt|test_eq|test_gt|max)$")
_INT_CONV = re.compile(r"^int(8|16|32|64)_from_int(8|16|32|64)$")


def _int_op(bits: int, op: str, arguments: list) -> int:
    if not all(isinstance(a, int) for a in arguments):
        raise Stop(OPAQUE)
    a = arguments[0]
    b = arguments[1] if len(arguments) > 1 else 0
    match op:
        case "add":     return _wrap(a + b, bits)
        case "sub":     return _wrap(a - b, bits)
        case "mul":     return _wrap(a * b, bits)
        case "neg":     return _wrap(-a, bits)
        case "inv":     return _wrap(~a, bits)
        case "and":     return _wrap(a & b, bits)
        case "or":      return _wrap(a | b, bits)
        case "xor":     return _wrap(a ^ b, bits)
        case "andnot":  return _wrap(a & ~b, bits)
        case "shl":     return _wrap(a << (b & (bits - 1)), bits)
        case "shr":     return a >> (b & (bits - 1))      # arithmetic
        case "div" | "rem":
            if b == 0:
                raise Stop(ABORT)                          # a trap in C
            if b == -1:
                return _wrap(-a, bits) if op == "div" else 0
            q = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)   # C truncates
            return _wrap(q, bits) if op == "div" else _wrap(a - q * b, bits)
        case "test_lt": return 1 if a < b else 0
        case "test_eq": return 1 if a == b else 0
        case "test_gt": return 1 if a > b else 0
        case "max":     return a if a > b else b
    raise Stop(OPAQUE)


_BIG_OP = re.compile(r"^integer_(add|sub|mul|div|rem|test_lt|test_le|test_eq|test_ge|test_gt)$")
_BIG_FROM = re.compile(r"^integer_from_int(8|16|32|64)$")
_BIG_TO = re.compile(r"^int(8|16|32|64)_from_integer_truncate$")


def _big_op(op: str, arguments: list) -> object:
    """Int (bigint) arithmetic, exact, as yafllib's integer.c: division
    truncates, and by zero aborts. The rest of Int is not modelled."""
    xs = [_big(a) for a in arguments]
    if len(xs) != 2 or None in xs:
        raise Stop(OPAQUE)
    a, b = xs
    match op:
        case "add":     return _big_atom(a + b)
        case "sub":     return _big_atom(a - b)
        case "mul":     return _big_atom(a * b)
        case "div" | "rem":
            if b == 0:
                raise Stop(ABORT)                      # yafllib aborts
            q = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)   # truncates
            return _big_atom(q if op == "div" else a - q * b)
        case "test_lt": return 1 if a < b else 0
        case "test_le": return 1 if a <= b else 0
        case "test_eq": return 1 if a == b else 0
        case "test_ge": return 1 if a >= b else 0
        case "test_gt": return 1 if a > b else 0
    raise Stop(OPAQUE)


# yafllib's str_hash (yafl.h): the UTF-8 bytes, 8 per multiply, the length
# mixed in, 31 bits, never 0. A string of up to 15 bytes is an INLINE value,
# hashed as its two zero-padded words; a longer one in 8-byte words, the last
# one partial.
_STR_HASH_SEED = 0x243F6A8885A308D3
_M64 = (1 << 64) - 1


def _str_mix(h: int, w: int) -> int:
    h = ((h ^ w) * 0x9E3779B97F4A7C15) & _M64
    return h ^ (h >> 32)


def _str_hash(text: str) -> int:
    data = text.encode("utf-8")
    n = len(data)
    h = _STR_HASH_SEED ^ n
    if n <= 15:
        padded = data + bytes(16 - n)
        h = _str_mix(h, int.from_bytes(padded[0:8], "little"))
        h = _str_mix(h, int.from_bytes(padded[8:16], "little"))
    else:
        for i in range(0, n, 8):
            h = _str_mix(h, int.from_bytes(data[i:i + 8], "little"))
    h ^= h >> 29
    h = (h * 0xBF58476D1CE4E5B9) & _M64
    h ^= h >> 32
    m = h & 0x7FFFFFFF
    return m if m else 1


def _text(v: object) -> str | None:
    """The value of a String constant, or None."""
    if isinstance(v, Atom) and isinstance(v.rparam, String):
        return v.rparam.value
    return None


def _int32(v: int | None) -> bool:
    return v is not None and -(1 << 31) <= v < (1 << 31)


def _byte_at(text: str | None, i: int | None) -> int:
    """yafl.h str_byte_at: the byte at `i`, or -1 for an index outside the
    string or beyond an Int32 (not an abort)."""
    if text is None or i is None:
        raise Stop(OPAQUE)
    data = text.encode()
    return data[i] if _int32(i) and 0 <= i < len(data) else -1


def _ascii(byte: object) -> Atom:
    """str.c str_ascii: the one byte `(uint8_t)byte`. A byte above 127 is
    not text on its own, and has no value here, so the run stops."""
    if not isinstance(byte, int):
        raise Stop(OPAQUE)
    b = byte & 0xFF
    if b > 0x7F:
        raise Stop(OPAQUE)
    return Atom(String(chr(b)))


def _wchar(codepoint: object) -> Atom:
    """str.c str_wchar: the UTF-8 encoding of `codepoint`; one below 0 or
    above 0x10FFFF aborts. A surrogate encodes to bytes that are not text,
    so the run stops there."""
    if not isinstance(codepoint, int):
        raise Stop(OPAQUE)
    if codepoint < 0 or codepoint > 0x10FFFF:
        raise Stop(ABORT)
    if 0xD800 <= codepoint <= 0xDFFF:
        raise Stop(OPAQUE)
    return Atom(String(chr(codepoint)))


def _slice(text: str | None, start: int | None, end: int | None) -> Atom:
    """str.c str_slice: the bytes [start, end), each bound clamped to
    [0, length); empty when end <= start. A slice that splits a UTF-8
    sequence has no text value here, so the run stops."""
    if text is None or not _int32(start) or not _int32(end):
        raise Stop(OPAQUE)
    data = text.encode()
    lo, hi = min(max(start, 0), len(data)), min(max(end, 0), len(data))
    try:
        return Atom(String(data[lo:hi].decode() if hi > lo else ""))
    except UnicodeDecodeError:
        raise Stop(OPAQUE) from None


# ── The interpreter ──────────────────────────────────────────────────────────

# The one word of a String the compiler names (codegen/param.py): a union of
# String and None reads it to tell them apart.
_STRING_HEAD = "head"


def _string_word(v: object) -> int | None:
    """Word 0 of a String-shaped value, as a union of String and None tests
    it: 1 (not NULL) for a String, "" included; 0 for the zero value, None
    in such a union. None for anything else."""
    if isinstance(v, Atom) and isinstance(v.rparam, String):
        return 1
    if isinstance(v, Atom) and isinstance(v.rparam, ZeroOf) and isinstance(v.rparam.value_type, Str):
        return 0
    return None


def _is_null_word(w: object) -> bool:
    """Whether a union's dispatch word `w` is NULL."""
    if isinstance(w, (Fun, Code)):
        return w.name is None
    return w is NULL or w == 0 or _string_word(w) == 0


@dataclasses.dataclass(frozen=True)
class _Exit:
    """Where a region's run left it: the label it jumped to (None: off its
    end), from block `block`."""
    label: str | None
    block: str | None


class _RegionEnv:
    """A region's variables: its own, as it runs, over the function's
    constants for everything defined before it."""
    def __init__(self, consts: "Constants"):
        self.local: dict[str, object] = {}
        self.consts = consts

    def __getitem__(self, name: str) -> object:
        return self.local[name] if name in self.local else self.consts[name]

    def __setitem__(self, name: str, value: object) -> None:
        self.local[name] = value

class Machine:
    def __init__(self, app: Application, step_budget: int = STEP_LIMIT):
        self.app = app
        self.step_budget = step_budget
        self.steps = 0
        self.depth = 0
        self.labels: dict[str, dict[str, int]] = {}
        self.statics: dict[str, dict] = {}
        self.written: set[int] = set()      # the objects this run has written
        self.current_run: int | None = None # the current run's number, None between runs
        # A run's late writes into [shareable] statics, by (static, field):
        # read back by the run, and written into the statics if it succeeds.
        self.fills: dict[tuple[str, str], object] = {}
        self.runs = 0

    def fresh(self) -> None:
        """Ready for a new run: no steps taken, nothing written or filled."""
        self.steps, self.depth = 0, 0
        self.written, self.fills = set(), {}

    # The values of an existing static's fields, decoded once.
    def _static_fields(self, name: str) -> tuple[Object, dict, list | None]:
        if name not in self.statics:
            g = self.app.globals.get(name)
            obj = self.app.objects.get(g.object_name) if g is not None and g.object_name else None
            if obj is None or obj.is_mutable or obj.is_foreign or not isinstance(g.init, NewStruct):
                raise Stop(OPAQUE)
            fields, items = {}, None
            for (fname, ftype), (_, v) in zip(obj.fields.fields[1:], g.init.values):
                if isinstance(ftype, Array):
                    items = [self.constant(x) for x in v.values] if isinstance(v, InitArray) else []
                else:
                    fields[fname] = self.constant(v)
            self.statics[name] = {"obj": obj, "fields": fields, "items": items}
        s = self.statics[name]
        return s["obj"], s["fields"], s["items"]

    def constant(self, p: RValue) -> object:
        """The value of an RValue that holds no variable (a static's data)."""
        match p:
            case Integer(value=v, precision=0):
                return Atom(p)
            case Integer(value=v, precision=bits):
                return _wrap(v, bits)
            case String() | Float():
                return Atom(p)
            case NullPointer():
                return NULL
            case ZeroOf(value_type=ty):
                return _zero(ty)
            case StaticObjectReference(name=n):
                return Ref(n)
            case GlobalVariable(name=n):
                return self.global_value(n)
            case NewStruct(values=vs) | NewStructTyped(values=vs):
                return Struct_({n: self.constant(v) for n, v in vs})
            case GlobalFunction(name=n, object=o, external=False, c_symbol=None):
                return Fun(n, NULL if o is None else self.constant(o))
            case FunctionField(fun=GlobalFunction(name=n, object=o, external=False, c_symbol=None), part=part):
                # A closure's word in a static: how Emitter writes a Code.
                return Code(n) if part == "f" else (NULL if o is None else self.constant(o))
        raise Stop(OPAQUE)

    def global_value(self, name: str) -> object:
        g = self.app.globals.get(name)
        if g is None:
            raise Stop(OPAQUE)
        if g.object_name is not None:
            if g.object_name.startswith(_STUB_PREFIX) or g.lazy_init_function or g.init is None:
                raise Stop(OPAQUE)
            return Ref(name)
        if g.lazy_init_function or g.init is None:
            raise Stop(OPAQUE)
        if isinstance(g.init, (String, Float)) or (isinstance(g.init, Integer) and g.init.precision == 0):
            return Atom(g.init, name)
        return self.constant(g.init)

    def class_of(self, v: object) -> str:
        if isinstance(v, Obj):
            return v.cls
        if isinstance(v, Ref):
            g = self.app.globals[v.name]
            return g.object_name
        raise Stop(OPAQUE)

    def _programs(self, ptr: object, obj: Object) -> bool:
        """`ptr` is a [pinnable] object, not [shareable], that this run did
        not build: the program's own, a static or a construction in the code.
        The program may late-write it, before the run or after, so the run
        may neither write it nor trust an empty field of it."""
        own = isinstance(ptr, Obj) and ptr.born_in is not None and ptr.born_in == self.current_run
        return obj.is_pinnable and not obj.is_shareable and not own

    def read(self, ptr: object, field: str, index: object | None) -> object:
        if isinstance(ptr, Obj):
            fields, items = ptr.fields, ptr.items
            obj = self.app.objects[ptr.cls]
        elif isinstance(ptr, Ref):
            obj, fields, items = self._static_fields(ptr.name)
            if index is None and (ptr.name, field) in self.fills:
                return self.fills[(ptr.name, field)]
        else:
            raise Stop(OPAQUE)
        if index is None:
            if field in fields:
                value = fields[field]
            else:
                ftype = dict(obj.fields.fields).get(field)
                if ftype is None:
                    raise Stop(OPAQUE)
                value = _zero(ftype)
            if value is NULL and self._programs(ptr, obj):
                raise Stop(OPAQUE)      # the program may have filled it
            return value
        if not isinstance(index, int) or items is None:
            raise Stop(OPAQUE)
        if index < 0 or index >= len(items):
            raise Stop(ABORT)
        return items[index]

    def write(self, ptr: object, field: str, index: object | None, value: object) -> None:
        if not isinstance(ptr, Obj):
            raise Stop(EFFECT if isinstance(ptr, Ref) else OPAQUE)
        self.written.add(id(ptr))
        if index is None:
            ptr.fields[field] = value
            return
        if not isinstance(index, int) or ptr.items is None or not 0 <= index < len(ptr.items):
            raise Stop(ABORT)
        ptr.items[index] = value

    def is_a(self, v: object, cls: str) -> int:
        if v is NULL:
            return 0
        c = self.class_of(v)
        return 1 if c == cls or cls in self.app.objects[c].extends else 0

    def eval(self, p: RValue, env: dict) -> object:
        match p:
            case StackVariable(name=n):
                try:
                    return env[n]
                except KeyError:
                    raise Stop(OPAQUE) from None
            case ObjectField(pointer=ptr, field=f, index=idx):
                return self.read(self.eval(ptr, env), f, None if idx is None else self.eval(idx, env))
            case ArrayElement(pointer=ptr, field=f, index=idx):
                return self.read(self.eval(ptr, env), f, self.eval(idx, env))
            case StructField(struct=sp, field=f):
                s = self.eval(sp, env)
                if f == _STRING_HEAD and (s is NULL or _string_word(s) is not None):
                    return s                    # a String's word 0: the union's dispatch word
                if not isinstance(s, Struct_) or f not in s.fields:
                    raise Stop(OPAQUE)
                return s.fields[f]
            case NewStruct(values=vs) | NewStructTyped(values=vs):
                return Struct_({n: self.eval(v, env) for n, v in vs})
            case GlobalFunction(name=n, object=o, external=False, c_symbol=None):
                return Fun(n, NULL if o is None else self.eval(o, env))
            case RuntimeInvoke(function=fname, parameters=ps):
                return self.runtime(fname, self.eval(ps, env))
            case IntegerEqualsConstant(value=v, const_val=c):
                x = self.eval(v, env)
                if isinstance(x, int):
                    return 1 if x == c else 0
                if c == 0 and (x is NULL or isinstance(x, (Obj, Ref))):
                    return 1 if x is NULL else 0           # a pointer against NULL
                if c == 0 and (w := _string_word(x)) is not None:
                    return 1 if w == 0 else 0                  # a String's word 0 against NULL
                raise Stop(OPAQUE)
            case VtableDiscriminator(value=v):
                return self.app.objects[self.class_of(self.eval(v, env))].discriminator
            case ObjectVtableEquals(value=v, class_name=cls) if cls is not None:
                return self.is_a(self.eval(v, env), cls)
            case NullPattern(tests=tests):
                for word, is_null in tests:
                    w = self.eval(word, env)
                    if isinstance(w, Atom) and _string_word(w) is None:
                        raise Stop(OPAQUE)
                    if _is_null_word(w) != is_null:
                        return 0
                return 1
            case FunctionField(fun=fp, part=part):
                # One word of a closure, as an enum packs one into two.
                f = self.eval(fp, env)
                if not isinstance(f, Fun):
                    raise Stop(OPAQUE)
                return Code(f.name) if part == "f" else f.env
            case MakeFunction(code=cp, env=ep):
                c = self.eval(cp, env)
                if c == 0:
                    c = Code(None)
                if not isinstance(c, Code):
                    raise Stop(OPAQUE)
                return Fun(c.name, self.eval(ep, env))
        return self.constant(p)

    def runtime(self, name: str, parameters: object) -> object:
        arguments = list(parameters.fields.values()) if isinstance(parameters, Struct_) else []
        if m := _INT_OP.match(name):
            return _int_op(int(m.group(1)), m.group(2), arguments)
        if m := _INT_CONV.match(name):
            if not isinstance(arguments[0], int):
                raise Stop(OPAQUE)
            return _wrap(arguments[0], int(m.group(1)))
        if m := _BIG_OP.match(name):
            return _big_op(m.group(1), arguments)
        if m := _BIG_FROM.match(name):
            if not isinstance(arguments[0], int):
                raise Stop(OPAQUE)
            return _big_atom(arguments[0])
        if m := _BIG_TO.match(name):
            b = _big(arguments[0])
            if b is None:
                raise Stop(OPAQUE)
            return _wrap(b, int(m.group(1)))
        if name == "str_hash":
            text = _text(arguments[0])
            if text is None:
                raise Stop(OPAQUE)
            return _str_hash(text)
        if name == "str_eq":
            a, b = _text(arguments[0]), _text(arguments[1])
            if a is None or b is None:
                raise Stop(OPAQUE)
            return 1 if a == b else 0
        if name == "str_length_int" and len(arguments) == 1:
            text = _text(arguments[0])
            if text is None:
                raise Stop(OPAQUE)
            return _big_atom(len(text.encode()))
        if name == "str_byte_at" and len(arguments) == 2:
            return _byte_at(_text(arguments[0]), _big(arguments[1]))
        if name == "str_concat_n" and arguments and isinstance(arguments[0], int) and len(arguments) == arguments[0] + 1:
            texts = [_text(x) for x in arguments[1:]]
            if any(t is None for t in texts):
                raise Stop(OPAQUE)
            joined = "".join(texts)
            if len(joined.encode()) > DATA_LIMIT:
                raise Stop(LARGE)
            return Atom(String(joined))
        if name == "str_ascii" and len(arguments) == 1:
            return _ascii(arguments[0])
        if name == "str_wchar" and len(arguments) == 1:
            return _wchar(arguments[0])
        if name == "str_slice" and len(arguments) == 3:
            return _slice(_text(arguments[0]), _big(arguments[1]), _big(arguments[2]))
        if name == "str_append" and len(arguments) == 2:
            a, b = _text(arguments[0]), _text(arguments[1])
            if a is None or b is None:
                raise Stop(OPAQUE)
            if len((a + b).encode()) > DATA_LIMIT:
                raise Stop(LARGE)
            return Atom(String(a + b))
        if name == "array_index_check" and len(arguments) == 2:
            i, bound = arguments
            if not isinstance(i, int) or not isinstance(bound, int):
                raise Stop(OPAQUE)
            if not 0 <= i < bound:
                raise Stop(ABORT)
            return i
        if name == "object_same" and len(arguments) == 2:
            return 1 if _same(arguments[0], arguments[1]) else 0
        raise Stop(OPAQUE)

    def target(self, f: RValue, env: dict) -> tuple[str, object]:
        match f:
            case VirtualFunction(name=slot, object=op):
                this = self.eval(op, env)
                impl = dict(self.app.objects[self.class_of(this)].functions).get(slot)
                if impl is None:
                    raise Stop(OPAQUE)
                return impl, this
            case GlobalFunction(external=True) | GlobalFunction(c_symbol=str()):
                raise Stop(EFFECT if f.impure else OPAQUE)
        v = self.eval(f, env)
        if not isinstance(v, Fun) or v.name is None:
            raise Stop(OPAQUE)
        return v.name, v.env

    def run_call(self, name: str, arguments: list) -> object:
        """One run: the call `name(arguments)`, numbered so that the objects it
        builds are known as its own."""
        self.runs += 1
        self.current_run = self.runs
        try:
            return self.call(name, NULL, arguments)
        finally:
            self.current_run = None

    def call(self, name: str, this: object, arguments: list) -> object:
        fn = self.app.functions.get(name)
        if fn is None or fn.future or fn.bypass_async:
            raise Stop(OPAQUE)
        if fn.foreign_symbol is not None:
            raise Stop(OPAQUE)
        if self.depth >= DEPTH_LIMIT:
            raise Stop(BUDGET)
        self.depth += 1
        try:
            return self.run(fn, this, arguments)
        finally:
            self.depth -= 1

    def _labels(self, fn: Function) -> dict[str, int]:
        if fn.name not in self.labels:
            self.labels[fn.name] = {op.name: i for i, op in enumerate(fn.ops) if isinstance(op, Label)}
        return self.labels[fn.name]

    def run(self, fn: Function, this: object, arguments: list) -> object:
        parameters = fn.params.fields
        if len(arguments) != len(parameters) - 1:
            raise Stop(OPAQUE)
        env: dict[str, object] = {parameters[0][0]: this}
        for (pname, _), a in zip(parameters[1:], arguments):
            env[pname] = a
        return self._execute(fn.ops, self._labels(fn), env, None, region=False)

    def run_region(self, ops: list, env: "_RegionEnv", entry: str | None) -> "_Exit":
        """One run of a stretch of a function's own code — a loop — entered
        from block `entry`, until it leaves: numbered as a call's run is, so
        the objects it builds are its own."""
        self.runs += 1
        self.current_run = self.runs
        try:
            labels = {op.name: i for i, op in enumerate(ops) if isinstance(op, Label)}
            return self._execute(ops, labels, env, entry, region=True)
        finally:
            self.current_run = None

    def _execute(self, ops, labels: dict[str, int], env, cur: str | None, region: bool):
        """Run `ops` from the first: a function's, to its Return; or a
        region's, to its first jump out of it or off its end (an _Exit)."""
        pc, prev = 0, None
        while True:
            self.steps += 1
            if self.steps > self.step_budget:
                raise Stop(BUDGET)
            if pc >= len(ops):
                if region:
                    return _Exit(None, cur)
                raise Stop(OPAQUE)
            op = ops[pc]
            pc += 1
            match op:
                case Label(name=n):
                    prev, cur = cur, n
                case Phi():
                    # The joined values all read the edge just taken, together.
                    phis = [op]
                    while pc < len(ops) and isinstance(ops[pc], Phi):
                        phis.append(ops[pc])
                        pc += 1
                    values = []
                    for phi in phis:
                        src = dict(phi.sources).get(prev)
                        if src is None:
                            raise Stop(OPAQUE)
                        values.append(self.eval(src, env))
                    for phi, v in zip(phis, values):
                        if not isinstance(phi.target, StackVariable):
                            raise Stop(OPAQUE)
                        env[phi.target.name] = v
                case Move(target=t, source=RuntimeInvoke(function="object_pin_set", parameters=NewStruct(
                        values=((_, po), (_, FieldOffset(field=fname)), (_, pv))))):
                    # A late write under the pin: the field is filled only if
                    # still empty, and the answer is what it held.
                    o, v = self.eval(po, env), self.eval(pv, env)
                    if self._programs(o, self.app.objects[self.class_of(o)]):
                        raise Stop(EFFECT)      # a write the program would see
                    held = self.read(o, fname, None)
                    if held is NULL and isinstance(o, Ref):
                        self.fills[(o.name, fname)] = v     # a [shareable] static's empty field
                    elif held is NULL:
                        self.write(o, fname, None, v)
                    self.store(t, held, env)
                case Move(target=t, source=RuntimeInvoke(function="object_unpin", parameters=ps)):
                    # The one runtime operation with an effect on the run's
                    # objects: the end of a construction's early pin.
                    o = self.eval(ps, env)
                    o = next(iter(o.fields.values()), None) if isinstance(o, Struct_) else None
                    if not isinstance(o, Obj):
                        raise Stop(OPAQUE)
                    o.pinned = False
                    self.store(t, o, env)
                case Move(target=t, source=s):
                    self.store(t, self.eval(s, env), env)
                case Jump(name=n):
                    if region and n not in labels:
                        return _Exit(n, cur)
                    pc = labels[n]
                case JumpIf(label=n, condition=c, invert=inv):
                    v = self.eval(c, env)
                    if not isinstance(v, int):
                        raise Stop(OPAQUE)
                    if (v != 0) != inv:
                        if region and n not in labels:
                            return _Exit(n, cur)
                        pc = labels[n]
                case NewObject(name=cls, register=reg, size=size, pinned=pinned):
                    obj = self.app.objects.get(cls)
                    if obj is None or obj.is_mutable or obj.is_foreign:
                        raise Stop(OPAQUE)
                    items = None
                    if size is not None:
                        n = self.eval(size, env)
                        if not isinstance(n, int) or n < 0:
                            raise Stop(OPAQUE)
                        if n * 8 > DATA_LIMIT:
                            raise Stop(LARGE)
                        elem = obj.fields.fields[-1][1]
                        items = [_zero(elem.type if isinstance(elem, Array) else elem)] * n
                    o = Obj(cls, items, self.current_run)
                    o.pinned = pinned
                    self.store(reg, o, env)
                case Call(function=GlobalFunction(c_symbol="yafl_pin" | "yafl_unpin" as sym), parameters=ps,
                          register=reg):
                    # The stdlib's pin and unpin (System::Internal): a lock the
                    # run, alone, needs no part of. Its writes are its own.
                    arguments = self.eval(ps, env)
                    target = next(iter(arguments.fields.values()), None) if isinstance(arguments, Struct_) else None
                    if not isinstance(target, (Obj, Ref)):
                        raise Stop(OPAQUE)
                    if reg is not None:
                        self.store(reg, target if sym == "yafl_pin" else Struct_({}), env)
                case Call(function=f, parameters=ps, register=reg, impure=impure):
                    if impure or getattr(f, "impure", False):
                        raise Stop(EFFECT)
                    name, callee_this = self.target(f, env)
                    arguments = self.eval(ps, env)
                    result = self.call(name, callee_this,
                                       list(arguments.fields.values()) if isinstance(arguments, Struct_) else [])
                    if reg is not None:
                        self.store(reg, result, env)
                case Return(value=v):
                    if region:
                        raise Stop(OPAQUE)      # a loop that returns from its function
                    return self.eval(v, env)
                case _:
                    raise Stop(OPAQUE)

    def store(self, target: RValue, value: object, env: dict) -> None:
        match target:
            case StackVariable(name=n):
                env[n] = value
            case ObjectField(pointer=ptr, field=f, index=idx):
                self.write(self.eval(ptr, env), f, None if idx is None else self.eval(idx, env), value)
            case GlobalVariable():
                raise Stop(EFFECT)
            case _:
                raise Stop(OPAQUE)


# ── Emitting a value as constants ────────────────────────────────────────────

class Emitter:
    """Turns a finished value into RParams, each object it built a static.
    `known` names the objects earlier values already made static. A static is
    named `prefix` (static_name_start) and the next of `counter`, the owner's
    count."""
    def __init__(self, machine: Machine, counter: list[int], known: dict[int, str], prefix: str):
        self.m = machine
        self.counter = counter
        self.prefix = prefix
        self.known = known
        self.names: dict[int, str] = {}
        self.globals: dict[str, Global] = {}
        self.literals: set[str] = set()         # the names of those globals that are literals

    def value(self, v: object, ty: Type, in_static: bool) -> RValue:
        """`v` as an RValue of type `ty`; in a static initialiser, or in code."""
        match v:
            case int():
                if isinstance(ty, Int):
                    return Integer(v, ty.precision)
                if isinstance(ty, IntPointer):
                    return Integer(v, 64) if v else ZeroOf(ty)
                raise Stop(OPAQUE)
            case Atom(rparam=rp, home=home):
                if in_static:
                    return rp
                if home is not None:
                    return GlobalVariable(self.m.app.globals[home].type, home)
                if isinstance(rp, String) or (isinstance(rp, Integer) and rp.precision == 0):
                    return self.literal(rp)
                return rp
            case _Null():
                return NullPointer() if isinstance(ty, DataPointer) else ZeroOf(ty)
            case Ref(name=n):
                return StaticObjectReference(n) if in_static else GlobalVariable(DataPointer(), n)
            case Obj():
                return self.object(v, in_static)
            case Fun(name=None) | Code(name=None):
                return ZeroOf(ty)
            case Code(name=n):
                # The code word alone: an integer the C compiler takes as a
                # constant, in a static initialiser too (FunctionField.to_c).
                if not isinstance(ty, IntPointer):
                    raise Stop(OPAQUE)
                return FunctionField(GlobalFunction(n), "f")
            case Fun(name=n, env=e):
                if not isinstance(ty, FunctionPointer):
                    raise Stop(OPAQUE)
                return GlobalFunction(n, None if e is NULL else self.value(e, DataPointer(), in_static))
            case Struct_(fields=fs):
                if not isinstance(ty, Struct) or {n for n, _ in ty.fields} != set(fs):
                    raise Stop(OPAQUE)
                values = tuple((n, self.value(fs[n], ft, in_static)) for n, ft in ty.fields)
                return NewStruct(values) if in_static else NewStructTyped(ty, values)
        raise Stop(OPAQUE)

    def literal(self, rp: RValue) -> GlobalVariable:
        """A global holding bigint or string literal `rp`, for code to read."""
        name = literal_name(rp)
        self.globals.setdefault(name, Global(name=name, type=rp.get_type(), init=rp))
        self.literals.add(name)
        return GlobalVariable(rp.get_type(), name)

    def object(self, o: Obj, in_static: bool) -> RValue:
        n = self.static(o)
        return StaticObjectReference(n) if in_static else GlobalVariable(DataPointer(), n)

    def static(self, o: Obj) -> str:
        if id(o) in self.known:
            return self.known[id(o)]
        if id(o) in self.names:
            return self.names[id(o)]
        obj = self.m.app.objects[o.cls]
        fields, items = _shape(obj, o, shared=True)
        name = f"{self.prefix}{self.counter[0]}"
        self.counter[0] += 1
        self.names[id(o)] = name
        values = []
        for fname, ftype in obj.fields.fields[1:]:
            if isinstance(ftype, Array):
                values.append((fname, InitArray(ftype.type, tuple(
                    self.value(x, ftype.type, True) for x in items or ()))))
            elif fname == "$hash":
                values.append((fname, ZeroOf(ftype)))
            else:
                values.append((fname, self.value(fields.get(fname, _zero(ftype)), ftype, True)))
        self.globals[name] = Global(name=name, type=DataPointer(), init=NewStruct(tuple(values)),
                                    object_name=o.cls)
        return name


def _shape(obj: Object, o: Obj, shared: bool) -> tuple[dict, list | None]:
    """An object's fields and items as a literal holds them.

    A [pinnable] object has slots a late write may still fill: a fresh one
    per run is fine, but one SHARED by every run only when its class is
    [shareable]. One with a capacity is late-written only into the room past
    its length, and the runtime's compaction already trims that room away
    (capacity reset to the length): so a literal has none."""
    if o.pinned:
        raise Stop(SHARED)                      # a construction still under way
    if not obj.is_pinnable:
        return o.fields, o.items
    if shared and not obj.is_shareable:
        raise Stop(SHARED)
    cap, ln = obj.capacity_field, obj.length_field
    if cap is None or ln is None or o.items is None:
        return o.fields, o.items
    n = o.fields.get(ln, 0)
    if not isinstance(n, int) or not 0 <= n <= len(o.items):
        raise Stop(OPAQUE)
    return {**o.fields, cap: n}, o.items[:n]


def _objects_in(v: object) -> list:
    """The objects a value holds directly: itself, or inside a struct or a
    closure's environment."""
    if isinstance(v, Obj):
        return [v]
    if isinstance(v, Struct_):
        return [o for x in v.fields.values() for o in _objects_in(x)]
    if isinstance(v, Fun):
        return _objects_in(v.env)
    return []


def _same(a: object, b: object) -> bool:
    """`object_same`: one object, by identity."""
    if isinstance(a, Obj) or isinstance(b, Obj):
        return a is b
    if isinstance(a, (Ref, _Null)) and isinstance(b, (Ref, _Null)):
        return a == b
    raise Stop(OPAQUE)


# ── A function's constants ───────────────────────────────────────────────────

def _construction_stores(ops: list, once: set[str]) -> dict[str, list[Move]]:
    """The constructions of a function: each object a NewObject makes, born
    unpinned, into a register assigned once, whose every store is a FRESH
    initialisation store — straight-line after the NewObject, before anything
    can see the object. Such an object is its stores: nothing else writes it.

    A later store through a register no NewObject assigns (a copy of one, a
    merge of branches, a parameter once inlined) may reach any object of its
    class, so no construction of that class is one."""
    allocated = {op.register.name for op in ops
                 if isinstance(op, NewObject) and isinstance(op.register, StackVariable)}
    news = {op.register.name: op for op in ops
            if isinstance(op, NewObject) and isinstance(op.register, StackVariable)
            and op.register.name in once and not op.pinned}
    stores: dict[str, list[Move]] = {n: [] for n in news}
    elsewhere: set[str] = set()     # classes written later through another name
    for op in ops:
        if not (isinstance(op, Move) and isinstance(op.target, ObjectField)):
            continue
        ptr, later = op.target.pointer, not op.target.fresh or op.target.fill
        if isinstance(ptr, StackVariable) and ptr.name in stores:
            if later:
                news.pop(ptr.name, None)        # written later: not a literal
            else:
                stores[ptr.name].append(op)
        elif later and not (isinstance(ptr, StackVariable) and ptr.name in allocated):
            elsewhere.add(op.target.object_name)
    return {n: stores[n] for n, new in news.items() if new.name not in elsewhere}


class Constants:
    """A function's constant variables. The IR is SSA: a variable assigned
    once holds its value wherever it is read. One assigned by a Move whose
    source is constant is a constant; one a construction makes, whose stores
    are all constant, is a LITERAL object — the same object every time it is
    asked for. A Move's value is evaluated on demand, in any order, and
    afresh each time (a run may since have linked onto an object it reads);
    the constructions are built once, up front, in op order."""
    def __init__(self, machine: "Machine", ops: list):
        self.machine = machine
        defs: dict[str, int] = {}
        for op in ops:
            for t in op.targets():
                if isinstance(t, StackVariable):
                    defs[t.name] = defs.get(t.name, 0) + 1
        self.once = {n for n, k in defs.items() if k == 1}
        self.sources: dict[str, RValue] = {}
        for op in ops:
            if isinstance(op, Move):
                self.define(op.target, op.source)
        self.news = {op.register.name: op for op in ops if isinstance(op, NewObject)}
        self.builds = _construction_stores(ops, self.once)
        self.values: dict[str, object] = {}
        self.registers: dict[int, str] = {}     # id(literal object) -> its register
        self.active: set[str] = set()
        # The constructions, built once, up front, in op order: each from the
        # constants and constructions before it.
        for name in self.builds:
            try:
                o = self.__build(name)
            except Stop:
                continue
            self.values[name] = o
            self.registers[id(o)] = name

    def define(self, target: RValue, source: RValue) -> None:
        if isinstance(target, StackVariable) and target.name in self.once:
            self.sources[target.name] = source

    def adopt(self, name: str, o: "Obj") -> None:
        """`name` now holds literal object `o` (a construction just written)."""
        self.values[name] = o
        self.registers[id(o)] = name

    def __getitem__(self, name: str) -> object:
        if name in self.values:
            return self.values[name]
        if name in self.active or name not in self.sources:
            raise Stop(OPAQUE)
        self.active.add(name)
        try:
            return self.machine.eval(self.sources[name], self)
        finally:
            self.active.discard(name)

    def __build(self, name: str) -> "Obj":
        new = self.news[name]
        obj = self.machine.app.objects.get(new.name)
        if obj is None or obj.is_mutable or obj.is_foreign:
            raise Stop(OPAQUE)
        items = None
        if new.size is not None:
            n = self.machine.eval(new.size, self)
            if not isinstance(n, int) or n < 0:
                raise Stop(OPAQUE)
            elem = obj.fields.fields[-1][1]
            items = [_zero(elem.type if isinstance(elem, Array) else elem)] * n
        o = Obj(new.name, items)
        for store in self.builds[name]:
            index = store.target.index
            value = self.machine.eval(store.source, self)
            if index is None:
                o.fields[store.target.field] = value
            else:
                i = self.machine.eval(index, self)
                if not isinstance(i, int) or items is None or not 0 <= i < len(items):
                    raise Stop(OPAQUE)
                items[i] = value
        return o


def _constant_args(machine: Machine, ps: RValue, consts: Constants) -> list | None:
    """The call's arguments, if every one is a compile-time constant."""
    try:
        args = machine.eval(ps, consts)
    except Stop:
        return None
    return list(args.fields.values()) if isinstance(args, Struct_) else None


def skipped(name: str) -> bool:
    """Machinery whose calls are never candidates."""
    return (name.startswith(_FETCH_PREFIX) or name.startswith("future_run$")
            or name in ("__entrypoint__", lowering.eager_globals.START))


# ── Stage 1: a literal and a call make a new literal ─────────────────────────

class Builder(Emitter):
    """Writes a value back into code: each object a construction — a NewObject
    and its fresh stores, children first — unless it is a literal the function
    already builds — earlier in the same block, so its register holds it here
    — and the run did not write, whose register it reuses."""
    def __init__(self, machine: Machine, counter: list[int], consts: Constants,
                 prefix: str, first: int, available: set[str]):
        super().__init__(machine, counter, {}, prefix)
        self.consts = consts
        self.available = available
        self.first = first
        self.ops: list = []
        self.vars: list[tuple[str, Type]] = []
        self.built: dict[int, StackVariable] = {}
        self.objects: list[tuple[str, Obj]] = []
        self.shaped: list[tuple[Obj, dict, list | None]] = []
        self.stores = 0

    def __unchanged(self, o: Obj, seen: frozenset[int] = frozenset()) -> bool:
        """The run wrote neither `o` nor anything it reaches: the construction
        that built it still builds this value. (A list node the run did not
        write still reaches the one it did — its tail, newly linked.) `seen`
        is the path here: a cycle back onto it reaches nothing new. Nothing is
        remembered between queries, so no answer rests on a path's guess."""
        if id(o) in seen:
            return True
        if id(o) in self.m.written:
            return False
        inner = seen | {id(o)}
        return all(self.__unchanged(x, inner) for v in list(o.fields.values()) + list(o.items or ())
                   for x in _objects_in(v))

    def object(self, o: Obj, in_static: bool) -> RValue:
        # An object already made static (a fill, or what a fill holds) is
        # emitted as that static.
        if in_static or id(o) in self.names:
            return Emitter.object(self, o, in_static)
        if id(o) in self.built:
            return self.built[id(o)]
        reg_name = self.consts.registers.get(id(o))
        if reg_name is not None and reg_name in self.available and self.__unchanged(o):
            return StackVariable(DataPointer(nonnull=True), reg_name)
        obj = self.m.app.objects[o.cls]
        fields, items = _shape(obj, o, shared=False)
        self.shaped.append((o, fields, items))
        values = [(fname, ftype, self.value(fields.get(fname, _zero(ftype)), ftype, False))
                  for fname, ftype in obj.fields.fields[1:]
                  if not isinstance(ftype, Array) and fname != "$hash"]
        elem = obj.fields.fields[-1]
        item_values = ([self.value(x, elem[1].type, False) for x in items]
                       if items is not None and isinstance(elem[1], Array) else None)
        reg = StackVariable(DataPointer(nonnull=True), f"{_VARIABLE_PREFIX}{self.first + len(self.vars)}")
        self.vars.append((reg.name, reg.type))
        self.ops.append(NewObject(o.cls, reg, None if item_values is None else Integer(len(item_values), 32)))
        for fname, ftype, rp in values:
            self.ops.append(Move(ObjectField(ftype, reg, o.cls, fname, None, fresh=True), rp))
        for i, rp in enumerate(item_values or ()):
            self.ops.append(Move(ObjectField(elem[1].type, reg, o.cls, elem[0], Integer(i, 32), fresh=True), rp))
        self.stores += len(values) + len(item_values or ())
        if self.stores * 8 > DATA_LIMIT:
            raise Stop(LARGE)
        self.built[id(o)] = reg
        self.objects.append((reg.name, o))
        return reg


def single_edge_copies(fn: Function) -> Function:
    """Each run of Phis of one edge (a block with one predecessor left) as
    the Moves they are. Phis read their sources together, so a run is turned
    into Moves only when none of its sources reads one of its targets."""
    ops = list(fn.ops)
    out: list[Operation] = []
    i = 0
    while i < len(ops):
        if not isinstance(ops[i], Phi):
            out.append(ops[i])
            i += 1
            continue
        j = i
        while j < len(ops) and isinstance(ops[j], Phi):
            j += 1
        run = ops[i:j]
        targets = {p.target.name for p in run if isinstance(p.target, StackVariable)}
        reads = {x.name for p in run for _, v in p.sources for x in v.flatten() if isinstance(x, StackVariable)}
        if all(len(p.sources) == 1 for p in run) and not targets & reads:
            out.extend(Move(p.target, p.sources[0][1]) for p in run)
        else:
            out.extend(run)
        i = j
    return dataclasses.replace(fn, ops=tuple(out))

def _next_index(names, prefix: str) -> int:
    """One past the highest N among the names `prefix`N: where an earlier
    round's numbering left off."""
    taken = [int(n[len(prefix):]) for n in names
             if n.startswith(prefix) and str(_digits(n[len(prefix):])) == n[len(prefix):]]
    return max(taken) + 1 if taken else 0


def _digits(rest: str) -> int | None:
    """The number `rest` spells in ASCII digits alone, or None."""
    return int(rest) if rest.isascii() and rest.isdigit() else None


def _rejoined(ops: list, exits: list) -> list:
    """Each run loop's blocks are one now, its head's: a Phi where the run
    left keeps the edge it left by, from the head; every other edge from the
    loop's blocks is gone."""
    for target, left, head, inside in exits:
        out, current = [], None
        for op in ops:
            if isinstance(op, Label):
                current = op.name
            elif isinstance(op, Phi):
                taken = current == target
                op = dataclasses.replace(op, sources=tuple(
                    (head if taken and label == left else label, v) for label, v in op.sources
                    if label not in inside or (taken and label == left)))
            out.append(op)
        ops = out
    return ops


def _as_statics(v: object, names: dict[int, str]) -> object:
    """`v` with each object `names` made static read as that static: code
    that holds one holds the static, so a later run reaches the static — and
    a late write into it is a fill, as at run time."""
    match v:
        case Obj() if id(v) in names:
            return Ref(names[id(v)])
        case Struct_(fields=fs):
            return Struct_({n: _as_statics(x, names) for n, x in fs.items()})
        case Fun(env=e):
            return dataclasses.replace(v, env=_as_statics(e, names))
    return v


class _Stage1:
    """Stage 1 over one file's functions, against the program view as the
    round began: what the file folds it sees as it goes, what another file
    folds only in the next round. `made`: the globals its runs made, and the
    program's statics whose empty fields they filled. `literals`: the names
    of those that are literals, named by their values."""
    def __init__(self, program: Application, step_budget: int):
        self.app = dataclasses.replace(program, functions=dict(program.functions), globals=dict(program.globals))
        self.machine = Machine(self.app, step_budget)
        self.made: dict[str, Global] = {}
        self.literals: set[str] = set()
        self.ran_loops = False

    def run(self, names: list[str]) -> None:
        for name in names:
            if not skipped(name):
                self.fold_function(name)

    def fold_function(self, name: str) -> None:
        fn = self.app.functions[name]
        ops = list(fn.ops)
        consts = Constants(self.machine, ops)
        # Stage 1 runs in rounds (compiler.py): each numbers the function's
        # statics, and its new variables, on from the last round's.
        self.counter = [fn.statics_made]
        self.prefix = static_name_start(_STATIC_PREFIX, name)
        self.new_vars: list[tuple[str, Type]] = []
        self.var_base = _next_index(dict(fn.stack_vars.fields), _VARIABLE_PREFIX)
        out: list = []
        changed = False
        # The constructions built earlier in the current block: there, and
        # only there, their registers are certain to hold them.
        available: set[str] = set()
        block: str | None = None                # the current block's label
        exits: list[tuple[str, str | None, str | None, set[str]]] = []
        jumps: dict[str, list[int]] = {}        # each label's branches in, by op index
        for j, op in enumerate(ops):
            for t in op.branch_targets():
                jumps.setdefault(t, []).append(j)
        i = 0
        while i < len(ops):
            op = ops[i]
            loop = self.fold_loop(fn, ops, jumps, i, consts, available, block, out) \
                if isinstance(op, Label) else None
            if loop is not None:
                replacement, i, exit_ = loop
                out.extend(replacement)
                exits.append(exit_)
                block = op.name                 # the loop's head now labels its values
                changed = True
                continue
            if isinstance(op, Label):
                available = set()
                block = op.name
            folded = self.fold_op(op, consts, available)
            if folded is None:
                out.append(op)
                if isinstance(op, NewObject) and isinstance(op.register, StackVariable):
                    available.add(op.register.name)
            else:
                out.extend(folded)
                changed = True
            i += 1
        out = _rejoined(out, exits)
        if changed:
            stack_vars = dataclasses.replace(fn.stack_vars, fields=fn.stack_vars.fields + tuple(self.new_vars))
            fn = dataclasses.replace(fn, ops=tuple(_drop_dead_constructions(out)), stack_vars=stack_vars,
                                     statics_made=self.counter[0])
            if exits:
                # The exits the runs did not take are unreached now: strip
                # them, and the joins they fed are copies for the next round.
                fn = single_edge_copies(fn.strip_unused_operations())
                self.ran_loops = True
            self.app.functions[name] = fn

    def fold_op(self, op: Operation, consts: Constants, available: set[str]) -> list | None:
        """The ops that replace `op` when it folds, or None (ldFoldOp)."""
        match op:
            case Call():
                return self.fold_call(op, consts, available)
            case Move():
                return self.fold_invoke(op, consts, available)
        return None

    # ── Folding a call ───────────────────────────────────────────────────────

    def fold_call(self, op: Call, consts: Constants, available: set[str]) -> list | None:
        """The ops that build the call's value, ending in the Move into its
        register; or None when the call stays."""
        f = op.function
        if not isinstance(f, GlobalFunction) or f.object is not None or f.external or f.c_symbol:
            return None
        callee = self.app.functions.get(f.name)
        if callee is None or skipped(f.name) or op.register is None or op.musttail or op.impure:
            return None
        arguments = _constant_args(self.machine, op.parameters, consts)
        if arguments is None:
            return None
        m = self.machine
        m.fresh()
        start = self.counter[0]
        builder = self.builder_for(consts, available)
        try:
            value = m.run_call(f.name, arguments)
            filled = self.emit_fills(builder)
            rp = builder.value(value, callee.result, False)
        except Stop:
            self.counter[0] = start
            return None
        finally:
            m.fills = {}                        # the run's, written or dropped
        self.commit_into(builder, filled, consts, available)
        consts.define(op.register, rp)
        self.new_vars.extend(builder.vars)
        return builder.ops + [Move(op.register, rp)]

    # ── Folding a runtime operation in the code ──────────────────────────────

    def fold_invoke(self, op: Move, consts: Constants, available: set[str]) -> list | None:
        """A runtime operation on constants in the code itself (joining
        strings, an interpolation): its value, when it is a constant the
        interpreter carries whole, becomes a literal."""
        src = op.source
        if not (isinstance(src, RuntimeInvoke) and isinstance(op.target, StackVariable)) \
                or src.function in ("object_pin_set", "object_unpin"):
            return None
        m = self.machine
        m.fresh()
        try:
            value = m.eval(src, consts)
        except Stop:
            return None
        if not isinstance(value, Atom):
            return None
        start = self.counter[0]
        builder = self.builder_for(consts, available)
        try:
            rp = builder.value(value, op.target.type, False)
        except Stop:
            self.counter[0] = start
            return None
        self.commit_into(builder, {}, consts, available)
        consts.define(op.target, rp)
        return builder.ops + [dataclasses.replace(op, source=rp)]

    # ── Folding a loop of the function's own code ────────────────────────────

    def fold_loop(self, fn: Function, ops: list, jumps: dict[str, list[int]], i: int, consts: Constants,
                  available: set[str], block: str | None, out: list):
        """`ops[i]` is a Label; when it heads a loop of the function's own
        code — one entered only here, from `block` (falling in, or by the
        jump just before it), its starting values constants — run it. On
        success: the loop's head label, then the ops that build what it
        leaves (each variable it defines and the code after it reads), then
        a jump to where it left — its own block, so the block it was entered
        from keeps every edge it had; the index after the loop; and what the
        Phis that named its blocks need rewritten. Else None."""
        head = ops[i].name
        back = [j for j in jumps.get(head, ()) if j > i]
        if not back:
            return None
        end = max(back) + 1
        region = ops[i:end]
        inside = {op.name for op in region if isinstance(op, Label)}
        for label in inside:
            for j in jumps.get(label, ()):
                if not (i <= j < end) and not (j == i - 1 and label == head and isinstance(ops[j], Jump)):
                    return None                 # entered elsewhere
        before = out[-1] if out else None
        if before is not None and not before.falls_through() and \
                not (isinstance(before, Jump) and before.name == head):
            return None
        m = self.machine
        m.fresh()
        env = _RegionEnv(consts)
        try:
            exit_ = m.run_region(region, env, block)
            return self.loop_values(fn, ops, i, end, consts, available, inside, exit_, env)
        except Stop:
            return None
        finally:
            m.fills = {}                        # the run's, written or dropped

    def loop_values(self, fn: Function, ops: list, i: int, end: int, consts: Constants,
                    available: set[str], inside: set[str], exit_: "_Exit", env: "_RegionEnv"):
        """What fold_loop gives for a loop that ran and left by `exit_`, or None."""
        head = ops[i].name
        target = exit_.label
        if target is None:
            after = ops[end] if end < len(ops) else None
            if not isinstance(after, Label):
                return None                     # off its end into the next block's code
            target = after.name
        defined = {t.name for op in ops[i:end] for t in op.targets() if isinstance(t, StackVariable)}
        read: set[str] = set()
        for j, op in enumerate(ops):
            if i <= j < end:
                continue
            if isinstance(op, Phi):
                for label, v in op.sources:
                    if label not in inside or label == exit_.block:
                        read |= {x.name for x in v.flatten() if isinstance(x, StackVariable)}
            else:
                own = {t.name for t in op.targets() if isinstance(t, StackVariable)}
                read |= {x.name for x in op.all_params() if isinstance(x, StackVariable)} - own
        live = sorted(defined & read)
        if any(n not in env.local for n in live):
            return None
        types = dict(fn.stack_vars.fields)
        if any(n not in types for n in live):
            return None
        # What it leaves, written back as one struct of its values, in name order.
        shape = Struct(tuple((n, types[n]) for n in live))
        start = self.counter[0]
        builder = self.builder_for(consts, available)
        try:
            filled = self.emit_fills(builder)
            packed = builder.value(Struct_({n: env.local[n] for n in live}), shape, False)
        except Stop:
            self.counter[0] = start
            return None
        values = [(n, types[n], rp) for n, rp in packed.values]
        self.commit_into(builder, filled, consts, available)
        moves = []
        for n, ty, rp in values:
            consts.define(StackVariable(ty, n), rp)
            moves.append(Move(StackVariable(ty, n), rp))
        self.new_vars.extend(builder.vars)
        return [ops[i]] + builder.ops + moves + [Jump(target)], end, (target, exit_.block, head, inside)

    # ── The statics a run filled ─────────────────────────────────────────────

    def emit_fills(self, builder: "Builder") -> dict[str, Global]:
        """The statics the run late-wrote, each with its filled field: the
        values written first, as statics too (a static holds no code-built
        object), so that what the call returns shares them."""
        m = self.machine
        filled: dict[str, Global] = {}
        for (name, field), v in sorted(m.fills.items(), key=lambda kv: kv[0]):
            g = filled.get(name) or self.app.globals[name]
            ftype = dict(self.app.objects[g.object_name].fields.fields)[field]
            rp = builder.value(v, ftype, True)
            filled[name] = dataclasses.replace(g, init=NewStruct(tuple(
                (n, rp if n == field else x) for n, x in g.init.values)))
        for name in filled:
            m.statics.pop(name, None)           # decoded afresh, filled, from here on
        return filled

    # ── Keeping a fold ───────────────────────────────────────────────────────

    def builder_for(self, consts: Constants, available: set[str]) -> "Builder":
        """A Builder writing a value back into the function being folded, its
        variables numbered on from those already added."""
        return Builder(self.machine, self.counter, consts, self.prefix, self.var_base + len(self.new_vars),
                       available)

    def commit_into(self, builder: "Builder", filled: dict[str, Global], consts: Constants,
               available: set[str]) -> None:
        """What a folded value needs, kept: the statics its run filled, its
        statics and literals, and its constructions as the function's own."""
        self.app.globals.update(filled)
        self.made.update(filled)
        # The literals ARE their shapes from here on: what the code builds is
        # what a later run reads — an object made static, the static.
        for o, fields, items in builder.shaped:
            o.fields = {n: _as_statics(x, builder.names) for n, x in fields.items()}
            o.items = None if items is None else [_as_statics(x, builder.names) for x in items]
        self.app.globals.update(builder.globals)
        self.made.update(builder.globals)
        self.literals.update(builder.literals)
        for reg_name, o in builder.objects:
            consts.adopt(reg_name, o)
            available.add(reg_name)


def fold_literal_calls(files: list[ApplicationFile], step_budget: int = STEP_LIMIT
                       ) -> tuple[list[ApplicationFile], bool]:
    """Stage 1: each call whose arguments are literals is run, and its value
    written back as constructions — a literal for the next call to consume;
    and whether another round may find more, a loop of a function's own code
    having been run. A run of more than `step_budget` operations stops, and
    its call stays.

    Each file folds its own functions against the program as the round began
    (a run may call into any file). Two files may each have filled the same
    static's empty field, as two appends onto one list global's last node:
    the earlier file's folds are kept, and the later file's wait for another
    round, which sees the fill. A static a file's folds made is that file's;
    a literal, named by its value, belongs to no one file, so it is the
    program's own."""
    program = program_application(files)

    def folded(application: Application) -> _Stage1:
        stage = _Stage1(program, step_budget)
        stage.run(list(application.functions))
        return stage

    # What each file keeps, and the program's statics that the kept folds
    # filled.
    nothing_folded = _Stage1(program, step_budget)
    kept: list[_Stage1] = []
    fills: dict[str, Global] = {}
    again = False
    for stage in scan_each_file(files, folded):
        filled = {name: global_ for name, global_ in stage.made.items()
                  if name in program.globals and name not in stage.literals}
        waits = not filled.keys().isdisjoint(fills)
        again = again or waits or stage.ran_loops
        kept.append(nothing_folded if waits else stage)
        if not waits:
            fills.update(filled)

    def with_folds(file: ApplicationFile, stage: _Stage1) -> ApplicationFile:
        """The file with its own folds, and every file's fills of its
        statics."""
        own = file.application
        statics = {name: global_ for name, global_ in stage.made.items()
                   if name not in program.globals and name not in stage.literals}
        return dataclasses.replace(file, application=dataclasses.replace(
            own, functions={name: stage.app.functions[name] for name in own.functions},
            globals={**{name: fills.get(name, global_) for name, global_ in own.globals.items()}, **statics}))

    literals = [stage.made[name] for stage in kept for name in stage.made if name in stage.literals]
    return added_to_program(each_file_with(files, kept, with_folds), globals=literals), again


# ── Stage 1: dropping what folding left unread ──────────────────────────────

def _drop_dead_constructions(ops: list) -> list:
    """Remove what folding left unread: each construction (a NewObject and its
    initialisation stores) whose object nothing else reads, and each plain
    Move into a variable nothing reads. To a fixpoint — a dead parent was the
    one reader of its children, a dead copy the one reader of its source."""
    def own(op) -> str | None:
        if (isinstance(op, Move) and isinstance(op.target, ObjectField) and op.target.fresh
                and isinstance(op.target.pointer, StackVariable)):
            return op.target.pointer.name
        return None

    while True:
        news = {op.register.name for op in ops
                if isinstance(op, NewObject) and isinstance(op.register, StackVariable)}
        read: set[str] = set()
        for op in ops:
            if isinstance(op, NewObject):
                if op.size is not None:
                    read.update(p.name for p in op.size.get_live_vars())
                continue
            mine = own(op)
            if mine is not None and mine in news:
                read.update(p.name for p in op.source.get_live_vars())
                if op.target.index is not None:
                    read.update(p.name for p in op.target.index.get_live_vars())
                continue
            live, _ = op.get_live_vars()
            read.update(p.name for p in live)
            read.update(p.name for p in op.saved_vars)
        dead_news = news - read
        kept = []
        for op in ops:
            if isinstance(op, NewObject) and isinstance(op.register, StackVariable) and op.register.name in dead_news:
                continue
            if own(op) in dead_news:
                continue
            if (isinstance(op, Move) and isinstance(op.target, StackVariable) and not op.keep
                    and op.target.name not in read):
                continue
            kept.append(op)
        if len(kept) == len(ops):
            return ops
        ops = kept


# ── Stage 2 helper: a global whose initialiser is a literal ──────────────────

def lazy_globals(files: list[ApplicationFile]) -> int:
    """How many globals are still lazy: computed at run time on first read."""
    return sum(1 for file in files for global_ in file.application.globals.values() if _is_lazy(global_))


def _is_lazy(global_: Global) -> bool:
    return global_.object_name is not None and global_.object_name.startswith(_STUB_PREFIX)


def settle_globals(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """Each lazy global whose initialiser just returns a constant is that
    constant: every read of it becomes the constant, and its forcing at
    startup goes, so the global and its initialiser fall away. Each file
    settles its own globals, against the program, then rewrites its own
    functions' reads of every file's. A constant that needs literal globals
    of its own (a computed string) brings them, named by their values, into
    the program's own file; an object stays for stage 2's statics."""
    program = program_application(files)

    def settled_in(application: Application) -> tuple[dict[str, RValue], dict[str, Global]]:
        """One file's settled globals, each with its constant, and the
        literal globals the constants read."""
        machine = Machine(program)
        settled: dict[str, RValue] = {}
        literals: dict[str, Global] = {}
        for name, global_ in application.globals.items():
            constant = _settled_constant(machine, global_) if _is_lazy(global_) else None
            if constant is not None:
                settled[name], emitter = constant
                literals.update(emitter.globals)
        return settled, literals

    found = scan_each_file(files, settled_in)
    settled = {name: constant for constants, _literals in found for name, constant in constants.items()}
    if not settled:
        return files

    def read_of(source: RValue) -> RValue | None:
        """The constant an eager global's read stands for (eager_globals made
        each read a Move of the stub's `value`)."""
        if (isinstance(source, ObjectField) and source.field == "value" and source.index is None
                and isinstance(source.pointer, GlobalVariable) and source.pointer.name in settled):
            return settled[source.pointer.name]
        return None

    def rewritten(function: Function) -> Function:
        ops = []
        for op in function.ops:
            callee = op.function if isinstance(op, Call) else None
            if (isinstance(callee, GlobalFunction) and callee.name.startswith(_FETCH_PREFIX)
                    and isinstance(callee.object, GlobalVariable) and callee.object.name in settled
                    and not op.musttail):
                # A read of the global, or its forcing at startup (which reads
                # nothing): its initialiser has nothing left to do.
                if op.register is not None:
                    ops.append(Move(op.register, settled[callee.object.name]))
            elif isinstance(op, Move) and read_of(op.source) is not None:
                ops.append(dataclasses.replace(op, source=read_of(op.source)))
            else:
                ops.append(op)
        return dataclasses.replace(function, ops=tuple(ops)) if ops != list(function.ops) else function

    return added_to_program(each_function(files, rewritten),
                            globals=[global_ for _constants, literals in found for global_ in literals.values()])


def _settled_constant(machine: Machine, global_: Global) -> tuple[RValue, Emitter] | None:
    """The constant lazy global `global_`'s initialiser returns, and the
    emitter that wrote it, holding the literal globals it reads; None when it
    does more than return a constant."""
    closure = dict(global_.init.values).get("closure") if isinstance(global_.init, NewStruct) else None
    function = machine.app.functions.get(closure.name) if isinstance(closure, GlobalFunction) else None
    if function is None or not all(isinstance(op, (Move, Return)) for op in function.ops):
        return None
    returned = function.ops[-1] if function.ops else None
    if not isinstance(returned, Return):
        return None
    constants = Constants(machine, list(function.ops))
    emitter = Emitter(machine, [0], {}, static_name_start(_STATIC_PREFIX, global_.name))
    try:
        value = machine.eval(returned.value, constants)
        constant = emitter.value(value, function.result, False)
    except Stop:
        return None
    return None if isinstance(value, Obj) or not _settles(constant) else (constant, emitter)


def _settles(rp: RValue) -> bool:
    """A constant that is the same value read anywhere: a literal, or a
    static object or literal global named in place."""
    return all(isinstance(p, (Integer, String, Float, NullPointer, ZeroOf, GlobalVariable, GlobalFunction,
                              NewStructTyped, StaticObjectReference))
               for p in rp.flatten())
