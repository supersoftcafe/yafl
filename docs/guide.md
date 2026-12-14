# YAFL Language Guide

YAFL (Yet Another Functional Language) is a functional language that compiles to C. It is designed to be safe, concise, and implicitly parallel — the runtime uses a thread-per-core model so programs can take advantage of all available CPU threads without explicit threading. This guide walks through the language progressively, from a first program to its most advanced features. For a precise listing of every language construct and built-in, see the [Language Reference](reference.md).

## Your first program

```yafl
namespace Test

import System

fun createMessage(name: System::String): System::String
    ret "Hi " + name + ", how're you\n"

let message: System::String = Test::createMessage("Jeff")

fun main(): System::Int
    System::print(message)
    ret 0
```

Walking through this line by line:

- `namespace Test` — declares that everything in this file belongs to the `Test` namespace.
- `import System` — brings the `System` namespace into scope, so its names can be used unqualified (`println`) where unambiguous. Fully qualified names like `System::String` resolve with or without an import; visibility is otherwise strict — a file sees its own namespace and what it imports, nothing more.
- `fun createMessage(...)` — a function declaration. Parameter types are always written; the return type may be omitted — it is inferred from the `ret` statements — and is written here for explicitness. `ret` is the return keyword.
- `let message: System::String = ...` — a top-level value binding. The type annotation is optional; the type is inferred from the value.
- `fun main(): System::Int` — the program entry point. It must take no parameters and return `System::Int`.
- `System::print(message)` — calls a function from the System module. Its return value is discarded.
- `ret 0` — returns zero as the exit code.

YAFL uses indentation to delimit blocks — function bodies, match arms, and class methods. There are no braces or `end` keywords.

## Namespaces and imports

Every source file declares a namespace at the top:

```yafl
namespace MyApp
```

All definitions in the file — functions, classes, interfaces, let bindings — belong to that namespace. To reference them from another file, prefix with the namespace name and `::`:

```yafl
MyApp::myFunction()
MyApp::MyClass
```

The `import` statement makes a namespace available in the current file:

```yafl
import System
import System::IO
```

After importing `System`, its names resolve unqualified — `String`, `print` — or qualified, `System::String`, `System::print`; both resolve. The examples below write the qualified form for explicitness.

## Declaring values

Values are declared with `let`. Type annotations are optional — the type is inferred from the value — and are written below for explicitness:

```yafl
let greeting: System::String = "Hello, world"
let count: System::Int = 42
```

Top-level `let` bindings are lazily initialised the first time they are accessed.

Tuple destructuring unpacks multiple values at once:

```yafl
let (first, second) = computePair()
```

## Functions

Functions are declared with `fun`:

```yafl
fun add(a: System::Int, b: System::Int): System::Int
    ret a + b
```

The indented block after the signature is the function body. `ret` returns a value and ends the function. Multiple statements appear one per line:

```yafl
fun greet(name: System::String): System::None
    System::print("Hello, ")
    System::print(name)
    System::print("\n")
    ret None
```

Functions can be overloaded — multiple functions with the same name are allowed as long as they have different parameter types:

```yafl
fun describe(x: System::Int): System::String
    ret "an integer"

fun describe(x: System::String): System::String
    ret "a string"
```

### If statements

Besides the ternary expression, `if` is a statement. It runs its indented block when the condition holds, and `else if` and `else` follow it at the same indent:

```yafl
fun sign(n: System::Int): System::String
    if n < 0
        ret "negative"
    else if n == 0
        ret "zero"
    ret "positive"
```

A `ret` inside a branch leaves the function, so the usual use is an early exit. A function body still ends with a `ret` of its own: an `if` and `else` that both return do not count as returning. Where a value is wanted from a condition, use the ternary expression below.

A condition may open with lets, each ended by `;`. They are evaluated when the `if` is reached, and seen by the condition, its block and every `else if` and `else` after it:

```yafl
fun shout(word: System::String): System::String
    if let size = length(word); size > 10
        ret "too long"
    else
        System::print($"{size} letters\n")
    ret word + "!"
```

A `let` is a statement, so inside an expression one is written only before the condition of an `if` or `else if`, before a match guard, and at the start of the body of a lambda, a match arm or a one-line function.

## Types

### Built-in types

| Type | Description |
|------|-------------|
| `String` | UTF-8 text string, heap-allocated |
| `Int` | Arbitrary-precision integer (no overflow); default type of an integer literal |
| `Int8` / `Int16` / `Int32` / `Int64` | Fixed-width signed integers; literals use a width suffix (`42i32`) |
| `Float` | 64-bit floating point — an alias for `Float64`; default type of a float literal |
| `Float32` | 32-bit float (literal suffix `f32`) |
| `Float64` | 64-bit float (same type as `Float`) |
| `Bool` | Boolean: `true` or `false` |
| `None` | Unit type; represents the absence of a value |

All are accessed as `System::String`, `System::Int`, etc. after `import System`.

### Char literals

A single-quoted char literal is a Unicode codepoint with type `Int32` (there is
no `char` type — every scalar fits in `Int32`). It is just sugar for an `Int32`
integer literal: `'A'` is identical to `65i32`.

```yafl
let a: System::Int32 = 'A'        # 65
let nl: System::Int32 = '\n'      # 10
let party: System::Int32 = '🎉'   # 127881 — non-ASCII works directly

# Char literals double as match arms over an Int32 subject:
fun isDigit(c: System::Int32): System::Bool
  ret match(c)
    (*'0') => true
    # … through '9'
    (other) => false
```

Escapes match string literals (`\n \r \t \0 \\ \' \"`); the body must be exactly
one codepoint.

### Numeric types and conversions

YAFL does **not** promote between numeric types. Each type has its own
arithmetic that stays in that type, and there is no implicit conversion —
operands of a single operation must share a type. `Int` is the
arbitrary-precision integer (no overflow) and the default type of an integer
literal; `Int8`/`Int16`/`Int32`/`Int64` are distinct fixed-width types whose
literals carry a width suffix. (`Float` is an alias for `Float64`, the default
type of a float literal; `Float32` is a distinct 32-bit type.)

```yafl
let a: System::Int32 = 27i32      # a fixed-width literal needs its suffix
let b: System::Int32 = 100i32
let c: System::Int32 = a * b      # Int32 arithmetic stays Int32
```

Mixing widths in one operation (`a * 100`, or `Int32` with `Int`) is a type
error. Convert explicitly:

```yafl
let n: System::Int   = Int(a)               # widen Int32 → Int (exact)
let m: System::Int32 = truncateToInt32(n)   # narrow Int → Int32 (wraps)
let x: System::Float = Float(a)             # Int32 → Float
```

### Type aliases

Introduce a new name for an existing type with `typealias`:

```yafl
typealias UserId : System::Int
```

## Tuples

Parentheses always mean tuple in YAFL. A single-element tuple `(T)` is equivalent to `T`, so parentheses can be used freely for grouping without introducing wrapper types.

```yafl
let pair: (System::Int, System::Int) = (3, 4)
let (x, y) = pair
```

The `*` prefix unpacks a tuple inline — useful for building larger tuples or passing arguments:

```yafl
let a = (2, 3, 4)
let b = (1, *a, 5, 6)         # b is (1, 2, 3, 4, 5, 6)
doSomething("Fred", *b)        # unpacks b as individual arguments
```

## Operators

All operators in YAFL are ordinary functions named with backtick identifiers. They follow exactly the same rules as any other function — they can be overloaded and passed as values:

```yafl
# Define + for a custom type
fun `+`(a: MyType, b: MyType): MyType
    ret combine(a, b)

# Pass + as a function value
fun applyTwice(f: (System::Int, System::Int):System::Int, x: System::Int): System::Int
    ret f(f(x, x), x)

let result = applyTwice(`+`, 5)
```

Standard operators available on `System::Int`:

| Operator | Meaning |
|----------|---------|
| `+` | Addition |
| `-` | Subtraction (binary) or negation (unary) |
| `*` | Multiplication |
| `/` | Integer division |
| `%` | Remainder |
| `<` | Less than |
| `>` | Greater than |
| `==` | Equality |

The `+` operator is also defined on `System::String` for concatenation.

## Expressions

### Ternary

The inline conditional expression evaluates one of two branches:

```yafl
let abs = x < 0 ? 0 - x : x
```

The condition is evaluated first; if true the first branch is returned, otherwise the second.

### Pipeline

The pipeline operator `|>` passes the left-hand value as the argument to the right-hand function, enabling left-to-right chaining:

```yafl
getUser(id) |> formatUser |> System::print
```

This is equivalent to `System::print(formatUser(getUser(id)))`.

### Bind

The bind operator `?>` threads a union through a chain of stages. The lambda's
typed parameter names the member it handles; every other member of the union
passes through unchanged. With a `T|None` value, `None` short-circuits:

```yafl
findUser(id) ?> (user: User) => findProfile(user) ?> (profile: Profile) => profile.name
```

The same operator threads error unions — each stage's error passes through
untouched, so a compile-or-fail pipeline reads top to bottom:

```yafl
tokenize(src)
  ?> (toks: List<Tok>)    => parse(toks)          # List<Tok>|Error -> Ast|Error
  ?> (ast: Ast)           => emit(ast)            # Ast|Error       -> String|Error
```

A stage's result type is its lambda's result unioned with the passed-through
members; union set semantics collapse the duplicates, so a chain of
`X|Error` stages stays `…|Error`. The parameter's type annotation is what
routes the union, so it is required.

## Lambda expressions and higher-order functions

Lambdas are anonymous functions written inline. They can be stored in variables and passed as arguments:

```yafl
let double = (x: System::Int) => x * 2
```

A lambda's body is one expression, which may open with lets, each ended by `;`:

```yafl
let squarePlusOne = (x: System::Int) => let squared = x * x; squared + 1
```

Callable types use the syntax `(:ParamType):ReturnType`:

```yafl
let double: (:System::Int):System::Int = (x: System::Int) => x * 2
```

Named functions and lambdas are interchangeable — both can be stored and passed as values:

```yafl
fun double(x: System::Int): System::Int
    ret x * 2

fun applyToFive(f: (:System::Int):System::Int): System::Int
    ret f(5)

let result = applyToFive(double)   # pass a named function
let result2 = applyToFive((n: System::Int) => n * 3)   # pass a lambda
```

## Union types

A union type allows a value to be one of several types, separated by `|`:

```yafl
fun divide(a: System::Int, b: System::Int): System::Int|System::None
    ret b == 0 ? None : a / b
```

The return type is usually left out — it is inferred from the `ret` statements — but a function whose returns differ in type must state the result, as `divide` does here; an inferred return cannot be a union.

Union types are commonly used for:

- Optional values: `T|None`
- Error returns: `T|System::Int` (where Int is a negative error code)
- Results with multiple possible types

## Pattern matching

`match` dispatches on the runtime type of a union value, binding the inner value in each arm:

```yafl
match(divide(10, 2))
    (:System::None) => System::print("division by zero\n")
    (result)        => System::print(result)
```

Arms are indented beneath `match`. Each arm is `(pattern) => expression`, and like a lambda's body the expression may open with lets. The first matching arm is taken. A bare name always binds: `(result)` matches any value and binds it. A type follows a colon: `(n: Int)` matches only an `Int` and binds it, and `(:None)` tests the type and binds nothing. A comparison starts with `*`: `(*0)` matches a value equal to `0`.

## Interfaces

Interfaces describe the functionality a type must provide — similar to Rust traits or Haskell type classes.

```yafl
interface Stringable<T>
    fun toString(t: T): System::String
```

An interface is implemented by declaring a class that satisfies it:

```yafl
class StringablePoint() : Stringable<Point>
    fun toString(t: Point): System::String
        ret "(" + System::String(t.x) + ", " + System::String(t.y) + ")"
```

Then a trait instance is registered with `let [trait]`:

```yafl
let [trait] stringable_point: StringablePoint = StringablePoint()
```

Functions can require a trait implementation via a `where` clause:

```yafl
fun printValue<T>(value: T): System::None where Stringable<T>
    System::print(toString(value))
    ret None
```

Interfaces can extend other interfaces:

```yafl
interface BasicMath<T> : BasicPlus<T>
    fun `*`(left: T, right: T): T
    fun `-`(left: T, right: T): T
    fun `/`(left: T, right: T): T
    fun `%`(left: T, right: T): T
```

There is no extension method syntax. Interfaces are the primary mechanism for polymorphism.

## Classes

Classes are product types — named groups of fields:

```yafl
class Point(x: System::Int, y: System::Int)
```

Fields are accessed with `.`:

```yafl
let p = Point(3, 4)
let px: System::Int = p.x
```

Classes can define methods and implement interfaces:

```yafl
class StringablePoint() : Stringable<Point>
    fun toString(t: Point): System::String
        ret "(" + System::String(t.x) + ", " + System::String(t.y) + ")"
```

The `[final]` attribute prevents a class from being subclassed and enables direct dispatch instead of vtable lookups:

```yafl
class [final] ImmutablePoint(x: System::Int, y: System::Int)
```

## Generic functions

Functions support generic type parameters declared in angle brackets:

```yafl
fun identity<T>(x: T): T
    ret x
```

Type parameters can be constrained by interfaces using a `where` clause:

```yafl
fun printValue<T>(value: T): System::None where Stringable<T>
    System::print(toString(value))
    ret None
```

Multiple constraints are separated by `|`:

```yafl
fun convert<T>(value: T): System::String where Stringable<T> | Comparable<T>
```

## Error handling

For operations that may fail, return a union type:

```yafl
fun parseInt(s: System::String): System::Int|System::None
```

The caller handles both cases using `match`:

```yafl
match(parseInt("42"))
    (:System::None) => System::print("not a number\n")
    (n)             => System::print(n)
```

Or use the bind operator `?>` to propagate `None` through a chain:

```yafl
parseInt(raw) ?> (n) => process(n)
```

For genuinely unrecoverable errors — programming errors from which the caller cannot reasonably recover, such as integer division by zero — YAFL uses exceptions internally. These are not the primary error-handling mechanism. Use union types for expected failures.

## The System module

The `System` namespace provides the core types, utility functions, and IO primitives.

### Types

| Name | Description |
|------|-------------|
| `System::String` | UTF-8 string |
| `System::Int` | Arbitrary-precision integer |
| `System::Int32` | 32-bit integer (fixed-width; literal suffix `i32`) |
| `System::Bool` | Boolean (`true` / `false`) |
| `System::None` | Unit type; the value `None` |

### Console output

```yafl
System::print(str: System::String): System::None
System::print(int: System::Int): System::None
```

Both overloads are `[impure]` and `[sync]` — they have side effects but are safe to call from any thread.

### String utilities

```yafl
System::String(int: System::Int): System::String   # convert an integer to its decimal string
System::Char(int: System::Int): System::String     # convert a Unicode codepoint to a one-character string
```

Strings are UTF-8 bytes. `length`, `slice` and `byteAt` index in **byte
offsets** and are O(1); the **codepoint layer** sits on top for Unicode-aware
work:

```yafl
System::length(s: System::String): System::Int            # number of bytes (O(1))
System::codepointCount(s: System::String): System::Int    # number of characters (O(n))
System::codepointAt(s: System::String, off: System::Int): System::Int32|System::None
System::decode(s: System::String, off: System::Int): (cp: System::Int32, next: System::Int)|System::None
System::codepoints(s: System::String): List<System::Int32>
System::isValidUtf8(s: System::String): System::Bool
```

A codepoint is an `Int32` (there is no `char` type, and every Unicode scalar
fits). To walk a string by character, fold over `codepoints` or step with
`decode` — indexing by codepoint ordinal is O(n) on UTF-8 and deliberately not
provided.
`compare`/`==`/`<`/`>` are byte-wise but already give codepoint order.

### IO

IO functions live in the `System::IO` sub-namespace. Import with `import System::IO`:

```yafl
System::IO::stdin(): System::IO::IO
System::IO::stdout(): System::IO::IO
System::IO::stderr(): System::IO::IO
System::IO::open_read(path: System::String): System::IO::IO|System::IO::IOError
System::IO::open_write(path: System::String, truncate: System::Bool): System::IO::IO|System::IO::IOError
System::IO::create(path: System::String): System::IO::IO|System::IO::IOError
```

A failure is an `IOError` value (`FileNotFoundError`, `PermissionDeniedError` and so on) in place of the handle, and you `match` on it like any other union. The `IO` class is `[linear]`: the compiler requires a handle to be used exactly once. So a method that leaves it open hands it back, together with its result, in a tuple:

```yafl
read(length: System::Int): (io: IO, v: System::String|IOError)
write(data: System::String): (io: IO, v: System::Int|IOError)
close(): IOError|System::None        # consumes the handle
```

`v` is an `EOFError` when a read finds the end of input. Reading a whole input and closing it looks like this:

```yafl
fun slurp(): String|IOError
  let r = readAll(stdin())
  let closed = r.io.close()
  ret match(closed)
    (e: IOError) => e
    (_: None)    => r.v
```

The `?>` operator chains such steps: `pair ?> f` calls `f(io, v)` when `pair` is a successful `(io, v)`, and passes the error on otherwise. `withFile(open_read(path), use)` opens, runs `use` and closes the handle on every path, and a handle that is never used is closed when its scope ends. [`examples/linenumbers.yafl`](../examples/linenumbers.yafl) shows a complete program.

### Command-line arguments

`System::args()` is the program's arguments as a `List<String>`, without the
program's own name. `System::Args` reads them against a declaration of the
command line. A program does two things: declare its arguments, and parse.

```yafl
import System
import System::Args
import System::Containers

class [final] Options(help: Bool, level: Int, files: List<String>)

fun commandLine() => Args("tool", "What the tool does", listOf<Arg<Options>>(
  Stop(listOf("-h", "--help"), "show this help message and exit",
       (o: Options) => with o(help = true)),
  Value(listOf("-O"), "LEVEL", "Optimisation level",
        (o: Options, v: String) => match(parseInt(v))
          (n: Int) => with o(level = n)
          ()       => "invalid int value: " + v),
  Positional("files", AtLeastOne(), "Input files",
             (o: Options, vs: List<String>) => with o(files = vs))))

fun main(): Int => match(parse(commandLine(), args(), Options(false, 0, List())))
  (e: ArgError) => fail(message(commandLine(), e, 80, false))
  (o: Options)  => o.help ? show(help(commandLine(), 80, false)) : work(o)
```

`fail`, `show` and `work` stand for the program's own functions. `Options` is
the program's own record. Each argument carries the function that
puts its value into that record, so `parse` gives back the record, or an
`ArgError` saying what is wrong with the command line.

| Argument | Meaning |
|---|---|
| `Flag(names, help, set)` | Given or not. |
| `Stop(names, help, set)` | A flag that ends the parse there, successfully: `--help`, `--version`. |
| `Value(names, metavar, help, set)` | Takes one value. `set` returns the record, or a `String` saying why the value will not do. |
| `Positional(name, count, help, set)` | Takes plain words: `ExactlyOne()`, `AtMostOne()`, `AtLeastOne()` or `AnyNumber()` of them. |

Nothing in `System::Args` prints or exits. `message(spec, error, width, colour)`
is a failed parse as text, usage line first; `help(spec, width, colour)` is the
help. The program declares its own `-h` and prints the help when asked.

The rules are those of Python's argparse. A value may follow its option as the
next word, attached to a short option, or after `=`: `-O 2`, `-O2`, `-O=2`,
and for a long option `--lib-path DIR` or `--lib-path=DIR`. Short flags may
share a word (`-vq`); a long option may be cut short to any prefix only it
has; and every word after `--` is a plain word.

A positional's `set` is called only when it is given words, so a default
belongs in the record passed to `parse`.

## Function attributes

Attributes in square brackets annotate declarations with compiler directives:

```yafl
fun [impure] writeLog(msg: System::String): System::None

fun [impure, sync] getTimestamp(): System::Int

fun [foreign("libc_write"), impure] sysWrite(fd: System::Int, data: System::String): System::Int

class [final] Point(x: System::Int, y: System::Int)
```

| Attribute | Meaning |
|-----------|---------|
| `[impure]` | The function has observable side effects |
| `[sync]` | The function is safe to call from any thread without additional synchronisation |
| `[foreign("name")]` | Binds to the C symbol `name` instead of generating YAFL code |
| `[final]` | Prevents the class from being subclassed; enables direct dispatch instead of vtable lookup |

Attributes can be combined: `[impure, sync]`.
