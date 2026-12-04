"""`match(a, b)` — the subjects are one value, the tuple `(a, b)`.

An arm's entry list is a pattern over that tuple, the same as a tuple pattern
anywhere: one entry per field, ALL must match, and a failing one falls through
to the next arm. A tuple subject is not checked for coverage: a value no arm
matches stops the program at the match's final abort.

The runtime cases are [test]s in compiler/yafl_tests/multi_subject_match.yafl
and match_patterns.yafl; the errors are checked here.
"""

from tests.testutil import TimedTestCase
from tests.testutil import compile_errors


def _errors(src: str) -> str:
    """Diagnostics only — the same helper test_match_extensions uses."""
    return compile_errors(src)

_SHAPES = """
namespace Main
import System

enum Sh
  enum Bx(bv: System::Int)
  enum Dt()
  enum Tri(tv: System::Int)
"""


class TestMultiSubjectMatch(TimedTestCase):
    def test_more_entries_than_subjects(self):
        # The subject `a` is not a tuple: two entries are fields of the enum
        # `Sh`, which declares none at its root.
        errs = _errors(_SHAPES + """
fun bad(a: Sh): System::Int
  ret match(a)
    (x: Bx, y: Bx) => 1
    ()             => 0

fun main(): System::Int
  ret bad(Dt())
""")
        self.assertIn("more positional entries than the type has fields", errs)

    def test_a_tuple_subject_is_not_checked(self):
        # (Dt, Dt) is uncovered, but a tuple's arms destructure it: coverage
        # is not checked, and the final abort stops a value no arm matches.
        errs = _errors(_SHAPES + """
fun p(a: Sh, b: Sh): System::Int
  ret match(a, b)
    (x: Bx, y: Sh) => 1
    (x: Sh, y: Bx) => 2

fun main(): System::Int
  ret p(Dt(), Dt())
""")
        self.assertNotIn("non-exhaustive", errs)

    def test_an_unresolved_subject_type_is_reported_not_crashed_on(self):
        # #109: a subject whose type names something that does not exist has
        # no repr either; the failed name is the error, not a crash.
        errs = _errors("""
namespace Main
import System

fun f(a: Missing|System::None, b: System::Int|System::None): System::Int
  ret match(a, b)
    (x: System::None, y: System::Int) => y
    ()                                => 0

fun main(): System::Int
  ret f(System::None, 2)
""")
        self.assertIn("Missing", errs)
