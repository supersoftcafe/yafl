"""The names the compiler makes for what it generates — inlined locals, static
objects, literal globals — depend only on where they come from or what they
are, never on how many were made before them (#246). A function's C is then
the same whatever the rest of the program makes, which is what lets the passes
that make these names work on functions in any order, in parallel.

This is a test of the emitted C's shape: the same function, `subject`, is
compiled beside a `noise` function that makes nothing, and beside one that
inlines, promotes statics and computes literals of its own, ahead of it."""
import re
import unittest

from tests.testutil import compile_c


_SUBJECT = """namespace Subject

import System
import System::Containers

fun twice(value: Int): Int
  ret value * 2

fun [inline(never)] subject(words: List<String>): Int
  let label = "subject " + String(twice(1234567))
  let numbers = append(listOf(1, 2, 3), twice(fold(words, length(label), (count: Int, word: String) => count + length(word))))
  ret fold(numbers, 98765432109876543210987654321, (sum: Int, number: Int) => sum + number)
"""

# Makes no names: no inlines, no statics, no computed literals but its own
# small one. It holds the same string literal as the busy noise, so the
# program's strings are the same either way.
_QUIET_NOISE = """namespace Noise

import System
import System::Containers

fun [foreign("sys_argc"), sync] argumentCount(): Int

fun [inline(never)] noise(): Int
  ret argumentCount() + length("noise ")
"""

# Ahead of `subject`, inlines `thrice` and a lambda, promotes a list to
# statics and computes literals (the label, and its length): every counter
# the names once came from moves on before `subject` is reached. Undoing the
# naming of any one kind alone fails the test. Its values differ from
# `subject`'s, so no literal is shared between the two.
_BUSY_NOISE = """namespace Noise

import System
import System::Containers

fun [foreign("sys_argc"), sync] argumentCount(): Int

fun thrice(value: Int): Int
  ret value * 3

fun [inline(never)] noise(): Int
  let label = "noise " + String(thrice(14))
  let numbers = append(listOf(7, 8, 9), thrice(length(label) + argumentCount()))
  ret fold(numbers, 12345678901234567890123456789, (total: Int, item: Int) => total + item * 2)
"""

_MAIN = """namespace Main

import System

fun main(): Int
  ret Subject::subject(args()) + Noise::noise()
"""


def _subject_c(noise: str) -> str:
    """The C function `subject` compiles to at -O2, with `noise` ahead of it."""
    program = compile_c([("noise.yafl", noise), ("subject.yafl", _SUBJECT), ("main.yafl", _MAIN)],
                        optimization_level=2)
    found = re.search(r"\nobject_t\* Subject__subject_\w+\(object_t\* this[^)]*\)\n\{.*?\n\}\n", program, re.S)
    assert found, "subject's C function is missing"
    return found.group(0)


class Test(unittest.TestCase):
    def test_names_do_not_depend_on_other_functions(self):
        self.assertEqual(_subject_c(_QUIET_NOISE), _subject_c(_BUSY_NOISE))

    def test_subject_makes_every_kind_of_name(self):
        # The comparison above means something only if `subject` has names
        # of each kind for the noise to move.
        subject = _subject_c(_QUIET_NOISE)
        self.assertRegex(subject, r"_inl\d+", "an inlined local")
        self.assertRegex(subject, r"_si_\w+", "a promoted static")
        self.assertRegex(subject, r"_literal_\w+", "a computed literal")


if __name__ == '__main__':
    unittest.main()
