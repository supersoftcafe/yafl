"""A `[lazy]` value forced while it is being initialised (#199).

The initialiser waits for a value only it can produce, so the process used to
hang, and ignored SIGTERM. The runtime now finds the cycle when a worker goes
idle (yafllib lazy.c) and aborts, naming it. These tests run whole programs, so
they need a process of their own and a deadline: a hang is the failure they
exist to catch. A lazy value that is only waited on, however long, must not be
reported.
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

# Many tasks wait on one slow initialiser: waiting is not a cycle.
_ONLY_WAITING = """\
namespace P4
import System
import System::Containers
import System::IO

let [lazy] shared: Int = stat(".") is FileInfo ? 1 : 0

fun use(n: Int): Int
  ret shared + n

fun main(): Int
  ret fold(powerMap(listOf(1, 2, 3, 4, 5, 6, 7, 8), use), 0, (total, each) => total + each)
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

    def _aborts_naming_the_cycle(self, source: str) -> None:
        run = self._run(source)
        self.assertGreater(run.returncode, 0, run.stderr)
        self.assertIn("deadlock", run.stderr)

    def test_a_lazy_value_forced_inside_its_own_initialiser(self):
        self._aborts_naming_the_cycle(_SAME_STACK)

    def test_the_same_after_the_initialiser_has_suspended(self):
        self._aborts_naming_the_cycle(_AFTER_SUSPENSION)

    def test_a_cycle_through_another_function(self):
        self._aborts_naming_the_cycle(_THROUGH_A_FUNCTION)

    def test_waiting_for_a_slow_initialiser_is_not_a_cycle(self):
        run = self._run(_ONLY_WAITING)
        self.assertEqual(8 + 36, run.returncode, run.stderr)
        self.assertNotIn("deadlock", run.stderr)
