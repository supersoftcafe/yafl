"""The stub launch (lowering/async_lower.py): a large function that may suspend
inside a loop gets no hot path of its own. A small launcher makes its frame at
once, saves the parameters, and runs the state machine from its entry case on
the caller's stack.

Large is some 256 ops, more than any other test has in one function, so the
program is generated.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_and_run_stdlib_capture, compile_c

_YAFLLIB_DIR = Path(__file__).parent.parent.parent / "yafllib"

_STEPS = 60
_TURNS = 5


def _program(leaf: str) -> str:
    """A loop whose every turn calls `leaf` _STEPS times, each on the result of
    the one before."""
    steps = "".join(f"  let step{number} = {leaf}(step{number - 1} * {number + 2} % 1009)\n"
                    for number in range(1, _STEPS + 1))
    return f"""\
namespace Main
import System

fun [future] later(value: Int): Int
  ret value + 1

fun [inline(never)] atOnce(value: Int): Int
  ret value < 0 ? later(value) : value + 1

fun [tail] turns(turn: Int, step0: Int): Int
  if turn == 0
    ret step0

{steps}  ret turns(turn - 1, step{_STEPS})

fun main(): Int
  println(String(turns({_TURNS}, 1)))
  ret 0
"""


def _answer() -> int:
    value = 1
    for _ in range(_TURNS):
        for number in range(1, _STEPS + 1):
            value = value * (number + 2) % 1009 + 1
    return value


class TestStubLaunch(TestCase):
    def test_a_large_looping_function_gets_a_stub_that_compiles_cleanly(self):
        """The launcher declares all that it uses: it once stored to a local it
        did not declare."""
        c_code = compile_c(_program("later"), optimization_level=3)
        launcher = re.search(r"^\S[^\n;]*\bMain__turns_\w{6}\([^\n;]*\)\n\{\n(.*?)^\}", c_code, re.MULTILINE | re.DOTALL)
        self.assertIsNotNone(launcher, c_code[:2000])
        self.assertRegex(launcher.group(1), r"Main__turns_\w{6}_async\)\(_sv_state, ", launcher.group(1)[:2000])

        result = subprocess.run(
            ["clang", "-std=c11", "-Wall", "-Wextra", "-Werror",
             "-x", "c", "-", "-O0", "-fsyntax-only", "-I", str(_YAFLLIB_DIR)],
            input=c_code, text=True, capture_output=True, timeout=60)
        self.assertEqual("", result.stderr)

    def test_it_runs_to_the_end_on_the_callers_stack(self):
        """`atOnce` might suspend and never does, so neither does the machine."""
        code, printed = compile_and_run_stdlib_capture(_program("atOnce"), optimization_level=3)
        self.assertEqual((0, f"{_answer()}\n"), (code, printed))

    def test_it_suspends_at_every_step(self):
        for workers in ("1", "4"):
            code, printed = compile_and_run_stdlib_capture(_program("later"), optimization_level=3,
                                                           env={"YAFL_THREADS": workers})
            self.assertEqual((0, f"{_answer()}\n"), (code, printed), f"{workers} workers")
