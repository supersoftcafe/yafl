"""A tuple type's entry needs a type (#201).

In a tuple type the colon precedes the type: `(:Int, :Int)` is a pair of Ints
and `(a: Int, b: Int)` a pair of named Ints. Written `(Int, Int)`, it is two
entries NAMED `Int` with no type. That parses, and the tree is kept as written
(the formatter prints it back unchanged), but it is an error, reported by the
parser at the entry: nothing later can tell a missing type from one not
inferred yet.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_errors

_HEADER = "namespace T\nimport System\n"


def _errors(body: str) -> str:
    return compile_errors(_HEADER + body)


class TestTupleEntryTypes(TestCase):
    def assertNoType(self, errors: str, name: str, at: str):
        self.assertIn(f"{at} - Tuple entry '{name}' has no type (an entry that is only a type is written ':{name}')",
                      errors)

    def test_a_result_type(self):
        errors = _errors("fun pair(n: Int): (Int, Int)\n  ret (n, 1)\n"
                         "fun main(): Int\n  let (a, b) = pair(4)\n  ret a + b\n")
        self.assertNoType(errors, "Int", "test.yafl[3:20]")
        self.assertNoType(errors, "Int", "test.yafl[3:25]")

    def test_a_parameter_type(self):
        errors = _errors("fun first(p: (Int, Int)): Int\n  ret 0\n"
                         "fun main(): Int\n  ret first((1, 2))\n")
        self.assertNoType(errors, "Int", "test.yafl[3:15]")

    def test_a_lets_type(self):
        errors = _errors("fun main(): Int\n  let p: (Int, Int) = (1, 2)\n  ret 0\n")
        self.assertNoType(errors, "Int", "test.yafl[4:11]")

    def test_a_destructure_of_a_written_tuple(self):
        errors = _errors("fun main(): Int\n  let (a, b):(Int,Int) = (1, 2)\n  ret a + b\n")
        self.assertNoType(errors, "Int", "test.yafl[4:15]")

    def test_a_lazy_destructure(self):
        errors = _errors("fun live(n: Int): Int\n  let [lazy] (a, b): (Int, Int) = (n, 1)\n  ret a + b\n"
                         "fun main(): Int\n  ret live(0)\n")
        self.assertNoType(errors, "Int", "test.yafl[4:23]")

    def test_a_top_level_destructure(self):
        errors = _errors("let (a, b): (Int, Int) = (1, 2)\nfun main(): Int\n  ret a + b\n")
        self.assertNoType(errors, "Int", "test.yafl[3:14]")

    def test_a_callable_types_parameters(self):
        errors = _errors("fun apply(f: (x): Int): Int\n  ret f(1)\n"
                         "fun main(): Int\n  ret apply((x: Int) => x)\n")
        self.assertNoType(errors, "x", "test.yafl[3:15]")

    def test_an_entry_with_only_a_default(self):
        errors = _errors("fun main(): Int\n  let p: (a = 1) = ()\n  ret 0\n")
        self.assertNoType(errors, "a", "test.yafl[4:11]")

    def test_each_untyped_entry_is_reported(self):
        errors = _errors("fun main(): Int\n  let p: (:Int, b, c: Int, d) = (1, 2, 3, 4)\n  ret 0\n")
        self.assertNoType(errors, "b", "test.yafl[4:17]")
        self.assertNoType(errors, "d", "test.yafl[4:28]")
        self.assertNotIn("'c'", errors)

    def test_typed_entries_and_grouped_types_are_accepted(self):
        errors = _errors("class Word(text: String)\n"
                         "fun pick(ok: Bool): (Word|None)\n  ret ok ? Word(\"w\") : None\n"
                         "fun main(): Int\n"
                         "  let p: (:Int, :Int) = (1, 2)\n"
                         "  let q: (a: Int, b: Int = 2) = (a = 1)\n"
                         "  let (x, y) = p\n"
                         "  ret x + y + q.a + q.b\n")
        self.assertEqual("", errors)
