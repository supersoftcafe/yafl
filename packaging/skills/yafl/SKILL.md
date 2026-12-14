---
name: yafl
description: YAFL language syntax and yaflc compiler usage. Use when writing, reading, building or debugging .yafl programs, invoking yaflc, or working with the System standard library. YAFL is a statically typed functional language that compiles to C.
---

# YAFL

YAFL ("yet another functional language") is statically typed, read-only by
default, and compiles to C. Programs are whole-program builds: one application,
one binary, statically linked, with a concurrent garbage collector. The compiler
is `yaflc`.

## A first program

```yafl
namespace Test

import System

fun createMessage(name: System::String): System::String
    ret $"Hi {name}, how're you\n"

let message: System::String = Test::createMessage("Jeff")

fun main(): System::Int
    System::print(message)
    ret 0
```

- Indentation is the block structure: no braces, no semicolons, no `end`.
- `#` starts a comment.
- Every file declares one namespace at the top; names qualify as `Namespace::Name`.
- `import System` makes the namespace's names resolvable; visibility is strict —
  a file sees its own namespace and what it imports.
- `fun main(): System::Int` is the entry point: no parameters, returns `System::Int`.
- `ret` returns a value and ends the function.

## Values and types

`let` binds a value; the type annotation is always required:

```yafl
let greeting: System::String = "Hello"
let count: System::Int = 42
```

| Type | Notes |
|------|-------|
| `System::String` | UTF-8 text; `length`/`slice`/`byteAt` index by BYTE |
| `System::Int` | arbitrary precision, never overflows; default for integer literals |
| `System::Int8`…`Int64` | fixed width; literals carry a suffix (`42i32`) |
| `System::Float` | alias of `Float64`; default for float literals (`f32` for 32-bit) |
| `System::Bool` | `true` / `false` |
| `System::None` | unit type; the value `None` |

There is NO implicit numeric conversion and no promotion between types:
operands of one operation must share a type. Convert explicitly:

```yafl
let n: System::Int   = Int(a)               # widen Int32 -> Int
let m: System::Int32 = truncateToInt32(n)   # narrow Int -> Int32 (wraps)
let x: System::Float = Float(a)
```

A single-quoted char literal is an `Int32` codepoint (`'A'` is `65i32`; there is
no `char` type). `typealias UserId : System::Int` names an existing type.

## Functions

Parameter types and the return type are explicit; overloading by parameter type
is allowed:

```yafl
fun add(a: System::Int, b: System::Int): System::Int
    ret a + b
```

`if` is a statement; a `ret` in a branch exits early, and the body still ends
with its own `ret`:

```yafl
fun sign(n: System::Int): System::String
    if n < 0
        ret "negative"
    else if n == 0
        ret "zero"
    ret "positive"
```

Equality is `=` (`a = b`), not `==`. The ternary expression is
`cond ? then : else`. A condition may open with lets, each ended by `;`.

Lambdas are `(param: Type) => expr`; a callable type is `(:T):R`:

```yafl
let double: (:System::Int):System::Int = (x: System::Int) => x * 2
```

## Tuples, unions, match

Parentheses always mean tuple; `let (first, second) = pair` destructures, and
`*` unpacks inline (`(1, *a, 5)`).

Failure is a union type you `match` on — never an exception:

```yafl
fun divide(a: System::Int, b: System::Int): System::Int|System::None
    ret b = 0 ? None : a / b

match(divide(10, 2))
    (:System::None) => System::print("division by zero\n")
    (result: System::Int) => System::print(result)
```

Arms are `(pattern) => expression`: `(:None)` tests a type and binds nothing,
`(n: Int)` matches and binds, `(*0)` compares, a bare `(name)` always binds.

## Pipeline and bind

`|>` passes a value into a function; `?>` threads a union through stages — the
lambda's typed parameter names the member it handles, every other member (None,
error classes) passes through:

```yafl
getUser(id) |> formatUser |> System::print
parse(raw) ?> (toks: List<Tok>) => parse(toks) ?> (ast: Ast) => emit(ast)
```

## Operators are functions

Operators are ordinary functions named with backticks; they overload and pass as
values: `` fun `+`(a: MyType, b: MyType): MyType ``. `+` concatenates strings.
String interpolation is `$"text {expr} more"`.

## Classes and interfaces

Classes are product types; `[final]` prevents subclassing and enables direct
dispatch:

```yafl
class [final] Point(x: System::Int, y: System::Int)

interface Stringable<T>
    fun toString(t: T): System::String

class PointStringable() : Stringable<Point>
    fun toString(t: Point): System::String
        ret "(" + System::String(t.x) + ", " + System::String(t.y) + ")"

let [trait] point_stringable: PointStringable = PointStringable()
```

Interfaces (traits) are nominal: a class implements one only by naming it.
Generics constrain with `where`; instances register with `let [trait]`:

```yafl
fun printValue<T>(value: T): System::None where Stringable<T>
    System::print(toString(value))
    ret None
```

## Attributes

Square brackets annotate declarations: `[impure]` (observable side effects),
`[sync]` (safe from any thread), `[tail]` (self-recursion becomes a loop),
`[inline(always)]`, `[foreign("c_symbol")]` (binds to a C symbol), `[final]` on
classes, `[linear]` on IO-like types (used exactly once). Combine them:
`[impure, sync]`.

## IO

IO lives in `System::IO` (`import System::IO`). A handle is `[linear]`: methods
that leave it open hand it back in a tuple, errors come back as values:

```yafl
fun slurp(): System::String|System::IO::IOError
    let r = System::IO::readAll(System::IO::stdin())
    let closed = r.io.close()
    ret match(closed)
        (e: System::IO::IOError) => e
        (_: System::None)       => r.v
```

`withFile(open_read(path), use)` opens, runs `use`, and closes on every path.
Command-line arguments: declare with `System::Args` (`Flag`, `Stop`, `Value`,
`Positional`), then `parse(spec, args(), default)`; nothing prints or exits.

## Building with yaflc

```
yaflc -O0|1|2|3 -o program program.yafl     # compile and link a program
yaflc -c out.c program.yafl                # emit the C, do not link
yaflc --test dir/                          # build and run [test] folders
yaflc --format-check file.yafl             # layout check (docs/style.md)
```

- `yaflc` finds its C compiler at runtime: clang preferred, gcc the fallback.
  With neither: `error: no C compiler found: install clang or gcc` (exit 1).
- Libraries are searched in `-L` directories, then `YAFL_PATH`, then the
  install prefix (`lib/yafl/system.yl`); `yaflc` finds the install from its own
  real path, however it was started.
- A `[test]` folder's program keeps printing; the test declares the expected
  stdout and the runner compares.

## Where to look next

The language is small but still changing; when in doubt, read the sources:

- `docs/guide.md` — the full language guide, `docs/reference.md` — precise listing
- `examples/` — complete programs: a ray tracer, a Lisp interpreter, a JSON
  pretty-printer, a spell checker
- `compiler/stdlib/` — the System standard library (shared by both compilers)