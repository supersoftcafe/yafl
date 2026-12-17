"""A name a pattern binds hides the same name outside the arm (#240).

An untyped binding (`lo = hidden`, or `(hidden, _)` in a tuple) takes its type
from the value it binds, which the first compile pass does not know yet. The
name is in scope from that first pass all the same, at no type, as an untyped
lambda parameter is. When it was left out until its type was known, the arm's
`hidden` resolved to the function of that name meanwhile, and a resolved name
is never looked up again.

These programs are compiled on their own: inside a larger program the passes
can meet things in an order that hides the bug, as the whole compiler did with
`env = env` in bootstrap/lower/ir/literal_discovery.yafl.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_and_run_stdlib


_PRELUDE = """namespace Main
import System

enum Node
  enum Empty()
  enum Chr(lo: Int, hi: Int)

# The outer name each arm's binding must hide.
fun hidden(text: String): String
  ret text

"""


class Test(TestCase):
    def test_a_field_binding_hides_a_function_of_its_name(self):
        self.assertEqual(5, compile_and_run_stdlib(_PRELUDE + """fun f(n: Node): Int
  ret match(n)
    (:Chr(lo = hidden)) => hidden
    () => 0

fun main(): Int
  ret f(Chr(5, 6))
"""))

    def test_a_tuple_binding_hides_a_function_of_its_name(self):
        self.assertEqual(7, compile_and_run_stdlib(_PRELUDE + """fun f(v: (:Int, :Int)): Int
  ret match(v)
    ((hidden, _)) => hidden

fun main(): Int
  ret f((7, 8))
"""))
