"""Literal discovery (#159, lowering/literal_discovery.py).

A call whose arguments are all compile-time constants is run by the compiler.
When it finishes inside the budget, its value — every object it built
included, arrays and string-keyed dicts among them — is emitted as C static
data and the call becomes a load of it. Anything else stays where it is:
nothing is run ahead of where the program runs it.

What the programs compute is checked by compiler/yafl_tests/literal_discovery.yafl.
"""
from __future__ import annotations

import re

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c

_ARRAY_OF = "System__Containers__arrayOf"


def _elements(*values: int) -> str:
    """The regex for a static array's initialiser holding Int32 `values`."""
    return r"\{" + r",\s*".join(rf"\(\(int32_t\){v}\)" for v in values) + r"\}"

_IN_FUNCTION = """namespace Test
import System
import System::Containers

fun has(c: Int32, a: Array<Int32>): Bool
  ret size(a) > 0 && (a[0] == c || (size(a) > 1 && a[1] == c) || (size(a) > 2 && a[2] == c))

fun isVowelish(c: Int32): Bool
  ret has(c, arrayOf('a', 'e', 'i'))

fun main(): Int
  ret isVowelish(sizeAtLeast(args(), 2) ? 'x' : 'e') ? 0 : 1
"""

_IN_GLOBAL = """namespace Test
import System
import System::Containers

let table: Array<Int32> = arrayOf('x', 'y')

fun main(): Int
  ret size(table) == 2 ? 0 : 1
"""

# The interpreter does not count codepoints, so `shout("hi")` cannot be run at
# compile time — and nothing is run ahead of where the program runs it, so it
# stays a call.
_UNFINISHED = """namespace Test
import System
import System::Containers

fun [inline(never)] shout(s: String): Int
  ret codepointCount(s + "!")

fun [inline(never)] scaled(n: Int): Int
  ret n * shout("hi")

fun main(): Int
  ret scaled(sizeAtLeast(args(), 2) ? 2 : 1) == 3 ? 0 : 1
"""

# A Dict keyed by strings: the interpreter hashes and compares strings as the
# runtime does, so the whole tree is static data.
_STRING_DICT = """namespace Test
import System
import System::Containers

fun [inline(never)] colours(): Dict<String, String>
  ret put(put(put(put(Dict<String, String>(), "red", "#f00"), "green", "#0f0"), "blue", "#00f"), "red", "#e00")

fun main(): Int
  ret match(get(colours(), sizeAtLeast(args(), 2) ? "green" : "red"))
    (s: String) => s == "#e00" ? 0 : 1
    ()          => 2
"""

# Index 5 of a one-element array aborts: evaluating it ahead of time would
# abort the program before `main`, whether or not the branch ever runs.
_ABORTS = """namespace Test
import System
import System::Containers

fun [inline(never)] fifth(): Int32
  ret arrayOf(1i32)[5]

fun [inline(never)] pick(n: Int32): Int32
  ret n > 100i32 ? fifth() : 0i32

fun main(): Int
  ret pick(sizeAtLeast(args(), 2) ? 200i32 : 1i32) == 0i32 ? 0 : 1
"""


# A bigint beyond a machine word is a compound literal: stack storage when it
# appears in code. A value computed at compile time is read from a global.
_BIG_RESULT = """namespace Test
import System
import System::Containers

fun [inline(never)] big(n: Int): Int
  ret n + 100000000000000000000

fun main(): Int
  ret big(1) == 100000000000000000001 && sizeAtLeast(args(), 1) ? 0 : 1
"""


# Appends are a construction: each one, given a literal, makes the next
# literal. The array ends static; the list (whose nodes a later append may
# still link onto) ends as plain constructions in the code.
_APPENDS = """namespace Test
import System
import System::Containers

fun total(l: List<Int32>): Int => fold(l, 0, (acc, x) => acc + Int(x))

fun pick(a: Array<Int32>, l: List<Int32>, i: Int): Int => Int(a[i]) + total(l)

fun main(): Int
  let a = append(append(arrayOf(1i32), 2i32), 3i32)
  let l = append(append(List<Int32>(), 4i32), 5i32)
  ret pick(a, l, sizeAtLeast(args(), 2) ? 1 : 2) == 12 ? 0 : 1
"""

# Only inlining shows `arrayOf(97i32, 98i32)` its constants: in `near` they
# are its parameter.
_AFTER_INLINING = """namespace Test
import System
import System::Containers

fun has(c: Int32, a: Array<Int32>): Bool
  ret size(a) > 1 && (a[0] == c || a[1] == c)

fun [inline(always)] near(n: Int32, c: Int32): Bool
  ret has(c, arrayOf(n, n + 1i32))

fun main(): Int
  ret near(97i32, sizeAtLeast(args(), 2) ? 120i32 : 98i32) ? 0 : 1
"""

# A global whose initialiser is a constant — here a function — is settled by
# stage 2, which runs no calls, so it is settled with stage 1 turned off too.
_CONSTANT_GLOBAL = """namespace Test
import System

fun impl(s: String): Int
  ret length(s)

let h: (:String): Int = impl

fun main(): Int
  ret h("abc") + h("de") - 5
"""


def _body(code: str, fn: str) -> str:
    """The C body of the function whose definition starts `fn` (its return
    type may be left out: an anonymous struct's number is no part of it)."""
    m = re.search(r"\n[\w* ]*?(?<!\w)" + re.escape(fn) + r"\w*\([^;{]*\)\n\{\n", code)
    assert m, f"no definition of {fn}"
    return code[m.end():code.index("\n}\n", m.end())]


def _c(src: str | list[tuple[str, str]], level: int, args: tuple[str, ...] = ()) -> str:
    code = compile_c(src, optimization_level=level, args=args)
    assert code, "compilation failed"
    return code


# Calls with literal parameters, each kept a call by [inline(never)]: only
# literal discovery can compute them.
_LITERAL_PARAMETERS = """namespace Test
import System

fun [inline(never)] third(x: Int): Int
  ret x / 3

fun [inline(never)] scaled(n: Int): Int
  ret n * third(36) + third(-7)

fun main(): Int
  ret scaled(2) == 22 ? 0 : 1
"""

# A fold over a literal count building a string. `pick` reads it with an
# input known only at run time, so the string must survive to run time.
_REPEATED = """namespace Test
import System
import System::Containers

fun [inline(never)] repeated(s: String, n: Int): String => fold(Array<Int>(n, (i) => i), "", (acc, i) => acc + s)

fun [inline(never)] pick(s: String, picked: Bool): Int => picked ? 1 : length(s) - 8

fun main(): Int
  ret pick(repeated("ab", 4), sizeAtLeast(args(), 2))
"""

# A branch on a constant the compiler computed (k is 2): its arm is the one
# taken, so the list it joins is a constant, and so are the appends to it.
_BRANCH_ON_A_CONSTANT = """namespace Test
import System
import System::Containers

fun [inline(never)] use(l: List<Int>, picked: Bool): Int => fold(l, picked ? 1 : 0, (acc, x) => acc + x) - 15

fun main(): Int
  let k = size(arrayOf(1, 2))
  let first = k > 1 ? listOf(1, 2, 3) : listOf(9)
  let l = append(append(first, 4), 5)
  ret use(l, sizeAtLeast(args(), 2))
"""

# The same, through a loop inlining moved into main: `count` is
# [inline(always)], so at -O3 its loop is main's own code, with constant
# starting values. Run, it is the value it leaves (k is 4).
_LOOP_IN_THE_CALLER = """namespace Test
import System
import System::Containers

fun [inline(never)] use(l: List<Int>, picked: Bool): Int => fold(l, picked ? 1 : 0, (acc, x) => acc + x) - 10

fun [tail, inline(always)] count(n: Int, acc: Int): Int => n == 0 ? acc : count(n - 1, acc + 1)

fun main(): Int
  let k = count(3, 1)
  let first = k > 3 ? listOf(1, 2, 3) : listOf(9)
  let l = append(first, 4)
  ret use(l, sizeAtLeast(args(), 2))
"""

# Loops in main that leave by one of two exits (find), feed one another, and
# nest: each runs from constants, so main is left with no loop at all.
_LOOP_CHAIN = """namespace Test
import System
import System::Containers

fun [tail, inline(always)] count(n: Int, acc: Int): Int => n == 0 ? acc : count(n - 1, acc + 1)

fun [tail, inline(always)] find(n: Int, acc: Int): Int => n == 0 ? acc : (acc > 10 ? 100 + acc : find(n - 1, acc * 2))

fun [tail, inline(always)] sumTo(n: Int, acc: Int): Int => n == 0 ? acc : sumTo(n - 1, acc + count(n, 0))

fun [inline(never)] use(x: Int, picked: Bool): Int => picked ? 1 : x - 10132

fun main(): Int
  let a = count(3, 0)
  let b = count(a, 10)
  let c = find(10, 1)
  let d = count(c, 0)
  ret use(sumTo(4, 0) * 1000 + a + b + d, sizeAtLeast(args(), 2))
"""
# A global regex from a constant pattern: compiled at compile time, so no
# call to Regex, and no lazy global, is left.
_REGEX_GLOBAL = """namespace Test
import System
import System::Containers

let digits: Regex = Regex("[0-9]+")

fun main(): Int
  ret matches(digits, sizeAtLeast(args(), 2) ? "x" : "a42") ? 0 : 1
"""
_REGEX_CALL = re.compile(r"\bSystem__Regex_\w+\(")

# Globals that are constants, strings among them, settle: no initialiser of
# theirs is left to run at startup. One that reads the command line is not a
# constant, and neither is one built from it.
_STRING_GLOBALS = """namespace Test
import System
import System::Containers

let NAME: String = "Bob"
let SIZE: Int = 42
let greeting: String = "Hello, " + NAME + "!"
let sentence: String = $"Before {NAME} drives {SIZE} miles"
let label: String = "n=" + String(12345)

fun numbers(lo: Int, hi: Int): String => fold(Array<Int>(hi - lo + 1, (i) => lo + i), "", (acc, i) => acc + String(i) + ",")
let a: String = numbers(1, 20)
let b: String = numbers(21, 40)
let c: String = a + b

let joined: String = join(listOf("x", "y", "z"), "-")

let late: String = sizeAtLeast(args(), 2) ? "x" : "y"
let built: String = late + "!"

fun [inline(never)] use(s: String, picked: Bool): Int => picked ? 1 : length(s)

fun main(): Int
  let p = sizeAtLeast(args(), 9)
  ret use(greeting, p) + use(sentence, p) + use(label, p) + use(c, p) + use(joined, p) + use(built, p) - 162
"""

# The same strings as locals in main: each is a literal, built by nothing.
_LOCAL_STRINGS = """namespace Test
import System
import System::Containers

let NAME: String = "Bob"
let SIZE: Int = 42

fun [inline(never)] use(s: String, picked: Bool): Int => picked ? 1 : length(s) - 37

fun main(): Int
  let greeting = "Hello, " + NAME + "!"
  let sentence = $"Before {NAME} drives {SIZE} miles"
  ret use(greeting + sentence, sizeAtLeast(args(), 2))
"""

# The list version of a, b and c: c links onto a's last node, so c is a's
# nodes then b's, and all of them are static once each.
_LIST_GLOBALS = """namespace Test
import System
import System::Containers

fun upTo(lo: Int, hi: Int): List<Int> => fold(Array<Int>(hi - lo + 1, (i) => lo + i), List<Int>(), (acc, i) => append(acc, i))
let a: List<Int> = upTo(1, 20)
let b: List<Int> = upTo(21, 40)
let c: List<Int> = concat(a, b)

fun total(l: List<Int>): Int => fold(l, 0, (acc, x) => acc + x)
fun [inline(never)] use(x: List<Int>, y: List<Int>, z: List<Int>, picked: Bool): Int
  ret picked ? 1 : total(x) * 1000000 + total(y) * 1000 + total(z) - 210610820

fun main(): Int
  ret use(a, b, c, sizeAtLeast(args(), 2))
"""


# Several concatenations and an append onto the same list globals: each is
# evaluated seeing the links the earlier ones made, so all are static.
_SHARED_CONCATS = """namespace Test
import System
import System::Containers

fun upTo(lo: Int, hi: Int): List<Int> => fold(Array<Int>(hi - lo + 1, (i) => lo + i), List<Int>(), (acc, i) => append(acc, i))
let a: List<Int> = upTo(1, 5)
let b: List<Int> = upTo(6, 10)
let c: List<Int> = concat(a, b)
let d: List<Int> = concat(a, b)
let e: List<Int> = concat(b, a)
let f: List<Int> = append(a, 99)
let g: List<Int> = concat(c, e)

fun total(l: List<Int>): Int => fold(l, 0, (acc, x) => acc + x)
fun [inline(never)] use(x: Int, picked: Bool): Int => picked ? 1 : x - 389

fun main(): Int
  ret use(total(c) + total(d) + total(e) + total(f) + total(g), sizeAtLeast(args(), 2))
"""


# A run links node 6 onto a's last node, a static's empty field: node 6 is a
# static from then on, though the Box the code builds holds it. A later run,
# reaching node 6 through the Box, links node 7 onto that static too.
_FILL_THROUGH_A_CONSTRUCTION = """namespace Test
import System
import System::Containers

fun upTo(lo: Int, hi: Int): List<Int> => fold(Array<Int>(hi - lo + 1, (i) => lo + i), List<Int>(), (acc, i) => append(acc, i))
let a: List<Int> = upTo(1, 5)

class Box(l: List<Int>, pad: Int, q: Int, r: Int, s: Int, t: Int, u: Int, v: Int, w: Int)

fun [inline(never)] mk(n: Int): Box => Box(append(a, n), 1, 2, 3, 4, 5, 6, 7, 8)
fun [inline(never)] more(b: Box, n: Int): List<Int> => append(b.l, n)

fun total(l: List<Int>): Int => fold(l, 0, (acc, x) => acc + x)
fun [inline(never)] use(x: List<Int>, y: List<Int>, picked: Bool): Int => picked ? 1 : total(x) + total(y) - 49

fun main(): Int
  let bx = mk(6)
  let z = more(bx, 7)
  ret use(bx.l, z, sizeAtLeast(args(), 2))
"""

# Two files that each append to one static list. `total` reads the lists with
# an input known only at run time, so they must survive to run time.
_APPENDS_IN_TWO_FILES = [("a.yafl", """namespace Test
import System
import System::Containers

let base: List<Int> = listOf(1, 2, 3)

fun [inline(never)] total(l: List<Int>, picked: Bool): Int => picked ? 1 : fold(l, 0, (sum, x) => sum + x)

fun [inline(never)] here(picked: Bool): Int => total(append(base, 4), picked)

fun main(): Int
  ret here(sizeAtLeast(args(), 2)) + there(sizeAtLeast(args(), 2)) - 21
"""), ("b.yafl", """namespace Test
import System
import System::Containers

fun [inline(never)] there(picked: Bool): Int => total(append(base, 5), picked)
""")]


def _initialiser(code: str, name: str) -> bool:
    """Whether global `name` still has an initialiser to run at startup."""
    return re.search(r"\n\S+ _lambdas__lambda_Test__" + name + r"_\w*\(object_t\* this\)\n\{", code) is not None

class TestLiteralDiscovery(TestCase):
    def test_a_constant_array_in_a_function_is_static_data(self):
        for level in (1, 3):
            with self.subTest(level=level):
                code = _c(_IN_FUNCTION, level)
                self.assertNotIn(_ARRAY_OF, code, "the constant array is still built at run time")
                self.assertRegex(code, _elements(97, 101, 105), "its elements are not static data")

    def test_a_constant_array_global_is_static_data(self):
        code = _c(_IN_GLOBAL, 1)
        self.assertNotIn(_ARRAY_OF, code, "the global's array is still built at run time")
        self.assertNotIn("lambda_Test__table", code, "the global still has a run-time initialiser")
        self.assertRegex(code, _elements(120, 121))

    def test_a_call_it_cannot_finish_stays_a_call(self):
        code = _c(_UNFINISHED, 1)
        self.assertIn("Test__shout", _body(code, "object_t* Test__scaled"),
                      "a call the compiler could not finish was moved")
        self.assertNotIn("__start__", code, "something was run ahead of the program")

    def test_a_string_keyed_dict_is_static_data(self):
        code = _c(_STRING_DICT, 1)
        self.assertNotIn("Test__colours", _body(code, "object_t* Test__main"),
                         "the dict is still built at run time")
        self.assertNotIn("System__Containers__put", code, "a put survives")

    def test_a_call_that_aborts_is_left_alone(self):
        code = _c(_ABORTS, 1)
        self.assertIn("X5bX5d", _body(code, "Test__fifth"),
                      "the aborting index was evaluated away")

    def test_a_big_int_value_is_read_from_a_global(self):
        code = _c(_BIG_RESULT, 1)
        self.assertNotIn("Test__big", _body(code, "object_t* Test__main"), "big(1) was not computed")
        self.assertNotIn("INTEGER_LITERAL_N", _body(code, "object_t* Test__main"),
                         "a big Int literal in code is stack storage")

    def test_appends_to_a_literal_make_literals(self):
        code = _c(_APPENDS, 1)
        body = _body(code, "object_t* Test__main")
        self.assertNotIn("System__Containers__append", body, "an append survives")
        self.assertRegex(code, _elements(1, 2, 3), "the array is not static data")
        # A list node is [shareable]: the literal list is static data too.
        self.assertNotIn("object_new(obj_System__Containers___ListNode", body,
                         "the list is still built at run time")
        self.assertRegex(code, r"_data = \{\n    \(object_t\*\)\(\(char\*\)obj_\w*_ListNode",
                         "the list's nodes are not static data")

    def test_calls_with_literal_parameters_are_computed(self):
        body = _body(_c(_LITERAL_PARAMETERS, 1), "object_t* Test__main")
        self.assertNotIn("Test__scaled", body, "scaled(2) was not computed")
        self.assertNotIn("Test__third", body, "third(36) was not computed")

    def test_a_fold_building_a_string_is_a_literal(self):
        code = _c(_REPEATED, 3)
        body = _body(code, "object_t* Test__main")
        self.assertNotIn("Test__repeated", body, 'repeated("ab", 4) was not computed')
        self.assertNotIn("str_append", body, "the string is built at run time")
        self.assertIn('"abababab"', code, "the repeated string is not a literal")

    def test_a_literal_inlining_reveals_is_static_data(self):
        code = _c(_AFTER_INLINING, 3)
        self.assertNotIn(_ARRAY_OF, code, "the array is still built at run time")
        self.assertRegex(code, _elements(97, 98), "its elements are not static data")

    def test_a_branch_on_a_computed_constant_is_decided(self):
        code = _c(_BRANCH_ON_A_CONSTANT, 3)
        body = _body(code, "object_t* Test__main")
        self.assertNotIn("System__Containers__append", body, "an append after the branch survives")
        self.assertNotIn("integer_test_gt", body, "the branch is still taken at run time")

    def test_a_loop_in_the_caller_is_run(self):
        code = _c(_LOOP_IN_THE_CALLER, 3)
        body = _body(code, "object_t* Test__main")
        self.assertNotIn("loophead", body, "the loop still runs at run time")
        self.assertNotIn("integer_test", body, "a branch is still taken at run time")
        self.assertNotIn("System__Containers__append", body, "the append after the loop survives")

    def test_chained_nested_and_two_exit_loops_are_run(self):
        body = _body(_c(_LOOP_CHAIN, 3), "object_t* Test__main")
        self.assertNotIn("loophead", body, "a loop in main still runs at run time")
    def test_a_global_regex_is_static_data(self):
        code = _c(_REGEX_GLOBAL, 3)
        self.assertNotRegex(code, _REGEX_CALL, "the pattern is compiled at run time")
        self.assertNotIn("lazy_fetch", _body(code, "object_t* Test__main"), "the regex is a lazy global")

    def test_the_step_budget_bounds_a_run(self):
        # The same pattern, with too few steps to compile it: the call stays.
        code = _c(_REGEX_GLOBAL, 3, args=("--literal-step-budget", "10"))
        self.assertRegex(code, _REGEX_CALL, "a run finished beyond its step budget")

    def test_constant_string_globals_settle(self):
        code = _c(_STRING_GLOBALS, 3)
        for name in ("greeting", "sentence", "label", "a", "b", "c", "joined"):
            self.assertFalse(_initialiser(code, name), f"{name} is still built at startup")
        for name in ("late", "built"):
            self.assertTrue(_initialiser(code, name), f"{name} reads the command line, but was settled")

    def test_concats_onto_shared_globals_are_static(self):
        code = _c(_SHARED_CONCATS, 3)
        for name in ("c", "d", "e", "f", "g"):
            self.assertFalse(_initialiser(code, name), f"{name} is still built at startup")

    def test_constant_local_strings_are_literals(self):
        body = _body(_c(_LOCAL_STRINGS, 3), "object_t* Test__main")
        self.assertNotRegex(body, r"\bstr_(append|concat_n|ascii)\w*\(", "a string in main is still built at run time")

    def test_list_globals_share_their_nodes(self):
        code = _c(_LIST_GLOBALS, 3)
        self.assertFalse(_initialiser(code, "c"), "c is still built at startup")
        nodes = len(re.findall(r"_data = \{\n    \(object_t\*\)\(\(char\*\)obj_System__Containers___ListNode", code))
        self.assertEqual(40, nodes, "c's nodes are not a's and b's own")

    def test_appends_in_two_files_are_both_static(self):
        # Each file's append fills the same node of `base`: the second file's
        # waits a round, and is then folded as a copy.
        code = _c(_APPENDS_IN_TWO_FILES, 1)
        for name in ("here", "there"):
            body = _body(code, "object_t* Test__" + name)
            self.assertNotIn("System__Containers__append", body, f"the append in {name} survives")
            self.assertNotIn("object_new(", body, f"the list in {name} is still built at run time")

    def test_a_fill_reached_through_a_construction_is_the_static(self):
        code = _c(_FILL_THROUGH_A_CONSTRUCTION, 3)
        nodes = len(re.findall(r"_data = \{\n    \(object_t\*\)\(\(char\*\)obj_System__Containers___ListNode", code))
        self.assertEqual(7, nodes, "nodes 1 to 7 are not all static")
        self.assertNotRegex(code, r"\(\(object_t\*\)0\)\n  , INTEGER_LITERAL_1\(0, 6\)",
                            "node 7 is not linked onto node 6's static")

    def test_it_can_be_turned_off(self):
        # --no-literal-discovery: the array is built at run time again.
        code = _c(_IN_FUNCTION, 1, args=("--no-literal-discovery",))
        self.assertIn(_ARRAY_OF, code, "the constant call was still run by the compiler")

    def test_a_constant_global_is_settled_when_turned_off(self):
        # --no-literal-discovery turns off running calls, not settling.
        code = _c(_CONSTANT_GLOBAL, 1, args=("--no-literal-discovery",))
        self.assertNotIn("lambda_Test__h", code, "the global still has a run-time initialiser")


class TestConstructions(TestCase):
    """What counts as a construction (`_construction_stores`): stage 1's
    literals and stage 2's statics both start from it. No source program
    reaches a write through another name today, so the IR is built by hand."""

    @staticmethod
    def _ops(write_through: str) -> list:
        from codegen.ops import Move, NewObject
        from codegen.param import Integer, ObjectField, StackVariable
        from codegen.typedecl import DataPointer, Int
        ptr = DataPointer()
        obj, other = StackVariable(ptr, "obj"), StackVariable(ptr, "other")
        return [NewObject("Test__Box", obj),
                Move(ObjectField(Int(32), obj, "Test__Box", "v", None, fresh=True), Integer(1, 32)),
                Move(other, obj),
                Move(ObjectField(Int(32), StackVariable(ptr, write_through), "Test__Box", "v", None),
                     Integer(2, 32))]

    def test_a_later_write_through_its_register_is_not_a_construction(self):
        from lowering.literal_discovery import _construction_stores
        self.assertEqual({}, _construction_stores(self._ops("obj"), {"obj", "other"}))

    def test_a_later_write_through_a_copy_is_not_a_construction(self):
        # `other` is `obj` under another name: its write reaches the object.
        from lowering.literal_discovery import _construction_stores
        self.assertEqual({}, _construction_stores(self._ops("other"), {"obj", "other"}))
