"""Structures built only from literals end as static data (#159).

Each program has a builder, `build`, that makes one structure from constants
alone: a stdlib container, a user-defined one, the command-line descriptor
System::Args builds. `use` reads the structure with an input known only at
run time, so the structure itself must survive to run time. Literal discovery
runs the builder at compile time, and the structure must then be static
data: nothing on the way from `build` to `use` allocates, or calls anything
that builds, at run time.
"""
from __future__ import annotations

import re

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c

# What a body must not hold once its structure is static: an allocation, or a
# call that builds.
_BUILDING = re.compile(r"\bobject_new\(|\barray_create\(|System__Containers__(append|put|add|prepend)\w*\(")


def _body(code: str, fn: str) -> str | None:
    """The C body of the function whose definition starts `fn`, or None when
    there is none (a builder whose every call became static data is gone)."""
    m = re.search(r"\n[^\n;]*\b" + re.escape(fn) + r"\w*\([^;{]*\)\n\{\n", code)
    return code[m.end():code.index("\n}\n", m.end())] if m else None


def _program(decls: str) -> str:
    """A program around `decls`, which declare `build()` and
    `use(structure, picked: Bool): Int`; it exits 0 when `use` agrees."""
    return ("namespace Test\nimport System\nimport System::Containers\nimport System::Args\n"
            + decls
            + "\nfun main(): Int\n  ret use(build(), sizeAtLeast(args(), 2))\n")


class TestStaticLiterals(TestCase):
    def check_static(self, decls: str, cls: str, builder: str | None = None) -> None:
        """`build`'s structure is static: neither `build` (if it survives)
        nor `main` builds at run time — no allocation, no call that builds,
        nor a call to `builder`, the C name of the function that makes it —
        and a static object of class `cls` was emitted."""
        code = compile_c(_program(decls), optimization_level=3)
        self.assertTrue(code, "compilation failed")
        building = _BUILDING if builder is None else re.compile(
            _BUILDING.pattern + r"|\b" + builder + r"_\w+\(")
        for name in ("Test__build", "Test__main"):
            body = _body(code, name)
            if body is not None:
                self.assertNotRegex(body, building,
                                    f"{name} still builds the structure at run time:\n{body}")
        self.assertRegex(code, r"_data = \{\n    \(object_t\*\)\(\(char\*\)obj_\w*" + cls,
                         f"no static {cls} was emitted")

    def test_list_of_constants(self):
        self.check_static("""
fun [inline(never)] build(): List<Int32> => listOf(1i32, 2i32, 3i32)
fun [inline(never)] use(l: List<Int32>, picked: Bool): Int => fold(l, picked ? 1 : 0, (acc, x) => acc + Int(x)) - 6
""", "_ListNode")

    def test_list_of_appends(self):
        self.check_static("""
fun [inline(never)] build(): List<String> => append(append(append(List<String>(), "a"), "b"), "c")
fun [inline(never)] use(l: List<String>, picked: Bool): Int => fold(l, picked ? 1 : 0, (acc, s) => acc + length(s)) - 3
""", "_ListNode")

    def test_list_from_a_fold(self):
        self.check_static("""
fun [inline(never)] build(): List<Int> => fold(Array<Int>(5, (i) => i), List<Int>(), (acc, i) => append(acc, i * i))
fun [inline(never)] use(l: List<Int>, picked: Bool): Int => fold(l, picked ? 1 : 0, (acc, x) => acc + x) - 30
""", "_ListNode")

    def test_array_of_appends(self):
        self.check_static("""
fun [inline(never)] build(): Array<Int32> => append(append(arrayOf(1i32), 2i32), 3i32)
fun [inline(never)] use(a: Array<Int32>, picked: Bool): Int => Int(a[picked ? 0 : 2]) - 3
""", "_ArrayBuf")

    def test_string_dict(self):
        self.check_static("""
fun [inline(never)] build(): Dict<String, String>
  ret put(put(put(Dict<String, String>(), "red", "#f00"), "green", "#0f0"), "blue", "#00f")
fun [inline(never)] use(d: Dict<String, String>, picked: Bool): Int
  ret (get(d, picked ? "red" : "green") ?? "") == "#0f0" ? 0 : 1
""", "DictNode")

    def test_int_dict(self):
        self.check_static("""
fun [inline(never)] build(): Dict<Int, String>
  ret put(put(put(Dict<Int, String>(), 1, "one"), 2, "two"), 3, "three")
fun [inline(never)] use(d: Dict<Int, String>, picked: Bool): Int => length(get(d, picked ? 1 : 3) ?? "") - 5
""", "DictNode")

    def test_string_set(self):
        self.check_static("""
fun [inline(never)] build(): Set<String> => add(add(add(Set<String>(), "x"), "y"), "z")
fun [inline(never)] use(s: Set<String>, picked: Bool): Int => contains(s, picked ? "w" : "y") ? 0 : 1
""", "DictNode")

    def test_user_tree(self):
        self.check_static("""
enum Tree
  enum Leaf(value: Int32)
  enum Node(left: Tree, right: Tree)

fun leaves(t: Tree): Int => match(t)
  (l: Leaf) => Int(l.value)
  (n: Node) => leaves(n.left) + leaves(n.right)

fun [inline(never)] build(): Tree => Node(Node(Leaf(1i32), Leaf(2i32)), Leaf(3i32))
fun [inline(never)] use(t: Tree, picked: Bool): Int => leaves(t) - (picked ? 7 : 6)
""", "Test__Node")

    def test_user_pinnable_chain(self):
        # A user's own late-linked chain, kept to the [shareable] promise as
        # the stdlib's List is: a chain is its first and last cell, every walk
        # stops at its own last cell, and a link onto a last cell already
        # linked copies the chain. So no holder of the shared literal sees a
        # cell another linked on, and every run may share it.
        self.check_static("""
class [final, pinnable, shareable] Cell(next: Cell|None, value: Int32)
class [final] Chain(first: Cell, last: Cell)

fun single(v: Int32): Chain
  let c = Cell(None, v)
  ret Chain(c, c)

fun link(ch: Chain, value: Int32): Chain
  let end = ch.last
  let cell = Cell(None, value)
  ret match(__builtin_pin_set__(end, end.next, cell))
    (taken: Cell) => link(copied(ch), value)
    ()            => Chain(ch.first, cell)

fun copied(ch: Chain): Chain => copyFrom(ch.first, ch.last, single(ch.first.value))

fun [tail] copyFrom(c: Cell, last: Cell, acc: Chain): Chain
  ret __builtin_op__<bool>("object_same", c, last) ? acc : match(c.next)
    (n: Cell) => copyFrom(n, last, link(acc, n.value))
    ()        => acc

fun [tail] sumTo(c: Cell, last: Cell, acc: Int): Int
  let total = acc + Int(c.value)
  ret __builtin_op__<bool>("object_same", c, last) ? total : match(c.next)
    (n: Cell) => sumTo(n, last, total)
    ()        => total

fun [inline(never)] build(): Chain => link(link(single(1i32), 2i32), 3i32)
fun [inline(never)] use(c: Chain, picked: Bool): Int => sumTo(c.first, c.last, picked ? 1 : 0) - 6
""", "Test__Cell")

    def test_enum_of_closures(self):
        # A closure inside an enum is two words, its code and its environment.
        self.check_static("""
enum Op
  enum Unary(name: String, f: (:Int): Int)
  enum Nullary(name: String)

fun [inline(never)] build(): List<Op>
  ret append(append(List<Op>(), Unary("inc", (n: Int) => n + 1)), Nullary("nop"))
fun [inline(never)] use(ops: List<Op>, picked: Bool): Int => fold(ops, picked ? 1 : 0, (acc, o) => match(o)
  (u: Unary)   => u.f(acc)
  (n: Nullary) => acc) - 1
""", "_ListNode")

    def test_regex(self):
        # A pattern compiled from a constant: its program is static data.
        self.check_static("""
fun [inline(never)] build(): Regex => Regex("(a|b)+[0-9]?\\\\.c*$")
fun [inline(never)] use(r: Regex, picked: Bool): Int => matches(r, picked ? "x" : "abba7.cc") ? 0 : 1
""", "_ArrayBuf", "System__Regex")

    def test_args_descriptor(self):
        # System::Args' descriptor, built the way the port's driver builds its
        # own. Args itself is a flat struct; its list of Args is the static,
        # each Arg's closure two words of it.
        self.check_static("""
class [final] S(a: Bool, v: String)

fun setV(s: S, v: String): S|String => with s(v = v)

fun [inline(never)] build(): Args<S> => Args("prog", "tool", List<Arg<S>>()
  |> (l) => append(l, Flag(listOf("-a"), "first", (s: S) => with s(a = true)))
  |> (l) => append(l, Value(listOf("-v", "--value"), "V", "value", setV))
  |> (l) => append(l, Positional("files", AtLeastOne(), "inputs", (s: S, vs: List<String>) => s)))
fun [inline(never)] use(a: Args<S>, picked: Bool): Int => length(a.prog) - (picked ? 3 : 4)
""", "_ListNode")
