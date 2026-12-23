"""What a class or interface inherits from: the errors, in the same words by
both compilers and at the parent as it is written, and what the names an
interface wrote mean away from its own file.

One that inherits from itself, directly or through others, is an error at each
parent that leads back to it. Member lookup and compile used to follow such a
cycle for ever: a lookup of one of its members crashed both compilers, a
generic cycle whose type arguments grow never converged, and a cycle nothing
used was accepted.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_and_run_stdlib, compile_errors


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

    def test_a_cycle_a_where_clause_names(self):
        # The cycle is all that is wrong: `+`, `double` and the type of `count`
        # do not wait for a parent that will never be one.
        self.assertEqual("test.yafl[3:22] - Circular inheritance: `Alpha` : `Beta` : `Alpha`\n"
                         "test.yafl[6:21] - Circular inheritance: `Beta` : `Alpha` : `Beta`\n", compile_errors("""\
import System

interface Alpha<T> : Beta<T>
  fun alpha(value: T): System::Int

interface Beta<T> : Alpha<T>
  fun beta(value: T): System::Int

fun double(value: System::Int): System::Int => value * 2

fun counted<T>(value: T, count): System::Int where Alpha<T>
  ret alpha(value) + double(count)
""" + _MAIN))

    def test_neither_interface_on_a_cycle_inherits_from_the_other(self):
        # Whichever of the two the compiler comes to first.
        for own, other, line in (("Alpha", "beta", "3:22"), ("Beta", "alpha", "6:21")):
            with self.subTest(own):
                printed = compile_errors(f"""\
import System

interface Alpha<T> : Beta<T>
  fun alpha(value: T): System::Int

interface Beta<T> : Alpha<T>
  fun beta(value: T): System::Int

fun use<T>(value: T): System::Int where {own}<T>
  ret {other}(value)
""" + _MAIN)
                self.assertIn(f"test.yafl[10:7] - Failed to resolve {other}\n", printed)
                self.assertIn(f"test.yafl[{line}] - Circular inheritance: ", printed)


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

    def test_a_name_with_two_classes(self):
        self.assertEqual("main.yafl[6:19] - Found too many classes named \"Shape\"\n", compile_errors([
            ("first.yafl", "namespace First\nimport System\ninterface Shape\n  fun first(): Int\n"),
            ("second.yafl", "namespace Second\nimport System\ninterface Shape\n  fun second(): Int\n"),
            ("main.yafl", """\
namespace Main
import System
import First
import Second

interface Round : Shape
  fun round(): Int
""" + _MAIN)]))

    def test_an_unknown_name_is_not_looked_up_from_another_file(self):
        # Model's `Node` is unknown there. Main has one, whose parent is
        # Model's Element: that is no cycle, and Element's own members are
        # still its own.
        self.assertEqual("model.yafl[4:21] - Could not find class named \"Node\"\n", compile_errors([
            ("model.yafl", """\
namespace Model
import System

interface Element : Node
  fun element(): Int
"""), ("main.yafl", """\
namespace Main
import System
import Model

interface Node : Element
  fun twice(): Int
    ret element() + element()

class Leaf() : Node
  fun element(): Int => 20

fun main(): Int
  ret Leaf().twice()
""")]))


class TestGrandparentOfAnotherNamespace(TestCase):
    """Main names Element, whose parent Core::Node it does not import. Until
    Model's own compile has resolved that parent, a name in Main's interface
    waits: it used to settle for the function `node`, or for Main's own Node.

    Not `[test]`s in yafl_tests/, though this is behaviour: there, an
    `instance [ambient]` that another program declares makes every name wait
    for the second pass, and hides it."""
    def assertInherits(self, name: str) -> None:
        self.assertEqual(21, compile_and_run_stdlib(f"""\
namespace Core
import System

interface Node
  fun node(): Int



namespace Model
import System
import Core

interface Element : Node
  fun element(): Int



namespace Main
import System
import Model

interface {name} : Element
  fun both(): Int
    ret node() + element()

fun node(): Int => 1000

class Leaf() : {name}
  fun node(): Int => 1
  fun element(): Int => 20

fun main(): Int
  ret Leaf().both()
"""))

    def test_its_member_hides_a_function(self):
        self.assertInherits("Both")

    def test_an_interface_with_its_name_is_not_it(self):
        self.assertInherits("Node")

    def test_its_overload_is_a_candidate(self):
        # Read off a value: Element's `size` is no sole candidate while Node's
        # is not known. It used to be chosen, and the call then rejected.
        self.assertEqual(21, compile_and_run_stdlib("""\
namespace Core
import System

interface Node
  fun size(): Int
    ret 21



namespace Model
import System
import Core

interface Element : Node
  fun size(scale: Int): Int
    ret scale * 1000



namespace Main
import System
import Model

class Leaf() : Element

fun main(): Int
  ret Leaf().size()
"""))
