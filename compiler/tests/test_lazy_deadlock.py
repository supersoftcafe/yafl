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
import signal
import subprocess
import time

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_to_binary, _RUN_ENV

_DEADLINE = 20   # seconds; an abort takes well under one


# The initialiser forces the value again, on the stack it is running on.
_SAME_STACK = """\
namespace P1
import System

fun live(limit: Int): Int
  let [lazy] a: Int = limit > 0 ? a + 1 : 0
  ret a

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
  let [lazy] a: Int = stat(".") is FileInfo ? (limit > 0 ? a + 1 : 0) : 0
  ret a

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

# A program that waits for ever on input that never comes, and is not
# deadlocked: SIGTERM must end it as it ends any process.
_WAITS_FOR_INPUT = """\
namespace P5
import System
import System::IO

fun main(): Int
  ret readLine(stdin()).v is String ? 0 : 1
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
        self._aborts_naming(_SAME_STACK, "a")

    def test_the_same_after_the_initialiser_has_suspended(self):
        self._aborts_naming(_AFTER_SUSPENSION, "a")

    def test_a_cycle_through_another_function(self):
        self._aborts_naming(_THROUGH_A_FUNCTION, "P3::first")

    def test_two_values_that_need_each_other(self):
        self._aborts_naming(_TWO_VALUES, "P4::left", "P4::right")

    def test_sigterm_ends_a_program_that_waits(self):
        binary = compile_to_binary(_WAITS_FOR_INPUT)
        try:
            with subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=_RUN_ENV) as process:
                time.sleep(1)   # not for correctness: it only lets main reach its read
                process.terminate()
                try:
                    process.wait(timeout=_DEADLINE)
                except subprocess.TimeoutExpired:
                    process.kill()
                    self.fail("SIGTERM did not end the program")
                self.assertEqual(-signal.SIGTERM, process.returncode)
        finally:
            os.unlink(binary)
