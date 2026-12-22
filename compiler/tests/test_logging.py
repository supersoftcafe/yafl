"""System::Log's spans: `timed` ends its span when the work it times is done,
and every span is logged, up to the 256 the runtime keeps open at once. The
order of the lines shows it, never a duration. Python only: logging is switched
on, and its file named, by environment variables."""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_to_binary

# Two FIFOs, given as arguments. A read of one ends only when its writer has
# opened and closed it, so each timed read suspends, and cannot end early.
_SUSPENDS = """\
namespace Main
import System
import System::Containers
import System::IO
import System::Log

fun received(path: String): Int
  ret match(withFile<String>(open_read(path), readAll))
    (text: String) => length(text)
    (:IOError) => -1

fun sent(path: String): Int
  ret match(withFile<Int>(open_write(path, true), (io: IO) => writeAll(io, "hello")))
    (count: Int) => count
    (:IOError) => -1

fun [future] sentLater(path: String): Int
  ret sent(path)

fun [impure] receivedAndLogged(path: String): None
  log(logInfo, "test", "received {1}", received(path))
  ret None

# Both timed calls are in flight at once: the read waits for the write.
fun [impure] twoAtOnce(path: String): Int
  let read = timed("test", "read", () => received(path))
  log(logInfo, "test", "writer opens")
  let written = timed("test", "write", () => sent(path))
  ret read + written

fun [impure] withNoResult(path: String): Int
  let written = sentLater(path)
  timed("test", "no result", () => receivedAndLogged(path))
  ret written

fun main(): Int
  let paths = args()
  ret twoAtOnce(head(paths) ?? "") + withNoResult(head(dropOne(paths)) ?? "")
"""

_MANY = """\
namespace Main
import System
import System::Log

fun [tail, impure] spans(left: Int): Int
  if left == 0
    ret 0
  ret spans(timed("test", $"span {left}", () => left) - 1)

fun main(): Int
  ret spans(300)
"""

# Every span but the last is open inside the one before it.
_NESTED = """\
namespace Main
import System
import System::Log

fun [impure] nested(left: Int): Int
  ret left == 0 ? 0 : timed("test", $"span {left}", () => nested(left - 1))

fun main(): Int
  let inside = nested(300)
  ret timed("test", "after", () => inside)
"""


class TestTimed(TestCase):
    def _run(self, source: str, level: int, fifos: int = 0, logging: bool = True,
             compiler_args: tuple[str, ...] = ()) -> tuple[int, list[str], str]:
        """The program's exit code, what it logs and its stderr. Each line of
        the log is without its time and thread, and a span's without its
        duration: `SPAN read`, `INFO writer opens`."""
        with tempfile.TemporaryDirectory() as folder:
            paths = [os.path.join(folder, f"fifo{index}") for index in range(fifos)]
            for path in paths:
                os.mkfifo(path)
            log = Path(folder) / "log"
            environment = {name: value for name, value in os.environ.items() if not name.startswith("YAFL_LOG")}
            if logging:
                environment |= {"YAFL_LOG": "20", "YAFL_LOG_FILE": str(log)}
            binary = compile_to_binary(source, optimization_level=level, args=compiler_args)
            try:
                run = subprocess.run([binary, *paths], env=environment, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=30)
            finally:
                os.unlink(binary)
            lines = [line.split(None, 4) for line in log.read_text().splitlines()] if log.exists() else []
        logged = [f"{kind} {text.rsplit(' ', 1)[0] if kind == 'SPAN' else text}" for _, kind, _, _, text in lines]
        return run.returncode, logged, run.stderr

    def test_a_span_ends_when_the_work_does(self):
        # With the IR inliner taking anything small as well: neither the end of
        # the span nor the two calls at once may depend on `timed`'s size.
        for level, compiler_args in ((0, ()), (3, ()), (3, ("--inline-threshold", "50"))):
            with self.subTest(level=level, compiler_args=compiler_args):
                exit_code, logged, _ = self._run(_SUSPENDS, level, fifos=2, compiler_args=compiler_args)
                self.assertEqual(15, exit_code)
                self.assertCountEqual(["INFO writer opens", "SPAN read", "SPAN write", "INFO received 5",
                                       "SPAN no result"], logged)
                self.assertLess(logged.index("INFO writer opens"), logged.index("SPAN read"), logged)
                self.assertLess(logged.index("INFO received 5"), logged.index("SPAN no result"), logged)

    def test_every_span_is_logged(self):
        # More than the runtime can keep open at once: a span's place is free
        # again once it has ended.
        exit_code, logged, errors = self._run(_MANY, 3)
        self.assertEqual(0, exit_code)
        self.assertEqual([f"SPAN span {left}" for left in range(300, 0, -1)], logged)
        self.assertNotIn("not logged", errors)

    def test_spans_beyond_the_limit_are_dropped_and_said_so_once(self):
        # The 256 opened first are kept, the innermost ending first; once they
        # have ended there is room again.
        exit_code, logged, errors = self._run(_NESTED, 3)
        self.assertEqual(0, exit_code)
        self.assertEqual([f"SPAN span {left}" for left in range(45, 301)] + ["SPAN after"], logged)
        self.assertEqual(1, errors.count("more than 256 spans open at once"), errors)

    def test_nothing_is_said_with_logging_off(self):
        self.assertEqual((0, [], ""), self._run(_NESTED, 3, logging=False))
