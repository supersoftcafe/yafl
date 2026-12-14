---
name: yafl
description: YAFL language syntax and yaflc compiler usage. Use when writing, reading, building or debugging .yafl programs, invoking yaflc, or working with the System standard library. YAFL is a statically typed functional language that compiles to C.
---

# YAFL

YAFL ("yet another functional language") is statically typed, read-only by
default, and compiles to C. Programs are whole-program builds: one application,
one binary, statically linked, with a concurrent garbage collector. The compiler
is `yaflc`.

**You write YAFL, not C.** `yaflc` emits the C and compiles it itself (needing
clang or gcc on PATH); never write or show C as part of a YAFL task, unless
explicitly asked to inspect the generated code.

## A first program

```yafl
namespace Hello

import System

fun main()
    print("Hello, world!\n")
    ret 0
```

Build and run it:

```
yaflc -o hello hello.yafl && ./hello
```

- Indentation is the block structure: no braces, no semicolons, no `end`.
- `#` starts a comment.
- Every file declares one namespace at the top; names qualify as `Namespace::Name`.
- `import System` brings System's names into scope unqualified: `print`, not
  `System::print`.
- `fun main()` is the entry point: no parameters; `ret 0` ends it.
- `ret` returns a value and ends the function.

## Style: annotations short or absent

- **Calls are unqualified** after `import System`: `print(...)`, not
  `System::print(...)`.
- **Parameter types are annotated, without namespace prefixes**:
  `fun greet(name: String)`, never `name: System::String`.
- **Return types are usually omitted** — the compiler infers them from the `ret`
  statements. Spell one out when the rets return different types (omitting it
  then fails with "Incorrect return type") — a union result, for example — or
  when it aids reading.
- **`let` annotations are optional**, inferred from the value; when you write
  one, use the short name.
- **Don't name your own functions after System names** (`show`, `print`,
  `String`, …). System defines `show` conversions for every type; a
  same-signature `show` of your own makes calls unresolvable.

## Values and types

`let` binds a value; the annotation is optional:

```yafl
let greeting = "Hello"             # String, inferred
let count: Int = 42                # annotated, short name
```

| Type | Notes |
|------|-------|
| `String` | UTF-8 text; `length`/`slice`/`byteAt` index by BYTE |
| `Int` | arbitrary precision, never overflows; default for integer literals |
| `Int8`…`Int64` | fixed width; literals carry a suffix (`42i32`) |
| `Float` | alias of `Float64`; default for float literals (`f32` for 32-bit) |
| `Bool` | `true` / `false` |
| `None` | unit type; the value `None` |

There is no implicit numeric conversion and no promotion between types: operands
of one operation must share a type. Convert explicitly:

```yafl
let n = Int(a)                     # widen Int32 -> Int
let m: Int32 = truncateToInt32(n)  # narrow Int -> Int32 (wraps)
let x = Float(a)
```

A single-quoted char literal is an `Int32` codepoint (`'A'` is `65i32`; there is
no `char` type). `typealias UserId : Int` names an existing type.

## Functions

```yafl
fun add(a: Int, b: Int)
    ret a + b
```

Overloading by parameter type is allowed (but never over a System name — see
Style). `if` is a statement; a `ret` in a branch exits early, and the body still
ends with its own `ret`:

```yafl
fun sign(n: Int)
    if n < 0
        ret "negative"
    else if n == 0
        ret "zero"
    ret "positive"
```

Equality is `==`, not `=`. The ternary expression is `cond ? then : else`. A
condition may open with lets, each ended by `;`.

Lambdas are `(param: Type) => expr`; a callable type is `(:T):R`:

```yafl
let double: (:Int):Int = (x: Int) => x * 2
```

## Tuples, unions, match

Parentheses always mean tuple; `let (first, second) = pair` destructures (no
annotation needed), and `*` unpacks inline (`(1, *a, 5)`).

Failure is a union type you `match` on — never an exception:

```yafl
fun divide(a: Int, b: Int): Int|None   # two result types: spelled out
    ret b == 0 ? None : a / b

match(divide(10, 2))
    (:None) => print("division by zero\n")
    (result: Int) => print(result)
```

Arms are `(pattern) => expression`: `(:None)` tests a type and binds nothing,
`(n: Int)` matches and binds, `(*0)` compares, a bare `(name)` always binds.

## Pipeline and bind

`|>` passes a value into a function; `?>` threads a union through stages — the
lambda's typed parameter names the member it handles, every other member (None,
error classes) passes through:

```yafl
getUser(id) |> formatUser |> print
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
class [final] Point(x: Int, y: Int)

interface Stringable<T>
    fun toString(t: T): String

class PointStringable() : Stringable<Point>
    fun toString(t: Point): String
        ret "(" + String(t.x) + ", " + String(t.y) + ")"

let [trait] point_stringable: PointStringable = PointStringable()
```

Interfaces (traits) are nominal: a class implements one only by naming it.
Generics constrain with `where`; instances register with `let [trait]`:

```yafl
fun printValue<T>(value: T) where Stringable<T>
    print(toString(value))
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
fun slurp(): String|System::IO::IOError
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

Compile and run:

```
yaflc -o hello hello.yafl      # compile and link; -O0 unless told otherwise
./hello
```

- Running `yaflc` with no arguments prints its usage; a compile needs the source
  file, and `-o` names the binary to build.
- `-O0`…`-O3` chooses the optimisation level; it is optional.
- `-c out.c` emits the C without linking — only for inspecting what yaflc
  generates. C is never the deliverable of a YAFL task.
- `yaflc` finds its C compiler at runtime: clang preferred, gcc the fallback.
  With neither: `error: no C compiler found: install clang or gcc` (exit 1).
- Libraries are searched in `-L` directories, then `YAFL_PATH`, then the install
  prefix (`lib/yafl/system.yl`); `yaflc` finds the install from its own real
  path, however it was started.
- `yaflc --test dir/` builds and runs `[test]` folders; a test's program keeps
  printing and the test declares the expected stdout.
  `yaflc --format-check file.yafl` checks layout.

## Where to look next

In a yafl checkout:

- `docs/guide.md` — the full language guide; `docs/reference.md` — a precise
  listing
- `examples/` — complete programs: a ray tracer, a Lisp interpreter, a JSON
  pretty-printer, a spell checker
- `compiler/stdlib/` — the System standard library