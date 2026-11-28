"""A lambda inside a GENERIC function must be specialised per instantiation.

The shape is a generic lambda inside a generic function:

    fun addAll<T>(a: Chain<T>, b: Chain<T>): Chain<T>
      ret foldChain<T, Chain<T>>(b, a, (acc: Chain<T>, x: T) => ChainLink<T>(x, acc))

This test DEFINES that function — and the chain and fold it uses — itself
rather than borrowing them from the stdlib. It used to ride on `concat<T>`, which had exactly this shape until
`concat` was rewritten to build through a ListBuilder — at which point the
lambda disappeared and this test silently stopped guarding anything. A test
for a LANGUAGE guarantee must not depend on how a library happens to be
implemented today. Monomorphisation copies the body
per `T`, but every copy keeps the SAME `line_ref`, so the lifted lambda class
must be named per instantiation or the copies collide onto one class and
whichever `T` was lowered first wins.

When they collide, `concat<A>` runs the lambda specialised for `B`: it calls
`append<B>`, builds a `ChainEnd<B>`, and the resulting chain is matched against
`ChainEnd<A>`/`ChainLink<A>` vtables — matching NEITHER, so codegen's fallback
fires and the program aborts with no diagnostic. A SILENT MISCOMPILE.

Found by the self-hosted compiler port, which is the first program to call
`concat` at many different element types.

That both instantiations run correctly is a [test] in
compiler/yafl_tests/generic_lambda_monomorphisation.yafl.

Runtime behaviour is checked by compiler/yafl_tests/generic_lambda_monomorphisation.yafl.
"""
from __future__ import annotations

import re


from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c


_TWO_INSTANTIATIONS = """namespace Test
import System
import System::Containers

class [final] A2(aname: String)
# A2 holds a pointer and B2 an Int32: the two instantiations must differ in
# REPRESENTATION, or representation dedup merges the correct lambda classes
# back into one — and the wrong lambda would run without a visible failure.
class [final] B2(bnum: Int32)

enum Chain<T>
  enum ChainEnd()
  enum ChainLink(value: T, next: Chain<T>)

fun [tail] foldChain<T, U>(c: Chain<T>, acc: U, f: (:U, :T): U): U
  ret match(c)
    (nil: ChainEnd) => acc
    (l: ChainLink)  => foldChain(l.next, f(acc, l.value), f)

# The vehicle: a generic function whose body holds a generic lambda.
fun addAll<T>(a: Chain<T>, b: Chain<T>): Chain<T>
  ret foldChain<T, Chain<T> >(b, a, (acc: Chain<T>, x: T) => ChainLink<T>(x, acc))

fun countA(c: Chain<A2>): Int
  ret walkA(c, 0)

fun [tail] walkA(c: Chain<A2>, n: Int): Int
  ret match(c)
    (nil: ChainEnd) => n
    (x: ChainLink)  => walkA(x.next, n + 1)

fun countB(c: Chain<B2>): Int
  ret walkB(c, 0)

fun [tail] walkB(c: Chain<B2>, n: Int): Int
  ret match(c)
    (nil: ChainEnd) => n
    (x: ChainLink)  => walkB(x.next, n + 1)

# The first link is known only at run time: from constants alone, literal
# discovery would run addAll itself and leave no lambda to lift.
fun main(): Int
  let n = sizeAtLeast(args(), 2)
  let a = addAll(ChainLink<A2>(A2(n ? "p" : "r"), ChainEnd<A2>()), ChainLink<A2>(A2("q"), ChainEnd<A2>()))
  let b = addAll(ChainLink<B2>(B2(n ? 1i32 : 3i32), ChainEnd<B2>()), ChainLink<B2>(B2(2i32), ChainEnd<B2>()))
  print(String(countA(a)) + "|" + String(countB(b)) + "\\n")
  ret 0
"""


class TestGenericLambdaMonomorphisation(TestCase):
    def test_each_instantiation_gets_its_own_lambda_class(self):
        """The direct check: two instantiations of a generic function holding a
        lambda must lift TWO lambda classes, not one."""
        code = compile_c(_TWO_INSTANTIATIONS, "t.yafl", optimization_level=1)
        self.assertTrue(code)
        classes = set(re.findall(r"_lambdas__lambda_[A-Za-z0-9_]+", code))
        self.assertGreaterEqual(
            len(classes), 2,
            f"addAll<A2> and addAll<B2> collapsed onto {len(classes)} lambda "
            f"class(es): {sorted(classes)}")
