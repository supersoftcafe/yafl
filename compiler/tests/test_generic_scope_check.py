"""Inside `fun f<U>`, `U` is a type of its own: only a `U` fits it, and it fits
only a `U`. The checker took it for a generic still to be settled, which might
fit anything, so a wrong argument reached clang as invalid C, or ran and gave
wrong answers (#85). What must still be accepted is in
yafl_tests/generic_scope.yafl."""
from __future__ import annotations

import re

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_errors


# One program, so one compile. Each line marked `# wrong:` is reported, with
# that text, and no other line is.
_PROGRAM = """\
namespace Main
import System
import System::Containers

class [final] Box<T>(v: T)

fun put<T>(box: Box<T>, value: T): Box<T>
  ret Box<T>(value)

fun same<T>(value: T): T
  ret value

fun concreteForGeneric<U>(a: Int, u: U): U
  ret same<U>(a) # wrong: does not accept arguments

fun boxForGeneric<U>(a: Box<U>): Box<U>
  ret put<U>(a, a) # wrong: does not accept arguments

fun listForGeneric<U>(a: List<U>, b: List<U>): List<U>
  ret append<U>(a, b) # wrong: accept

fun genericForConcrete<U>(a: U): Int
  ret same<Int>(a) # wrong: does not accept arguments

fun boxOfGenericForBoxOfConcrete<U>(a: Box<U>): Box<Int>
  ret put<Int>(a, 1) # wrong: does not accept arguments

fun anotherGeneric<A, B>(a: A, b: B): A
  ret same<A>(b) # wrong: does not accept arguments

fun sameNameAsTheCallee<T>(a: Box<T>): Box<T>
  ret put<T>(a, a) # wrong: does not accept arguments

fun inLambda<U>(boxes: List<Box<U>>): List<Box<U>>
  ret map(boxes, (box: Box<U>) => put<U>(box, box)) # wrong: does not accept arguments

fun inNestedFunction<U>(a: Box<U>): Box<U>
  fun inner(box: Box<U>): Box<U>
    ret put<U>(box, box) # wrong: does not accept arguments

  ret inner(a)

class [final] Holder<T>(box: Box<T>)
  fun inMethod(): Box<T>
    ret put<T>(box, box) # wrong: does not accept arguments

fun returnsConcrete<U>(u: U): U
  ret 1 # wrong: Incorrect

fun returnsBox<U>(a: Box<U>): U
  ret a # wrong: Incorrect

fun returnsBoxEarly<U>(a: Box<U>, early: Bool): U
  if early
    ret a # wrong: Incorrect
  ret a.v

fun letConcrete<U>(u: U): U
  let v: U = 1 # wrong: Incorrect type
  ret v

fun letBox<U>(a: Box<U>): U
  let v: U = a # wrong: Incorrect type
  ret v

class [mutable] Slot<T>(held: T, link: Slot<T>|None)

fun fieldTakesBox<U>(slot: Slot<U>, a: Box<U>): Int
  slot.held := a # wrong: Incorrect type assigned to the field
  ret 0

fun fieldTakesAnotherGeneric<A, B>(slot: Slot<A>, link: Slot<B>): Int
  slot.link := link # wrong: Incorrect type assigned to the field
  ret 0

fun fieldFilledWithAnotherGeneric<A, B>(slot: Slot<A>, link: Slot<B>): Slot<A>|None
  ret __builtin_pin_set__(slot, slot.link, link) # wrong: Incorrect type assigned to the field

class [final, mutable] Row<T>(size: Int32, items: T[size])
  fun elementTakesConcrete(): Int
    this.items(0i32) := 1 # wrong: Incorrect type assigned to the element
    ret 0

fun elementOfConcreteTakesText(row: Row<Int>): Int
  row.items(0i32) := "text" # wrong: Incorrect type assigned to the element
  ret 0

fun elementOfGenericTakesConcrete<U>(row: Row<U>): Int
  row.items(0i32) := 1 # wrong: Incorrect type assigned to the element
  ret 0

fun elementTakesAnotherGeneric<A, B>(row: Row<A>, value: B): Int
  row.items(0i32) := value # wrong: Incorrect type assigned to the element
  ret 0

fun main(): Int
  ret 0
"""


class TestGenericScopeCheck(TestCase):
    def test_wrong_types_against_a_generic_in_scope(self):
        expected = {number: line.split("# wrong: ")[1]
                    for number, line in enumerate(_PROGRAM.splitlines(), 1) if "# wrong: " in line}
        errors = compile_errors(_PROGRAM)
        reported = {int(line): message
                    for line, message in re.findall(r"(?m)^test\.yafl\[(\d+):\d+\] - (.*)$", errors)}
        self.assertEqual(expected.keys(), reported.keys(), errors)
        for number, message in expected.items():
            self.assertIn(message, reported[number])
