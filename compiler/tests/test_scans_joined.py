"""What each file finds on its own joins as the program's (#253): the string
and regex literals, the errors, the constraints with no instance. Every program
here has two files that each hold some."""
from __future__ import annotations

import re

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c, compile_errors

_IMPORTS = "namespace Main\nimport System\n\n"


class TestScansJoined(TestCase):
    def test_a_string_in_two_files_is_one_global(self):
        emitted = compile_c([
            ("a.yafl", _IMPORTS + 'fun main(): Int => length("in both files") + there()\n'),
            ("b.yafl", _IMPORTS + 'fun there(): Int => length("in both files") + length("in one")\n')])
        self.assertEqual(1, len(re.findall(r'^str_t _strings__string_\d+ = .*"in both files"', emitted, re.MULTILINE)))

    def test_an_invalid_regex_in_two_files_is_reported_in_the_first(self):
        errors = compile_errors([
            ("a.yafl", _IMPORTS + 'let here = re"("\n\nfun main(): Int => 0\n'),
            ("b.yafl", _IMPORTS + 'let there = re"("\n')])
        self.assertEqual(["a.yafl"], re.findall(r"^(\w+\.yafl)\[.*invalid regex", errors, re.MULTILINE), errors)

    def test_errors_in_two_files_are_all_reported(self):
        errors = compile_errors([
            ("a.yafl", _IMPORTS + "fun main(): Int => there() + missingHere\n"),
            ("b.yafl", _IMPORTS + "fun there(): Int => missingThere\n")])
        self.assertIn("a.yafl", errors)
        self.assertIn("b.yafl", errors)

    def test_parse_errors_in_two_files_are_all_reported(self):
        errors = compile_errors([
            ("a.yafl", _IMPORTS + "fun main(): Int => (\n"),
            ("b.yafl", _IMPORTS + "fun there(): Int => )\n")])
        self.assertIn("a.yafl", errors)
        self.assertIn("b.yafl", errors)

    def test_a_constraint_with_no_instance_is_reported_once(self):
        # A function has no equality. The pair asks for it in the library's
        # tuples, and the box in this file: one missing instance, one error,
        # at the use in the first file, a library's.
        errors = compile_errors("""\
namespace Main
import System
import System::Containers

class [final] Box<T>(value: T)

instance<T> BasicEquality<Box<T>> where BasicEquality<T>
  fun `==`(left: Box<T>, right: Box<T>): Bool => left.value == right.value
  fun hashOf(value: Box<T>): Int32 => hashOf(value.value)

fun main(): Int
  let step = (x: Int) => x
  let pair = (step, 1)
  let box = Box<(:Int): Int>(step)
  ret (contains(listOf(pair), pair) ? 1 : 0) + (contains(listOf(box), box) ? 1 : 0)
""")
        self.assertEqual(["System/tuples.yafl"], re.findall(r"^(\S+)\[.*no instance of", errors, re.MULTILINE), errors)
