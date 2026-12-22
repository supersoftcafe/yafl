"""System::Log's spans: `timed` ends its span when the work it times is done,
and every span is logged. The order of the lines shows it, never a duration.
Python only: logging is switched on, and its file named, by environment
variables."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_and_run_stdlib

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


class TestTimed(TestCase):
    def _logged(self, source: str, expected_exit: int, level: int, fifos: int = 0) -> list[str]:
        """What the program logs, each line without its time and thread, and a
        span's without its duration: `SPAN read`, `INFO writer opens`."""
        with tempfile.TemporaryDirectory() as folder:
            paths = [os.path.join(folder, f"fifo{index}") for index in range(fifos)]
            for path in paths:
                os.mkfifo(path)
            log = Path(folder) / "log"
            exit_code = compile_and_run_stdlib(source, args=paths, optimization_level=level, timeout=30,
                                               env={"YAFL_LOG": "20", "YAFL_LOG_FILE": str(log)})
            self.assertEqual(expected_exit, exit_code)
            lines = [line.split(None, 4) for line in log.read_text().splitlines()]
        return [f"{kind} {text.rsplit(' ', 1)[0] if kind == 'SPAN' else text}" for _, kind, _, _, text in lines]

    def test_a_span_ends_when_the_work_does(self):
        for level in (0, 3):
            with self.subTest(level=level):
                logged = self._logged(_SUSPENDS, 15, level, fifos=2)
                self.assertCountEqual(["INFO writer opens", "SPAN read", "SPAN write", "INFO received 5",
                                       "SPAN no result"], logged)
                self.assertLess(logged.index("INFO writer opens"), logged.index("SPAN read"), logged)
                self.assertLess(logged.index("INFO received 5"), logged.index("SPAN no result"), logged)

    def test_every_span_is_logged(self):
        # More than the runtime can keep open at once: a span's place is free
        # again once it has ended.
        self.assertEqual([f"SPAN span {left}" for left in range(300, 0, -1)], self._logged(_MANY, 0, 3))
