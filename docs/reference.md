# YAFL Language Reference

This document is the authoritative reference for the YAFL language. It covers every construct, type, attribute, and built-in in a single-page listing. For a narrative introduction to the language, see the [Language Guide](guide.md).

## Source file structure

A YAFL source file has the following structure:

```
namespace <Name>       # optional, but conventional
import <Name>          # zero or more, one per line
<declarations>         # functions, classes, interfaces, let bindings
```

Indentation is significant — blocks are delimited by indentation level, not by braces or `end` keywords. Comments begin with `#` and run to end of line.

## Built-in types

All built-in types live in the `System` namespace.

| Type | Description | Notes |
|------|-------------|-------|
| `String` | UTF-8 string | Heap-allocated; supports `+` for concatenation |
| `Int` | Arbitrary-precision integer | No overflow; the default type of an integer literal |
| `Int8`/`Int16`/`Int32`/`Int64` | Fixed-width signed integers | Literals need a width suffix (`42i32`); arithmetic stays in-width with no implicit conversion to/from `Int` — convert with `Int(x)` / `truncateToInt32(x)` |
| `Float` | 64-bit floating point | Alias for `Float64`; the default type of a float literal |
| `Float32` | 32-bit float | Fixed-width; literal suffix `f32`; no implicit conversion to/from `Float64` |
| `Float64` | 64-bit float | Same type as `Float` |
| `Bool` | Boolean | Literals: `true`, `false` |
| `None` | Unit type | Represents absence of a value; literal: `None` |

## Declarations

### `namespace`

```
namespace <Name>
```

Declares the namespace for all definitions in the current file. Must appear before any other declarations. All names defined in the file are accessible as `Name::thing` from other files.

### `import`

```
import <Name>
```

Brings a namespace into scope so its names can be referenced — qualified
(`System::String`) or unqualified where unambiguous (`println`). Multiple
`import` statements are allowed. Sub-namespaces are imported separately:
`import System::IO`.

Visibility is strict and block-scoped: a definition sees its own namespace
plus the namespaces imported in its own namespace block — nothing else. A
fully qualified name (`Other::helper`) always resolves, with or without an
import. Declaring a namespace elsewhere in the same file grants no access
to it, imports do not carry across `namespace` declarations, and an
unqualified name matching more than one in-scope definition is an
ambiguity error — qualify it.

### `typealias`

```
typealias <Name> : <Type>
```

Introduces a new name for an existing type. The alias and the underlying type are fully interchangeable.

```yafl
typealias UserId : System::Int
```

### `let`

```
let <name>: <Type> = <expr>
let (<name1>, <name2>, ...) = <expr>
let [trait] <name>: <ImplClass> = <expr>
```

Binds a name to a value. Type annotations are optional in the plain and destructuring forms — the type is inferred from the value. The `[trait]` form registers a class instance as a trait implementation for interface dispatch. Top-level `let` bindings are lazily initialised.

```yafl
let x: System::Int = 42
let (a, b) = computePair()
let [trait] str_point: StringablePoint = StringablePoint()
```

A `let` is a statement: it has no value. Inside an expression it is written
only where a statement sequence may open — before the condition of an `if` or
an `else if`, before a match guard, and at the start of the body of a lambda,
a match arm or a one-line function — and each is ended by `;`. See `if`,
Lambda and `match` below for what each binds and where it is seen. A `let`
anywhere else in an expression, such as on the right of `&&`, is a parse
error: `&&` need not evaluate its right side, so the name could be bound to
nothing.

```yafl
fun cube(n: Int) => let squared = n * n; squared * n
```

### `fun`

```
fun [<attributes>] <name>[<TypeParams>](<params>): <ReturnType> [where <Constraints>]
    <body>
```

Declares a function. The body is the following indented block. `ret` returns a value from the function.

- `<TypeParams>` — generic type parameters in angle brackets: `<T>`, `<A, B>`
- `<params>` — comma-separated `name: Type` pairs
- `where <Constraints>` — one or more interface constraints, separated by `|`

```yafl
fun add(a: System::Int, b: System::Int): System::Int
    ret a + b

fun identity<T>(x: T): T
    ret x

fun printAll<T>(value: T): System::None where Stringable<T>
    System::print(toString(value))
    ret None
```

Multiple functions with the same name are permitted provided their parameter types differ (overloading).

### `class`

```
class [<attributes>] <Name>(<fields>) [: <Interface>[, <Interface>...]]
    <method declarations>
```

Declares a class — a product type with named fields. Fields are accessed with `.`. The optional `: Interface` list specifies which interfaces this class implements. Methods are declared as `fun` inside the indented class body.

```yafl
class Point(x: System::Int, y: System::Int)

class StringablePoint() : Stringable<Point>
    fun toString(t: Point): System::String
        ret "(" + System::String(t.x) + ", " + System::String(t.y) + ")"
```

A class with no fields still requires empty parentheses: `class MyClass()`.

### `interface`

```
interface <Name>[<TypeParams>] [: <ParentInterface>[, <ParentInterface>...]]
    fun <name>(<params>): <ReturnType>
    ...
```

Declares an interface — a set of function signatures that implementing classes must provide. Interfaces can extend other interfaces by listing them after `:`. An interface that extends itself, directly or through others, is an error.

```yafl
interface Stringable<T>
    fun toString(t: T): System::String

interface BasicMath<T> : BasicPlus<T>
    fun `*`(left: T, right: T): T
    fun `-`(right: T): T
    fun `-`(left: T, right: T): T
    fun `/`(left: T, right: T): T
    fun `%`(left: T, right: T): T
```

## Types

### Primitive types

See the [Built-in types](#built-in-types) table. All accessed as `System::<Name>`.

### Tuple types

```
(Type1, Type2, ...)
(name: Type, name: Type, ...)
```

An ordered sequence of typed values. Single-element tuples are equivalent to the contained type: `(T)` == `T`. This means parentheses can be used freely for grouping expressions without introducing wrapper types.

Named-field tuples use `name: Type` syntax and fields are accessed with `.`.

### Union types

```
Type1|Type2|Type3
```

A union type holds exactly one of its constituent types at runtime. The actual type must be extracted with `match` or the `?>` operator. Commonly used as `T|None` for optional values or `T|System::Int` for error codes.

### Callable types

```
(:ParamType):ReturnType
(ParamType1, ParamType2):ReturnType
```

The type of a function or lambda value. The leading `:` in the single-parameter form distinguishes a parameter type from a grouped expression (because `(T)` == `T`).

```yafl
let double: (:System::Int):System::Int = (x: System::Int) => x * 2
let add: (System::Int, System::Int):System::Int = (a: System::Int, b: System::Int) => a + b
```

### Generic type parameters

```
fun <name><T>(<params>): <ReturnType>
fun <name><T, U>(<params>): <ReturnType> where Interface<T>
```

Type variables are introduced in angle brackets after the function or interface name. They can be constrained with a `where` clause listing required interface implementations, separated by `|`.

## Statements

### `if`

```
if [let <binding>; ...] <condition>
    <statements>
else if [let <binding>; ...] <condition>
    <statements>
else
    <statements>
```

Runs the block whose condition holds first, or the `else` block when none does. `else if` and `else` are optional and follow at the same indent. A `ret` in a block leaves the function. A function body must still end with a `ret` of its own: an `if` and `else` that both return do not count as returning.

Lets written before a condition are evaluated when control reaches that `if`
or `else if`, before its condition. They are seen by the condition, its block
and every `else if` and `else` after it, and by nothing after the chain. An
`else if`'s lets are evaluated only when every condition before it was false.

```yafl
if let colour = favourite(person); colour == "red" || colour == "blue"
    logSomething("a primary favourite")
    ret describe(colour)
else
    logSomething($"not a primary favourite: {colour}")
```

## Expressions

### Literals

| Kind | Examples |
|------|---------|
| Integer | `0`, `42`, `1000000` (bigint `Int`); typed suffixes `42i32`, `0xFFi32`, `7i8`, `9i64` |
| Float | `3.14`, `1e9`, `2.5f32` |
| String | `"hello"`, `"line\n"`, `"tab\there"` |
| Interpolated string | `$"x = {x}"`, `$"{t, F}"`, `$"literal \{brace}"` |
| Char | `'A'`, `'\n'`, `'\\'`, `'\''`, `'é'`, `'🎉'` |
| Boolean | `true`, `false` |
| Unit | `None` |

String escape sequences: `\n` (newline), `\r` (return), `\t` (tab), `\0` (NUL), `\\` (backslash), `\"` (quote), `\'` (single quote), `\{` and `\}` (braces), and the codepoint forms `\xNN`, `\uXXXX` and `\u{…}`.

An **interpolated string** is a string literal prefixed with `$`. Each slot
`{expression}` is replaced by `show(expression)`, and `{expression, spec}` by
`show(expression, "spec")`, from the `Show<T>` trait. The spec is the text after
the first comma outside brackets and literals, with the spaces around it
removed; a comma inside a call's brackets is the call's own. `show(value,
spec)` has a default that ignores the spec; an instance with a use for one
overrides it.

```yafl
let x = 27
$"x = {x}"            # "x = 27"
$"\{x}"               # "{x}" — only `{` needs escaping; `}` alone is text
$"{t, F}"             # show(t, "F")
$"{lookup(m, "k")}"   # a slot may hold string and char literals
$"{n > 1 ? "many" : "one"}"   # and any other single expression
```

`show` is looked up where the string is written, so `$"a{x}b"` produces the
same string as `"a" + show(x) + "b"`, a local `show` overload included. A slot
may not contain another interpolated string — bind it with `let` first. A
`$"…"` with no slots is an ordinary string literal, and `\{` / `\}` also decode
in plain strings.

A **char literal** is a single-quoted Unicode codepoint and has type `Int32` —
there is no `char` type, and every scalar fits in `Int32`. It is exactly an
`Int32` integer literal: `'A'` is identical to `65i32`. The body is one
codepoint (a literal character — non-ASCII works directly since source is
UTF-8 — or one escape from the set above); empty (`''`) or multi-character
(`'ab'`) literals are errors. Because a char is an `Int32`, char literals work
as `match` arms over an `Int32` subject (e.g. dispatching on a character).

### Qualified identifier

```
Namespace::Name
```

References a definition in an imported namespace. Namespaces can be nested: `System::IO::stdin`.

### Function call

```
<function>(<args>)
```

Arguments are comma-separated expressions. Operator expressions desugar to function calls: `a + b` is `` `+`(a, b) ``.

### Ternary

```
<condition> ? <then-expr> : <else-expr>
```

Evaluates `condition`; if true evaluates and returns `then-expr`, otherwise `else-expr`. Both branches must have compatible types.

### Short-circuit logical operators

```
<a> && <b>      # a ? b : false
<a> || <b>      # a ? true : b
```

`&&` and `||` are sugar for the ternary, so short-circuiting is a guaranteed
semantic: in `a && b` the right operand `b` is not evaluated when `a` is false,
and in `a || b` it is not evaluated when `a` is true. This makes them safe for
null-guards and side-effecting right-hand sides. Both operands are `Bool`.

For the *eager*, both-operands boolean operations use the bitwise `&` and `|`,
which are defined on `Bool` as well as the integer types.

Precedence, tightest to loosest among the boolean operators: comparison (`==`,
`<`, …) binds tighter than `&&`, which binds tighter than `||`, which binds
tighter than the ternary `?:`.

### Pipeline

```
<value> |> <function>
```

Equivalent to `<function>(<value>)`. When the left side is a tuple, it is unpacked as arguments: `(a, b) |> f` is `f(a, b)`.

### Bind

```
<value> ?> (<name>) => <expr>
```

Monadic bind for `T|None` types. If `value` is `None`, the whole expression evaluates to `None`. Otherwise `name` is bound to the inner `T` value and `expr` is evaluated.

### Lambda

```
(<name>: <Type>, ...) => [let <binding>; ...] <expr>
```

An anonymous function. The body is a single expression, which may open with
lets, each ended by `;`, seen by that body alone: `(n: Int) => let squared =
n * n; squared + 1`. Lambdas capture their enclosing scope. They are
interchangeable with named functions.

### `match`

```
match(<subject>)
    (<pattern>) [if [let <binding>; ...] <guard>] => [let <binding>; ...] <result>
    ...
    ()                       => <result>
```

Dispatches on the runtime type, value and contents of a value. Arms are
indented beneath `match`. The first matching arm is taken.

The subject is written as a tuple: `match(x)` matches `x`, and
`match(a, b)` matches the tuple `(a, b)`. As everywhere, a tuple of one
unnamed value is the value itself. Subjects may be named, `match(left = a,
right = b)`, and are then matched like any tuple with field names.

An arm's parentheses hold its pattern the same way: `(p)` is the pattern `p`,
and `(p, q)` matches a tuple's fields by position. A pattern is one of:

- `name` — matches anything and binds it to `name`; `_` binds nothing. A
  bare name is always a binding, never a comparison.
- `name: Type` — matches only that type and binds the matched value to `name`;
  `_: Type` and `:Type` test the type and bind nothing.
- `name: Type(<entry>, …)` — as `name: Type`, and also matches the fields of
  `Type` (see *Patterns inside patterns* below).
- `(<entry>, …)` — matches the fields of the value's own type: a tuple's, by
  position or by name.
- `*<value>` — compares the value: `*v` matches a value equal to `v`, `*lo ..
  hi` one in an inclusive range, and several are separated by `|`. Each `v`,
  `lo` and `hi` is a literal (`0`, `'a'`, `"s"`, `1.5`) or a name — a global,
  a constant, a local or a parameter — never an expression.
- `name*<value>`, `name: Type*<value>`, `:Type*<value>` — binds or tests the
  type, and also compares: `c: Colour*RED | BLUE`.

`()` is the ELSE arm: it matches anything and binds nothing. A bare binding,
`(x)` or `(_)`, matches anything too.

A type is tested when the value can be one of several: a member of a union, a
variant of an enum, or, for a value held as an interface, a class that
implements it or another interface. `value is Type` is the same test as a
`Bool`, and `value !is Type` its opposite.

```yafl
match(shape)                   # a Shape, which is an interface
    (square: Square) => square.side
    (named: Named)   => length(named.name())    # another interface
    ()               => 0
```

An arm may carry a guard, `if <expr>`, evaluated after the bindings. A false
guard falls through to the NEXT arm. To test a value in a way a pattern cannot
express, bind it and guard the arm: `(n: Int) if n % 2 == 0`, or `(x) if
ready(x)`.

A guard may open with lets, each ended by `;`: evaluated after the bindings,
before the guard, and seen by the guard and the arm's result, `(n: Int) if
let half = n / 2; half > 5 => half`. An arm's result may open with lets too,
as a lambda's body may, seen by that result alone.

With a tuple subject, every entry of an arm's pattern must match for the arm
to be taken; a failing one falls through to the next arm, so arms are tried in
order as written. The same rules apply at every level: the subject is just the
outermost value.

```yafl
match(a, b)
    (x: Spec, y: Spec) => eqSpec(x, y)
    (x: Spec, _: None) => false
    ()                 => true

match(left = a, right = b)
    (left = _: None)   => 0
    (right = n: Int)   => n
    ()                 => 1
```

A comparison is shorthand for a guard: `(x*v)` is `(x) if x == v`, and `(x*lo
.. hi)` is `(x) if lo <= x && x <= hi`. The value is compared at the type it
has there, through whatever `==` (or `<=`) takes that type and `v`'s — a type
gets them from its comparison traits — and it is an error if none does.
Nothing is narrowed: on a union, test the member first, `:Int*5` or `n:
Int*5`. Several alternatives are separated by `|`, and an inclusive range is
written `lo .. hi`:

```yafl
match(c)
    (*'0' .. '9' | 'a' .. 'f' | 'A' .. 'F') => true
    ()                                      => false

match(colour)                  # a Colour|None
    (:Colour*RED | GREEN) => "warm"
    (:Colour)             => "cool"
    ()                    => "none"
```

**Coverage.** A match over a union, an enum or an interface whose arms are each
the else arm or a plain type test — unguarded, comparing nothing, with field
patterns that cannot fail — is checked: a variant no arm takes, and an arm that
takes nothing new, are warnings. Any class may implement an interface, so only
the interface itself, or the else arm, covers it. Any other match is not
checked, since whether it is complete cannot be told in general. A value no arm
matches stops the program with "match fell through all arms".

```yafl
match(divide(10, 0))
    (_: None)      => System::print("error\n")
    (result: Int)  => System::print(result)
```

#### Patterns inside patterns

A pattern looks inside the value it matches: `name: Type(<entry>, …)` binds
the value, tests its type, and matches each listed field against a pattern of
its own. Patterns nest to any depth, and every field takes every form above.

- An entry without `=` takes the next field in declaration order — the order
  the value is built in: `Pair(a, b)`.
- `field = pattern` names one: `RChar(lo = l, hi = h)`.
- Positional entries come first and named ones after, as in a call.
- A field not listed is not tested.
- A tuple's fields are matched with no type, by position or by name:
  `(n, _)`, `(left = l)`.

```yafl
enum Node
    enum Empty()
    enum Seq(a: Node, b: Node)
    enum Chr(lo: Int32, hi: Int32)

fun simplify(n: Node): Node => match(n)
    (_: Seq(_: Empty, rest))     => simplify(rest)
    (_: Seq(first, b = _: Empty)) => simplify(first)
    (_: Chr(lo = *'a' .. 'z'))   => n
    (_: Chr(lo, hi)) if lo > hi  => Empty()
    (other)                      => other
```

A field pattern reads only fields visible at the pattern's type: those declared
at that level of an enum or a parent level.

### Field access

```
<expr>.<field>
```

Accesses a named field of a class instance or named-field tuple.

### Tuple expression and unpacking

```
(<expr>, <expr>, ...)
(1, *tuple, 5)
```

Constructs a tuple. The `*` prefix unpacks a tuple inline — its elements are inserted at that position.

```yafl
let a = (2, 3, 4)
let b = (1, *a, 5)    # b is (1, 2, 3, 4, 5)
```

## Attributes

Attributes appear in square brackets before a declaration. Multiple attributes are comma-separated: `[impure, sync]`.

| Attribute | Applies to | Meaning |
|-----------|------------|---------|
| `[impure]` | Function, method | Has observable side effects; the compiler will not reorder or elide calls |
| `[sync]` | Function, method | Safe to call from any thread without additional synchronisation |
| `[foreign("symbol")]` | Function, method, class | Binds to the named C symbol; no YAFL body is compiled |
| `[final]` | Interface, class | On an interface: no class can implement it. On a class it says nothing, as no class can be inherited from, but a `[linear]` class, a `[foreign]` class and a class with an array field must have it |
| `[trait]` | `let` binding | Marks this binding as a trait instance for interface dispatch |
| `[linear]` | Class | Values of the class must be used exactly once on every code path; `System::IO::IO` is one. A linear value that is never used is released by a `Drop` instance for its type, if one is in scope |

## The System module

Import with `import System`. All names below are qualified as `System::<Name>`.

### Types

| Name | Kind | Description |
|------|------|-------------|
| `System::String` | `typealias` | Built-in UTF-8 string type |
| `System::Int` | `typealias` | Built-in arbitrary-precision integer |
| `System::Int32` | `typealias` | Built-in 32-bit integer |
| `System::Bool` | `typealias` | Built-in boolean type |
| `System::None` | `typealias` | Unit type; equivalent to `()` |

### Functions

| Signature | Attributes | Description |
|-----------|------------|-------------|
| `System::print(str: System::String): System::None` | `[impure, sync]` | Print a string to stdout |
| `System::print(int: System::Int): System::None` | `[impure, sync]` | Print an integer to stdout |
| `System::String(int: System::Int): System::String` | — | Convert an integer to its decimal string representation |
| `System::Char(int: System::Int): System::String` | — | Convert a Unicode codepoint to a one-character string |

### Interfaces

| Name | Extends | Methods |
|------|---------|---------|
| `System::BasicPlus<T>` | — | `` `+`(left: T, right: T): T `` |
| `System::BasicMath<T>` | `BasicPlus<T>` | `` `*` ``, `` `-` `` (unary and binary), `` `/` ``, `` `%` ``, `` `<` ``, `` `>` ``, `` `==` `` |

`System::Int` and `System::String` have built-in trait instances registered for these interfaces.

### String operations

Strings are UTF-8 byte sequences. Operations divide into a **byte layer** —
where every index and slice is a byte offset and all operations are O(1) — and a
**codepoint layer** built on a single strict UTF-8 decoder. Byte-wise comparison
of UTF-8 already equals codepoint lexicographic order, so `compare`/`==`/`<`/`>`
need no codepoint variant.

| Signature | Description |
|-----------|-------------|
| `System::length(s: String): Int` | Number of **bytes** (O(1)) |
| `System::slice(s: String, start: Int, end: Int): String` | Substring between two **byte** offsets (O(1)) |
| `System::byteAt(s: String, i: Int): Int` | Unsigned byte `[0..255]` at byte offset `i`, or `-1` if out of range |
| `System::compare(left: String, right: String): Int` | `-1` / `0` / `1`; byte-wise, equals codepoint order |
| `System::findByte(s: String, byte: Int, from: Int): Int` | First byte offset `≥ from` equal to `byte`, or `-1` |
| `System::findAny(s: String, accept: String, from: Int): Int` | First byte offset `≥ from` whose byte is in `accept`, else `length(s)` |
| `System::skipAny(s: String, accept: String, from: Int): Int` | First byte offset `≥ from` whose byte is **not** in `accept`, else `length(s)` |
| `System::parseInt(s: String): Int\|None` | Parse a decimal integer, `None` on failure |
| `System::codepointAt(s: String, off: Int): Int32\|None` | Strict UTF-8 scalar starting at byte offset `off`; `None` at end, inside a sequence, or on malformed/overlong/surrogate bytes. Codepoints are `Int32` (every scalar fits) |
| `System::decode(s: String, off: Int): (cp: Int32, next: Int)\|None` | The codepoint at `off` and the byte offset of the next one — forward-iteration step; `None` at end |
| `System::codepoints(s: String): List<Int32>` | All codepoints, front to back |
| `System::codepointCount(s: String): Int` | Number of codepoints, i.e. the character count (O(n)) |
| `System::isValidUtf8(s: String): Bool` | Whether every byte is part of a valid, minimally-encoded UTF-8 sequence |

A codepoint is an `Int32` — there is no `char` type, and every Unicode scalar
(≤ U+10FFFF) fits. Random indexing *by codepoint ordinal* is intentionally
absent: on UTF-8 it is O(n), so an indexing loop would be O(n²). To process a
string by character, fold over `codepoints` or step with `decode`. Strings built from literals,
`Char`, concatenation, and slicing at boundaries are always valid UTF-8; only
raw bytes read from IO may not be, which is what `isValidUtf8` checks.

### IO (`System::IO`)

Import with `import System::IO`. All names below are qualified as `System::IO::<Name>`.

`IO` is a `[linear]` class: a handle must be used exactly once, so every method that keeps it open returns it again in a tuple `(io: IO, v: ...)`, and `close` consumes it. An error is a value of the enum `IOError` (with variants such as `FileNotFoundError` and `PermissionDeniedError`, and `EOFError` for the end of input), never an exception.

**Constructor functions:**

| Signature | Description |
|-----------|-------------|
| `stdin(): IO` | Standard input handle |
| `stdout(): IO` | Standard output handle |
| `stderr(): IO` | Standard error handle |
| `open_read(path: String): IO\|IOError` | Open a file for reading |
| `open_write(path: String, truncate: Bool): IO\|IOError` | Open a file for writing |
| `create(path: String): IO\|IOError` | Create a new file |

**`IO` methods:**

| Signature | Description |
|-----------|-------------|
| `read(length: Int): (io: IO, v: String\|IOError)` | Read up to `length` bytes; `EOFError` at the end of input |
| `write(data: String): (io: IO, v: Int\|IOError)` | Write data; the value is the byte count accepted, which may be partial |
| `write(data: String, offset: Int, length: Int): (io: IO, v: Int\|IOError)` | Write a sub-range of `data` without slicing it |
| `flush(): (io: IO, v: IOError\|None)` | Send what has been written on its way |
| `takeLine(maxLen: Int): (io: IO, v: String)` | The buffered bytes up to and including the next newline, or `maxLen` bytes; synchronous |
| `refill(): (io: IO, v: Int\|None)` | Top up the buffer; `None` at the end of input |
| `close(): IOError\|None` | Close the handle, consuming it (`[terminal]`) |

**Functions over a handle:** `readAll(io)` reads the rest of the input into one `String`; `readLine(io)` and `readLine(io, maxLen)` read one line, verbatim; `writeAll(io, data)` writes all of `data`; `copy(src, dst)` copies one handle to another; `writeToFile(io, stream)` and `writeStream(io, stream)` drain a stream of strings into a handle.

**Chaining and releasing:** `pair ?> f` calls `f(io, v)` when `pair` is a successful `(io, v)`, and otherwise passes the error on with the same `io`. `withFile(open, use)` and `withFiles(src, dst, use)` run `use` and close every handle on every path. A handle that is never used is closed when its scope ends, by the `Drop` instance for `IO`; where a close error matters (the final flush of a written file) call `close()` instead.
