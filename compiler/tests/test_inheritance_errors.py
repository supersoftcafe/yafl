"""The errors for what a class or interface may not inherit from, in the same
words by both compilers, at the parent as it is written.

One that inherits from itself, directly or through others, is an error at each
parent that leads back to it. Every walk over a class's parents used to follow
such a cycle for ever: a lookup of one of its members crashed both compilers, a
generic cycle whose type arguments grow never converged, and a cycle nothing
used was accepted.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_errors


_MAIN = """
fun main(): System::Int
  ret 0
"""


class TestCircularInheritance(TestCase):
    def assertCircular(self, expected: list[str], source: "str | list[tuple[str, str]]") -> None:
        """The errors that say so, whatever else the compiler says of the code
        that uses the cycle."""
        printed = compile_errors(source).splitlines()
        self.assertEqual(expected, [line for line in printed if "Circular inheritance" in line], printed)

    def test_an_interface_that_inherits_from_itself(self):
        self.assertEqual("test.yafl[3:19] - Circular inheritance: `Alpha` : `Alpha`\n", compile_errors("""\
import System

interface Alpha : Alpha
  fun alpha(): System::Int
""" + _MAIN))

    def test_a_cycle_nothing_uses(self):
        self.assertEqual("test.yafl[3:19] - Circular inheritance: `Alpha` : `Beta` : `Alpha`\n"
                         "test.yafl[6:18] - Circular inheritance: `Beta` : `Alpha` : `Beta`\n", compile_errors("""\
import System

interface Alpha : Beta
  fun alpha(): System::Int

interface Beta : Alpha
  fun beta(): System::Int
""" + _MAIN))

    def test_a_cycle_a_class_implements(self):
        # The class is not on the cycle: the error is the interfaces' alone.
        self.assertCircular(["test.yafl[3:19] - Circular inheritance: `Alpha` : `Beta` : `Gamma` : `Alpha`",
                             "test.yafl[6:18] - Circular inheritance: `Beta` : `Gamma` : `Alpha` : `Beta`",
                             "test.yafl[9:19] - Circular inheritance: `Gamma` : `Alpha` : `Beta` : `Gamma`"], """\
import System

interface Alpha : Beta
  fun alpha(): System::Int

interface Beta : Gamma
  fun beta(): System::Int

interface Gamma : Alpha
  fun gamma(): System::Int

class All() : Alpha
  fun alpha(): System::Int => 1
  fun beta(): System::Int => 2
  fun gamma(): System::Int => 3

fun main(): System::Int
  let value: Beta = All()
  ret value.beta()
""")

    def test_a_cycle_whose_type_arguments_grow(self):
        self.assertEqual("test.yafl[4:22] - Circular inheritance: `Alpha` : `Beta` : `Alpha`\n"
                         "test.yafl[7:21] - Circular inheritance: `Beta` : `Alpha` : `Beta`\n", compile_errors("""\
import System
import System::Containers

interface Alpha<T> : Beta<List<T>>
  fun alpha(value: T): System::Int

interface Beta<T> : Alpha<T>
  fun beta(value: T): System::Int
""" + _MAIN))

    def test_two_classes(self):
        self.assertCircular(["test.yafl[3:15] - Circular inheritance: `One` : `Two` : `One`",
                             "test.yafl[6:15] - Circular inheritance: `Two` : `One` : `Two`"], """\
import System

class One() : Two
  fun one(): System::Int => 1

class Two() : One
  fun two(): System::Int => 2

fun main(): System::Int
  ret One().one()
""")

    def test_a_cycle_across_files(self):
        self.assertCircular(["alpha.yafl[5:19] - Circular inheritance: `Alpha` : `Beta` : `Alpha`",
                             "beta.yafl[5:18] - Circular inheritance: `Beta` : `Alpha` : `Beta`"],
                            [("alpha.yafl", """\
namespace First
import System
import Second

interface Alpha : Beta
  fun alpha(): System::Int

fun main(): System::Int
  ret 0
"""), ("beta.yafl", """\
namespace Second
import System
import First

interface Beta : Alpha
  fun beta(): System::Int

class Both() : Beta
  fun alpha(): System::Int => 1
  fun beta(): System::Int => alpha() + 1
""")])


class TestParentThatIsNoClass(TestCase):
    def test_a_type_with_no_name(self):
        self.assertEqual("test.yafl[3:20] - Class cannot inherit from this type\n", compile_errors("""\
import System

interface Alpha : (:System::Int, :System::Int)
  fun alpha(): System::Int
""" + _MAIN))

    def test_an_unknown_name(self):
        self.assertEqual("test.yafl[3:19] - Could not find class named \"Missing\"\n", compile_errors("""\
import System

interface Alpha : Missing
  fun alpha(): System::Int
""" + _MAIN))

    def test_a_name_that_is_not_a_class(self):
        self.assertEqual("test.yafl[6:19] - Found non-class named \"Colour\"\n", compile_errors("""\
import System

enum Colour
  enum Red()

interface Alpha : Colour
  fun alpha(): System::Int
""" + _MAIN))
