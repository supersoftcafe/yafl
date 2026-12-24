"""How a function suspends (lowering/async_lower.py), as the C shows it: what is
in the way of a call that does not suspend, what goes into a frame, when the
work a call waits for is announced, and when a frame may be used again.

That suspended functions come back right is checked by running them, here and
all through compiler/yafl_tests.
"""
from __future__ import annotations

import re

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c

_SRC = """\
namespace Main
import System

fun [future] later(x: Int): Int
  ret x + 1

fun [inline(never)] single(x: Int): Int
  ret later(x) * 31

fun [inline(never)] double(x: Int): Int
  let a = later(x)
  let b = later(x + 1)
  ret a + b

fun [inline(never)] either(x: Int): Int
  let a = x > 3 ? later(x) : later(x + 7)
  ret a + 1

fun [inline(never)] again(x: Int): Int
  let a = later(x)
  let b = later(a * 2)
  ret a + b

fun main(): Int
  ret single(1) + double(1) + either(1) + again(1) - 93
"""

_emitted: list[str] = []


def _functions() -> dict[str, str]:
    """name -> C body of every function of the program; the hash that makes a
    name unique is left out."""
    if not _emitted:
        _emitted.append(compile_c(_SRC, optimization_level=2))
    found = re.finditer(r"^\S[^\n;]*\bMain__([A-Za-z]+)_\w{6}((?:_\w+)?)\([^\n;]*\)\n\{\n(.*?)^\}", _emitted[0],
                        re.MULTILINE | re.DOTALL)
    return {m.group(1) + m.group(2): m.group(3) for m in found}


class TestTheFastPath(TestCase):
    def test_wanting_a_result_is_one_test(self):
        """A call that does not suspend goes straight down: before the return
        there is one test for each result wanted, and nothing about frames."""
        body = _functions()["double"]
        way_down = body[:body.index("return ")]
        self.assertEqual(2, way_down.count("UNLIKELY(PTR_IS_TASK("), body)
        for word in ("frame_new", "task_suspend", "TASK_RUNNING", "task_release"):
            self.assertNotIn(word, way_down, body)

    def test_the_way_out_is_a_function_of_its_own(self):
        """So that the hot path has nothing to keep for it."""
        functions = _functions()
        self.assertNotIn("frame_new", functions["single"])
        self.assertIn("frame_new", functions["single_suspend_1"])
        self.assertIn("task_suspend(_task, ", functions["single_suspend_1"])


class TestFrames(TestCase):
    def test_a_constant_is_not_saved(self):
        """`31` is loaded before the call's result is wanted, but the frame has
        no place for it: it is loaded again."""
        self.assertNotIn("->array", _functions()["single_suspend_1"])

    def test_a_result_wanted_twice_is_released_once(self):
        """`a` is awaited for `later(a * 2)` and again for the sum, and its frame
        must last until then."""
        body = _functions()["again"]
        released = re.findall(r"task_release\(TASK_PENDING_OF\((\w+)\)\)", body)
        self.assertEqual(len(set(released)), len(released), body)
        self.assertEqual(2, len(released), body)
        first = body.index("task_release(")
        self.assertGreater(body.count("TASK_RUNNING(", 0, first), 1, body)


class TestAnnouncing(TestCase):
    def test_a_call_that_other_work_follows_is_announced(self):
        """`later(x)` is announced before `later(x + 1)` is called, so that
        another worker can have it; nothing follows the second."""
        body = _functions()["double"]
        self.assertEqual(1, body.count("TASK_ANNOUNCE("), body)

    def test_a_call_that_is_waited_for_is_not_announced(self):
        self.assertNotIn("TASK_ANNOUNCE(", _functions()["single"])

    def test_a_result_that_only_goes_through_a_join_is_waited_for(self):
        """Whichever of the two it is, the next thing done with it is to await it."""
        self.assertNotIn("TASK_ANNOUNCE(", _functions()["either"])
