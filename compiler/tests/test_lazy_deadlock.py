"""A `[lazy]` value forced while it is being initialised (#199).

The initialiser waits for a value only it can produce, so the process used to
hang. The runtime now finds the cycle when a worker goes idle (yafllib lazy.c)
and exits with status 1, naming the values. These tests check an exit status
and stderr, so they run whole programs, each with a deadline: a hang is the
failure they exist to catch. That a value only waited on is not reported is
a `[test]` (compiler/yafl_tests/lazy_waits.yafl) and the runtime's own test
(yafllib/tests/test_lazy_deadlock.c).
"""
from __future__ import annotations

import os
import subprocess

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_to_binary, _RUN_ENV

_DEADLINE = 20   # seconds; an abort takes well under one


# The initialiser forces the value again, on the stack it is running on.
_SAME_STACK = """\
namespace P1
import System

fun live(limit: Int): Int
  let [lazy] total: Int = limit > 0 ? total + 1 : 0
  ret total

fun main(): Int
  ret live(2)
"""

# The same, after the initialiser has suspended: the force that closes the
# cycle runs in a continuation, on whichever worker the IO completed on.
_AFTER_SUSPENSION = """\
namespace P2
import System
import System::IO

fun live(limit: Int): Int
  let [lazy] total: Int = stat(".") is FileInfo ? (limit > 0 ? total + 1 : 0) : 0
  ret total

fun main(): Int
  ret live(2)
"""

# Two globals, one through a function: the cycle is not visible at either let.
_THROUGH_A_FUNCTION = """\
namespace P3
import System
import System::Containers

let [lazy] first: Int = sizeAtMost(args(), 4) ? second() + 1 : 0

fun second(): Int
  ret first + 1

fun main(): Int
  ret first
"""

# Two values, each needed by the other's initialiser.
_TWO_VALUES = """\
namespace P4
import System
import System::Containers

let [lazy] left: Int = sizeAtMost(args(), 4) ? right + 1 : 0
let [lazy] right: Int = left + 1

fun main(): Int
  ret left
"""

class TestLazyDeadlock(TestCase):

    def _run(self, source: str) -> subprocess.CompletedProcess:
        binary = compile_to_binary(source)
        try:
            return subprocess.run([binary], capture_output=True, text=True, timeout=_DEADLINE,
                                  env=_RUN_ENV, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            self.fail(f"the program hung for {_DEADLINE}s: a lazy value's cycle was not found")
        finally:
            os.unlink(binary)

    def _aborts_naming(self, source: str, *values: str) -> None:
        run = self._run(source)
        self.assertEqual(1, run.returncode, run.stderr)
        self.assertIn("yafl: deadlock:", run.stderr)
        for value in values:
            self.assertIn(f"  {value} (test.yafl:", run.stderr)

    def test_a_lazy_value_forced_inside_its_own_initialiser(self):
        self._aborts_naming(_SAME_STACK, "total")

    def test_the_same_after_the_initialiser_has_suspended(self):
        self._aborts_naming(_AFTER_SUSPENSION, "total")

    def test_a_cycle_through_another_function(self):
        self._aborts_naming(_THROUGH_A_FUNCTION, "P3::first")

    def test_two_values_that_need_each_other(self):
        self._aborts_naming(_TWO_VALUES, "P4::left", "P4::right")
