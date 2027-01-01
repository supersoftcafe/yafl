"""bootstrap/format/ — the formatter (#91): `yaflc --format` and
`--format-check`.

There is one layout for YAFL source; nobody chooses it per project. Two kinds
of test pin it down, and a third keeps its description (docs/style.md) true:

  the rules      one small program per layout rule (USER RULINGS #91), with
                 the formatter's output written out verbatim — a change to
                 the layout is a change to this file;
  the round trip every source the repository ships (the bootstrap and the
                 standard library) formatted: it still parses to the same
                 tree, keeps every comment in order, and a second format
                 changes nothing.
  the guide      every example in docs/style.md is already in the layout.

The formatter is the port's alone (USER RULING #91), so there is no Python
side to compare with.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

from parsing import tokenizer

from tests.testutil import TimedTestCase, shared_bootstrap_binary, stdlib_files, _RUN_ENV

_REPO = Path(__file__).resolve().parent.parent.parent

# The repository's own sources: what the round trip formats.
_CORPUS = stdlib_files() + sorted((_REPO / "bootstrap").rglob("*.yafl"))

# The layout written out for people; its examples are checked against the formatter.
_STYLE_GUIDE = _REPO / "docs" / "style.md"


def _comments(src: str) -> list[str]:
    """The comments in `src`, in order, each without trailing blanks: read
    with the Python tokenizer's own token table, so a `#` inside a string is
    not taken for one."""
    kinds = vars(tokenizer)["__kinds"]
    found = []
    for line in src.splitlines():
        at = 0
        while at < len(line):
            for expr, _kind in kinds:
                if m := expr.match(line, at):
                    if m[0].startswith("#"):
                        found.append(m[0].rstrip())
                    at = m.end()
                    break
            else:
                at += 1
    return found


def _tree(dump: str) -> str:
    """An AST dump without what layout changes: positions and the name
    hashes made from them. The names `true` and `false` count as the literals:
    `a ? b : false` prints as `a && b`, whose parse holds the literal (USER
    RULING #91)."""
    dump = re.sub(r"\|\d+:\d+:\d+\|", "||", dump)
    dump = re.sub(r"Name\|\|(true|false)\|", lambda m: "Bool||" + m[1].capitalize(), dump)
    return re.sub(r"[@$][A-Za-z0-9]{6}", "@H", dump)


# ── the rules ────────────────────────────────────────────────────────────────

# Each: the source as written, and its one layout.

_RULES = {
    # Wrapped arguments flow as parameters do: from the `(`, filled, wrapping four in (#182).
    "args_fill": ("""\
namespace Fmt

import System

fun use(): Int
  let total = combine(1000000001, 1000000002, 1000000003, 1000000004, 1000000005, 1000000006, 1000000007, 1000000008, 1000000009)
  ret total
""",
"""\
namespace Fmt

import System

fun use(): Int
  let total = combine(1000000001, 1000000002, 1000000003, 1000000004, 1000000005, 1000000006, 1000000007, 1000000008,
      1000000009)

  ret total
"""),

    # A `=>` body stays on its line when its first line fits there; else it moves down whole.
    "arrow_body": ("""\
namespace Fmt

import System

fun describeTheThingWithAVeryLongNameIndeed(first: String, second: String, third: String) => first + second
fun wrapped(first: String, second: String, third: String, fourth: String) => describeTheThingWithAVeryLongNameIndeed(first, second, third)
""",
"""\
namespace Fmt

import System

fun describeTheThingWithAVeryLongNameIndeed(first: String, second: String, third: String) => first + second


fun wrapped(first: String, second: String, third: String, fourth: String) =>
    describeTheThingWithAVeryLongNameIndeed(first, second, third)
"""),

    # A ternary chain: each `:` link leads its line, four in.
    "ternary_chain": ("""\
namespace Fmt

import System

fun grade(score: Int): String
  let label = score > 90 ? "excellent work, top of the class" : score > 75 ? "good work, well above the middle" : score > 50 ? "a pass" : "not yet"
  ret label
""",
"""\
namespace Fmt

import System

fun grade(score: Int): String
  let label = score > 90 ? "excellent work, top of the class"
      : score > 75 ? "good work, well above the middle"
      : score > 50 ? "a pass"
      : "not yet"

  ret label
"""),

    # A chain not on a line of its own is four in throughout, its first link included: a
    # match there has its arms deeper than the `:` lines, or the `:` would read as an arm's.
    # A line breaks only where it is too long: a lambda's match arms end the
    # call's line without breaking its arguments, and are two in from it (#182).
    "match_lambda_last_argument": ("""\
namespace Fmt

import System
import System::Containers

fun kept(statements: List<Int>, lets: List<Int>): List<Int>
  ret fold(
      statements, lets,
      (acc, statement) => match(statement)
        (:Int) => append(acc, statement)
        () => acc)
""",
"""\
namespace Fmt

import System
import System::Containers

fun kept(statements: List<Int>, lets: List<Int>): List<Int>
  ret fold(statements, lets, (acc, statement) => match(statement)
    (:Int) => append(acc, statement)
    () => acc)
"""),

    # A `=>` that breaks takes its body four in, and the body's own wrapped
    # lines are counted from there, not from the line the lambda is on (#182).
    "arrow_break_nests_body": ("""\
namespace Fmt

import System
import System::Containers

fun stored(fields: List<Field>, built: Array<Op>): Array<Op>
  let store = (storesSoFarInThisFunction: Array<Op>, parameterBeingStoredNow: Field, stateNameForTheMachine: String) => pushAll<Op>(storesSoFarInThisFunction, storeVariable(parameterBeingStoredNow, stateNameForTheMachine, storesSoFarInThisFunction))
  ret fold(fields, built, store)
""",
"""\
namespace Fmt

import System
import System::Containers

fun stored(fields: List<Field>, built: Array<Op>): Array<Op>
  let store = (storesSoFarInThisFunction: Array<Op>, parameterBeingStoredNow: Field, stateNameForTheMachine: String) =>
      pushAll<Op>(storesSoFarInThisFunction,
          storeVariable(parameterBeingStoredNow, stateNameForTheMachine, storesSoFarInThisFunction))

  ret fold(fields, built, store)
"""),

    # A ternary body moves to a line of its own after `=>` only when that saves
    # lines: one that must wrap anyway stays on the arrow's line (#182).
    "arrow_ternary_wraps_in_place": ("""\
namespace Fmt

import System
import System::Containers

fun futureErrors(statements: List<Statement>): Set<Message>
  ret fold(statements, Set(), (errs, statement) => match(statement)
    (binding: Binding) => hasAttribute(binding.attributes, "future") ? add(errs, Message(binding.line, "[future] is not supported on a global let — it initialises at startup")) : errs
    () => errs)
""",
"""\
namespace Fmt

import System
import System::Containers

fun futureErrors(statements: List<Statement>): Set<Message>
  ret fold(statements, Set(), (errs, statement) => match(statement)
    (binding: Binding) => hasAttribute(binding.attributes, "future")
        ? add(errs, Message(binding.line, "[future] is not supported on a global let — it initialises at startup"))
        : errs
    () => errs)
"""),

    "ternary_match": ("""\
namespace Fmt

import System
import System::Containers

fun pick(xs: List<Int>): String
  let kind = isEmpty(xs)
    ? match(head(xs))
        (e: Int) => "int"
        () => "none"
    : "empty"
  ret kind
""",
"""\
namespace Fmt

import System
import System::Containers

fun pick(xs: List<Int>): String
  let kind = isEmpty(xs) ? match(head(xs))
        (e: Int) => "int"
        () => "none"
      : "empty"

  ret kind
"""),

    # A single `c ? a : b` flows. After the condition, wrapped or not: `? a : b` on its
    # line when that fits; else `? a` there and `: b` leading the next; else `?` and `:`
    # each lead a line, four in.
    "ternary_flow": ("""\
namespace Fmt

import System

fun check(alpha: Bool, beta: Bool, gamma: Bool, delta: Bool): Int
  ret alphaCondition(alpha, beta) && betaCondition(beta, gamma) && gammaCondition(gamma, delta) && deltaCondition(delta, alpha) ? 0 : 1

fun pick(alpha: Bool): String
  ret alpha ? "the first of two rather long strings, which takes up most of the line" : "and the second one, just as long"

fun chomp(line: String, n: Int): String
  ret n > 0 && byteAt(line, n - 1) == '\\n' ? (n > 1 && byteAt(line, n - 2) == '\\r' ? slice(line, 0, n - 2) : slice(line, 0, n - 1)) : line
""",
"""\
namespace Fmt

import System

fun check(alpha: Bool, beta: Bool, gamma: Bool, delta: Bool): Int
  ret alphaCondition(alpha, beta)
      && betaCondition(beta, gamma)
      && gammaCondition(gamma, delta)
      && deltaCondition(delta, alpha) ? 0 : 1


fun pick(alpha: Bool): String
  ret alpha ? "the first of two rather long strings, which takes up most of the line"
      : "and the second one, just as long"


fun chomp(line: String, n: Int): String
  ret n > 0 && byteAt(line, n - 1) == '\\n'
      ? (n > 1 && byteAt(line, n - 2) == '\\r' ? slice(line, 0, n - 2) : slice(line, 0, n - 1))
      : line
"""),

    # Parameters flow: they start after `(` and wrap four in, filled; the return type goes
    # with the last parameter, measured whole.
    "params_flow": ("""\
namespace Fmt

import System

fun [tail] scan(io: IO, path: String, lineNo: Int, found: List<String|FileError>): (io: IO, found: List<String|FileError>)
  let r = readLine(io)
  ret r

class Tally(units: Int, foreign: Int, nonUnit: Int, duplicate: Bool, seen: Set<String>, firstName: String, lastName: String)
""",
"""\
namespace Fmt

import System

fun [tail] scan(io: IO, path: String, lineNo: Int,
    found: List<String|FileError>): (io: IO, found: List<String|FileError>)
  let r = readLine(io)
  ret r


class Tally(units: Int, foreign: Int, nonUnit: Int, duplicate: Bool, seen: Set<String>, firstName: String,
    lastName: String)
"""),

    # Pipelines: once wrapped, every `|>` on its own line, four in. A lambda stage whose
    # body is a pipeline carries it on at the same depth.
    "pipeline": ("""\
namespace Fmt

import System
import System::Containers

fun short(xs: List<Int>): List<Int> => xs |> (ys) => map(ys, (y) => y + 1)
fun long(xs: List<Int>): List<Int> => xs |> (ys) => map(ys, (y) => y + 1) |> (ys) => filter(ys, (y) => y > 10) |> (ys) => map(ys, (y) => y * 2) |> (ys) => filter(ys, (y) => y < 100)
fun chained(xs: List<Int>): Int => xs |> (ys) => map(ys, (y) => y + 1) |> (ys) => fold(ys, 0, (a, y) => a + y)
""",
"""\
namespace Fmt

import System
import System::Containers

fun short(xs: List<Int>): List<Int>
  ret xs |> (ys) => map(ys, (y) => y + 1)


fun long(xs: List<Int>): List<Int>
  ret xs
      |> (ys) => map(ys, (y) => y + 1)
      |> (ys) => filter(ys, (y) => y > 10)
      |> (ys) => map(ys, (y) => y * 2)
      |> (ys) => filter(ys, (y) => y < 100)


fun chained(xs: List<Int>): Int
  ret xs |> (ys) => map(ys, (y) => y + 1) |> (ys) => fold(ys, 0, (a, y) => a + y)
"""),

    # Match arms: one space before `=>`, no alignment. Wrapped literal alternatives: `|` leads.
    "match_arms": ("""\
namespace Fmt

import System

fun name(x: Int|String|None): String => match(x)
  (i: Int)       => "int"
  (s: String)    => s
  ()             => "none"

fun kind(c: Int32): String => match(c)
  (*'0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9' | 'a' | 'b' | 'c' | 'd' | 'e' | 'f' | 'A' | 'B' | 'C' | 'D') => "hex"
  ()       => "other"
""",
"""\
namespace Fmt

import System

fun name(x: Int|String|None): String
  ret match(x)
    (i: Int) => "int"
    (s: String) => s
    () => "none"


fun kind(c: Int32): String
  ret match(c)
    (
        *'0' | '1' | '2' | '3' | '4' | '5' | '6' | '7' | '8' | '9' | 'a' | 'b' | 'c' | 'd' | 'e' | 'f' | 'A' | 'B' | 'C'
        | 'D') => "hex"
    () => "other"
"""),

    # Blank lines come from the layout, never the source: two each side of a declaration on more
    # than one line, two above a banner and one below; statements on one line pack together.
    "blank_lines": ("""\
namespace Fmt
import System
fun one(): Int
  let a = 1


  let b = 2
  ret a + b
# ── section ──────────────────────────────────────────────────────────────────
fun two(): Int
  let t = 2
  ret t



fun three(): Int
  let t = 3
  ret t
""",
"""\
namespace Fmt

import System

fun one(): Int
  let a = 1
  let b = 2
  ret a + b


# ── section ──────────────────────────────────────────────────────────────────

fun two(): Int
  let t = 2
  ret t


fun three(): Int
  let t = 3
  ret t
"""),

    # Unions are tight.
    "unions": ("""\
namespace Fmt

import System

fun pick(x: Int | String | None): Int | None => None
""",
"""\
namespace Fmt

import System

fun pick(x: Int|String|None): Int|None
  ret None
"""),

    # Comments are re-indented, never rewrapped; a trailing one is one space after the code.
    "comments": ("""\
namespace Fmt

import System

# A leading comment.
fun f(a: Int): Int
      # Re-indented, not rewrapped:   spacing   kept.
      let b = a + 1    # trailing, one space before
      ret b
""",
"""\
namespace Fmt

import System

# A leading comment.
fun f(a: Int): Int
  # Re-indented, not rewrapped:   spacing   kept.
  let b = a + 1 # trailing, one space before
  ret b
"""),

    # Imports: the `System` group, then the rest, each sorted, duplicates dropped.
    "imports": ("""\
namespace Fmt

import Zeta::Thing
import System::IO
import Alpha
import System
import Zeta::Thing

fun f(): System::Int => 0
""",
"""\
namespace Fmt

import System
import System::IO

import Alpha
import Zeta::Thing

fun f(): System::Int
  ret 0
"""),

    # A wrapped signature: parameters flow, four in, filled; the return type with the last;
    # `where` on its own line.
    "signature": ("""\
namespace Fmt

import System

fun streamSomethingAlongTheWay<S, T, E>(source: S, initialValue: T, errorFallback: E, howManyTimes: Int): (stream: S, value: T) where Stream<S, T, E> => (stream = source, value = initialValue)
""",
"""\
namespace Fmt

import System

fun streamSomethingAlongTheWay<S, T, E>(source: S, initialValue: T, errorFallback: E,
    howManyTimes: Int): (stream: S, value: T)
    where Stream<S, T, E>
  ret (stream = source, value = initialValue)
"""),

    # `=> e` only when the function declares no return type and `=> e` takes at most two
    # lines, the `fun` line included; otherwise a block ending in `ret e`. A declaration on
    # more than one line has two blank lines each side, however it got there.
    "arrow_or_ret": ("""\
namespace Fmt

import System

fun typed(a: Int): Int => a + 1
fun short(a: Int) => a + 1
fun two(alphaCondition: Bool, betaCondition: Bool, gammaCondition: Bool) => anyOfThese(alphaCondition, betaCondition) || gammaCondition || alphaCondition && betaCondition
fun after(a: Int) => a
fun three(x: Int|String|None) => match(x)
  (i: Int) => "int"
  () => "other"
""",
"""\
namespace Fmt

import System

fun typed(a: Int): Int
  ret a + 1


fun short(a: Int) => a + 1


fun two(alphaCondition: Bool, betaCondition: Bool, gammaCondition: Bool) =>
    anyOfThese(alphaCondition, betaCondition) || gammaCondition || alphaCondition && betaCondition


fun after(a: Int) => a


fun three(x: Int|String|None)
  ret match(x)
    (i: Int) => "int"
    () => "other"
"""),

    # A body that is only `ret e` is `=> e` when no return type is declared.
    "ret_only": ("""\
namespace Fmt

import System

fun f(a: Int)
  ret a * 2
""",
"""\
namespace Fmt

import System

fun f(a: Int) => a * 2
"""),

    # Members: one-liners pack; a member on more than one line has a blank line each side.
    "members": ("""\
namespace Fmt

import System

class Point(x: Int, y: Int)
  fun sum() => x + y
  fun diff() => x - y
  fun scaled(k: Int): Point
    let nx = x * k
    ret Point(nx, y * k)
  fun neg() => Point(0 - x, 0 - y)
""",
"""\
namespace Fmt

import System

class Point(x: Int, y: Int)
  fun sum() => x + y
  fun diff() => x - y

  fun scaled(k: Int): Point
    let nx = x * k
    ret Point(nx, y * k)

  fun neg() => Point(0 - x, 0 - y)
"""),

    # A `let` in the body of a class keeps its `let`.
    "class_let": ("""\
namespace Fmt

import System

class Counter(start: Int)
  let step: Int = 2
  fun next(): Int
    ret start + step
""",
"""\
namespace Fmt

import System

class Counter(start: Int)
  let step: Int = 2

  fun next(): Int
    ret start + step
"""),

    # Top level: one-line declarations pack, as members do.
    "packing": ("""\
namespace Fmt

import System

let [const] ONE: Int = 1
let [const] TWO: Int = 2
fun three() => 3
fun four()
  ret ONE + 3
fun five(): Int => 5
class Six(x: Int)
fun seven(x: Int) => match(x)
  (*0) => 0
  ()  => 7
fun eight() => 8
""",
"""\
namespace Fmt

import System

let [const] ONE: Int = 1
let [const] TWO: Int = 2
fun three() => 3
fun four() => ONE + 3


fun five(): Int
  ret 5


class Six(x: Int)


fun seven(x: Int)
  ret match(x)
    (*0) => 0
    () => 7


fun eight() => 8
"""),

    # A comparison is marked by `*` once, before its first value; a type
    # test that binds nothing is `:T`, however it was written.
    "comparisons": ("""\
namespace Fmt

import System

fun shade(c: Int|None): Int => match(c)
  (*0|1 .. LIMIT) => 0
  (n*7) => n
  (_: Int) => 2
  () => 3
""",
"""\
namespace Fmt

import System

fun shade(c: Int|None): Int
  ret match(c)
    (*0 | 1 .. LIMIT) => 0
    (n*7) => n
    (:Int) => 2
    () => 3
"""),

    # The shortest spelling: `&&`, `||`, `is`, and brackets only where precedence needs them.
    "minimal": ("""\
namespace Fmt

import System

fun both(a: Bool, b: Bool): Bool => a ? b : false
fun either(a: Bool, b: Bool): Bool => a ? true : b
fun isInt(x: Int|String): Bool => match(x)
  (_: Int) => true
  ()       => false
fun parens(a: Int, b: Int, c: Int): Int => ((a + b)) * (c) + (a * b)
""",
"""\
namespace Fmt

import System

fun both(a: Bool, b: Bool): Bool
  ret a && b


fun either(a: Bool, b: Bool): Bool
  ret a || b


fun isInt(x: Int|String): Bool
  ret x is Int


fun parens(a: Int, b: Int, c: Int): Int
  ret (a + b) * c + a * b
"""),

    # A ternary in the `?` branch keeps its brackets; one in the `:` branch is a chain link.
    "nested_ternary": ("""\
namespace Fmt

import System

fun f(a: Bool, b: Bool): Int => a ? (b ? 1 : 2) : 3
fun g(a: Bool, b: Bool): Int => a ? 1 : (b ? 2 : 3)
""",
"""\
namespace Fmt

import System

fun f(a: Bool, b: Bool): Int
  ret a ? (b ? 1 : 2) : 3


fun g(a: Bool, b: Bool): Int
  ret a ? 1 : b ? 2 : 3
"""),

    # A wrapped operator run: each operator leads its line, four in.
    "operator_runs": ("""\
namespace Fmt

import System

fun anyOf(first: Bool, second: Bool, third: Bool): Bool => first
fun check(alphaCondition: Bool, betaCondition: Bool, gammaCondition: Bool, deltaCondition: Bool): Bool
  ret anyOf(alphaCondition, betaCondition, gammaCondition) || anyOf(betaCondition, gammaCondition, deltaCondition) || deltaCondition
""",
"""\
namespace Fmt

import System

fun anyOf(first: Bool, second: Bool, third: Bool): Bool
  ret first


fun check(alphaCondition: Bool, betaCondition: Bool, gammaCondition: Bool, deltaCondition: Bool): Bool
  ret anyOf(alphaCondition, betaCondition, gammaCondition)
      || anyOf(betaCondition, gammaCondition, deltaCondition)
      || deltaCondition
"""),

    # Literals keep their spelling.
    "literals": ("""\
namespace Fmt

import System

let [const] MASK: Int = 0x1F
let [const] BIG: Int = 1_000_000
let [const] BYTE: Int8 = 7i8
let [const] LETTER: Int32 = 'a'
let [const] HALF: Float = 0.50
""",
"""\
namespace Fmt

import System

let [const] MASK: Int = 0x1F
let [const] BIG: Int = 1_000_000
let [const] BYTE: Int8 = 7i8
let [const] LETTER: Int32 = 'a'
let [const] HALF: Float = 0.50
"""),

    # Three or more nested one-argument calls become a pipeline; two stay calls.
    "repipe": ("""\
namespace Fmt

import System

fun inc(a: Int): Int => a + 1
fun dbl(a: Int): Int => a * 2
fun two(a: Int): Int => dbl(inc(a))
fun three(a: Int): Int => dbl(inc(dbl(a)))
""",
"""\
namespace Fmt

import System

fun inc(a: Int): Int
  ret a + 1


fun dbl(a: Int): Int
  ret a * 2


fun two(a: Int): Int
  ret dbl(inc(a))


fun three(a: Int): Int
  ret a |> dbl |> inc |> dbl
"""),

    # `a & ~b` survives the parser's `&~`.
    "andnot": ("""\
namespace Fmt

import System

fun clear(a: Int, b: Int): Int => a & ~b
""",
"""\
namespace Fmt

import System

fun clear(a: Int, b: Int): Int
  ret a & ~b
"""),

    # Lets before a condition, a guard or a body stay where they are written, ended by `;`, and
    # break after a `;` when the line is too long (#70). A function body of lets and a value is
    # `=> let …; value` when that fits in two lines and no return type is declared, else a
    # block ending in `ret`, however the source wrote it.
    "leading_lets": ("""\
namespace Fmt

import System

fun pick(y: Int): Int
  if let doubled = y * 2; doubled > 10
    ret doubled
  else if let tripled = y * 3; let (high, low) = (tripled / 10, tripled % 10); high > low
    ret tripled
  ret match(y)
    (whole) if let half = whole / 2; half > 5 => half
    (whole) => let next = whole + 1; next * next

fun lengthy(first: Int): Int
  let apply = (n: Int) => let somethingRatherLong = n * 1000000001; let somethingElseLong = somethingRatherLong + 1000000002; somethingElseLong * 2
  ret apply(first)

fun small(n: Int)
  let squared = n * n
  ret squared + 1

fun long(n: Int) => let somethingRatherLong = n * 1000000001; let somethingElseLong = somethingRatherLong + 1000000002; let andAnotherOne = somethingElseLong * 3; andAnotherOne - 1

fun typed(n: Int): Int => let squared = n * n; squared * n
""",
"""\
namespace Fmt

import System

fun pick(y: Int): Int
  if let doubled = y * 2; doubled > 10
    ret doubled
  else if let tripled = y * 3; let (high, low) = (tripled / 10, tripled % 10); high > low
    ret tripled

  ret match(y)
    (whole) if let half = whole / 2; half > 5 => half
    (whole) => let next = whole + 1; next * next


fun lengthy(first: Int): Int
  let apply = (n: Int) => let somethingRatherLong = n * 1000000001;
      let somethingElseLong = somethingRatherLong + 1000000002;
      somethingElseLong * 2

  ret apply(first)


fun small(n: Int) => let squared = n * n; squared + 1


fun long(n: Int)
  let somethingRatherLong = n * 1000000001
  let somethingElseLong = somethingRatherLong + 1000000002
  let andAnotherOne = somethingElseLong * 3
  ret andAnotherOne - 1


fun typed(n: Int): Int
  let squared = n * n
  ret squared * n
"""),

    # A layout that has no place for a comment is never chosen: a body of lets with a comment
    # among them stays a block, though `=> let …; value` would fit (#70).
    "comment_keeps_block": ("""\
namespace Fmt

import System

fun small(n: Int)
  let a = n
  # why b
  let b = a
  ret b
""",
"""\
namespace Fmt

import System

fun small(n: Int)
  let a = n
  # why b
  let b = a
  ret b
"""),

    # `typealias Name: Type`, colon tight like every other.
    "typealias": ("""\
namespace Fmt

import System

typealias Count : Int
""",
"""\
namespace Fmt

import System

typealias Count: Int
"""),

    # A `namespace` after the first has three blank lines above it, whatever the declaration before it looked
    # like, and above its comment when it has one (#216); nothing above the first, even under a comment.
    "namespace_gap": ("""\
# The header.
namespace One

import System

fun long(): Int
  ret 1

typealias Count: Int
# About two.
namespace Two

import System

fun other(): Int
  ret 3
""",
"""\
# The header.
namespace One

import System

fun long(): Int
  ret 1


typealias Count: Int



# About two.
namespace Two

import System

fun other(): Int
  ret 3
"""),

}


class TestBootstrapFormat(TimedTestCase):
    _TIMEOUT = 600   # the round trip formats ~160 files, three runs each

    @classmethod
    def setUpClass(cls):
        cls.binary = shared_bootstrap_binary()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="yafl-format-")
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([self.binary, *args], capture_output=True, text=True, timeout=60, env=_RUN_ENV)

    def _dump(self, src: str) -> str:
        r = subprocess.run([self.binary, "--stage", "ast"], input=src, capture_output=True, text=True,
                           timeout=60, env=_RUN_ENV)
        self.assertEqual(0, r.returncode, r.stderr)
        return r.stdout

    def _format(self, name: str, src: str) -> str:
        path = self.dir / name
        path.write_text(src)
        r = self._run("--format", str(path))
        self.assertEqual((0, "", ""), (r.returncode, r.stdout, r.stderr), f"{name}: --format")
        return path.read_text()

    # ── the rules ───────────────────────────────────────────────────────────

    def test_rules(self):
        for name, (src, expected) in _RULES.items():
            with self.subTest(rule=name):
                self.assertEqual(expected, self._format(name + ".yafl", src))
                # The layout is a fixed point: formatted text formats to itself.
                self.assertEqual(expected, self._format(name + "_again.yafl", expected))

    # ── the command line ────────────────────────────────────────────────────

    def test_check_lists_what_is_not_formatted(self):
        src, expected = _RULES["ret_only"]
        bad, good = self.dir / "bad.yafl", self.dir / "good.yafl"
        bad.write_text(src)
        good.write_text(expected)
        r = self._run("--format-check", str(bad), str(good))
        self.assertEqual((1, f"{bad}\n", ""), (r.returncode, r.stdout, r.stderr))
        self.assertEqual(src, bad.read_text(), "--format-check rewrites nothing")
        r = self._run("--format-check", str(good))
        self.assertEqual((0, "", ""), (r.returncode, r.stdout, r.stderr))

    def test_a_directory_means_every_yafl_file_under_it(self):
        src, expected = _RULES["ret_only"]
        (self.dir / "sub").mkdir()
        for p in (self.dir / "a.yafl", self.dir / "sub" / "b.yafl", self.dir / "c.txt"):
            p.write_text(src)
        r = self._run("--format", str(self.dir))
        self.assertEqual((0, "", ""), (r.returncode, r.stdout, r.stderr))
        self.assertEqual(expected, (self.dir / "a.yafl").read_text())
        self.assertEqual(expected, (self.dir / "sub" / "b.yafl").read_text())
        self.assertEqual(src, (self.dir / "c.txt").read_text(), "only .yafl files are formatted")

    def test_a_file_that_does_not_parse_is_reported_and_left_alone(self):
        broken = "namespace Fmt\n\nfun f(: Int\n"
        path, other = self.dir / "broken.yafl", self.dir / "other.yafl"
        path.write_text(broken)
        other.write_text(_RULES["ret_only"][0])
        r = self._run("--format", str(path), str(other))
        self.assertEqual(1, r.returncode)
        self.assertEqual("", r.stdout)
        self.assertIn(f"{path}[", r.stderr)
        self.assertEqual(broken, path.read_text())
        self.assertEqual(_RULES["ret_only"][1], other.read_text(), "the other files are still formatted")

    def test_a_file_that_parses_with_errors_is_formatted_as_written(self):
        """`(Int, Int)` is a tuple type of two untyped entries named `Int`:
        an error (#201), but one in a tree the parser could build, so the
        formatter prints that tree as written."""
        src = "namespace Fmt\n\nfun pair(n: Int): (Int,Int)\n  ret (n, 1)\n"
        self.assertEqual("namespace Fmt\n\nfun pair(n: Int): (Int, Int)\n  ret (n, 1)\n",
                         self._format("untyped.yafl", src))

    def test_help_lists_the_formatter_options(self):
        r = self._run("-h")
        self.assertEqual(0, r.returncode)
        for option in ("--format", "--format-check"):
            self.assertIn(option, r.stdout)

    # ── the style guide ─────────────────────────────────────────────────────

    def test_style_guide_examples_are_in_the_layout(self):
        """Every `yafl` example in docs/style.md is a fixed point of the
        formatter: the guide cannot say one thing while the formatter does
        another. An example without a namespace is checked under one."""
        examples = re.findall(r"^```yafl\n(.*?)^```$", _STYLE_GUIDE.read_text(), re.S | re.M)
        self.assertGreater(len(examples), 10, "examples went missing?")
        for i, src in enumerate(examples, 1):
            with self.subTest(example=i, first_line=src.splitlines()[0]):
                text = src if src.startswith("namespace ") else "namespace Style\n\n" + src
                self.assertEqual(text, self._format(f"style_{i}.yafl", text))

    # ── the round trip ──────────────────────────────────────────────────────

    def test_round_trip_over_the_repository(self):
        self.assertGreater(len(_CORPUS), 100, "corpus went missing?")
        for path in _CORPUS:
            rel = path.relative_to(_REPO)
            with self.subTest(file=str(rel)):
                src = path.read_text()
                out = self._format(str(rel).replace("/", "_"), src)
                self.assertEqual(_comments(src), _comments(out), "every comment kept, in order")
                self.assertEqual(_tree(self._dump(src)), _tree(self._dump(out)), "the same tree")
                r = self._run("--format-check", str(self.dir / str(rel).replace("/", "_")))
                self.assertEqual(0, r.returncode, "a second format changes nothing")
