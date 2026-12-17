"""A generic call's result, nested inside another generic, reaches an untyped let.

`mk<T>(x: T): List<_N<T>>` called as `mk<Int>(7)`: on an early pass the
signature is half resolved — `List` is an enum type, but its argument `_N<T>`
is still the names as written — and substituting `Int` leaves that raw `T`
behind. An untyped let takes only a concrete type, and an enum type with an
unresolved argument is not one, so the let waits for `List<_N<Int>>`. When it
took the half-resolved type, the `T` stayed: an inferred type only ever widens
(#241).

The program runs as a [test] in compiler/yafl_tests/generic_nesting.yafl, but
there the rest of the test program changes the order the passes see things
in, and the half-resolved type never reached the let. Compiled on its own, it
did.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_and_run_stdlib_capture


# The first program of compiler/yafl_tests/generic_nesting.yafl.
_PROGRAM = """namespace Main
import System
import System::Containers

enum _N<T>
  enum _X()
  enum _C(v: T, n: _N<T>)

fun mk<T>(x: T): List<_N<T> >
  ret prepend<_N<T> >(_C<T>(x, _X<T>()), List<_N<T> >())

fun headValue<T>(list: List<_N<T> >, fallback: T): T
  ret match(head<_N<T> >(list))
    (node: _N<T>) => match(node)
      (link: _C) => link.v
      (:_X) => fallback
    (:None) => fallback

fun main(): System::Int
  let one = mk<Int>(7)
  let two = prepend<_N<Int> >(_C<Int>(3, _X<Int>()), one)
  System::print(String(headValue<Int>(two, -1)) + "," + String(headValue<Int>(one, -1)) + "\\n")
  ret 0
"""


class Test(TestCase):
    def test_an_untyped_let_takes_the_substituted_result(self):
        self.assertEqual((0, "3,7\n"), compile_and_run_stdlib_capture(_PROGRAM))
