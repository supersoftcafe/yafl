#!/usr/bin/env python3
"""What the async and task framework costs on this machine (#258).

Builds async_bench.yafl, shapes.yafl and task_bench.c against a checkout's own build,
then prints seven tables:

  calls       ordinary async code: calls that suspend and calls that might, loops
              that await, joins, recursive forks, file IO. Nanoseconds each, less
              what the same program costs with nothing in its loop
  recursion   a recursion that forks at every call, by its size: from a few forks
              that all wait at once to far more than ever may. Nanoseconds a call
  forks       how much faster work runs with some of it forked than with none, by
              the size of the work. Below 1.00, forking it was a loss
  shapes      whole programs of many shapes and sizes, in milliseconds. A policy that
              suits most of them may still make one slower
  beside      questions to the file system while another worker computes, as they
              come typically and at worst: a stall shows in the second alone
  runtime     the task API driven from C, with no compiled YAFL in the way: a task,
              a trip through a worker's own queue, a fork, a wake-up
  scheduling  how much of perfect speed a tree of forks reaches. Its leaves sleep,
              and so need no CPU: more workers than cores is fine

With --against, every table has a second column for another checkout, built the
same way: that is how to judge a change. Every figure is the median of --reps
runs, the checkouts taken in turn, so that drift in the machine's load falls on
both alike. Not the fastest: where the workers happen to go differently from run
to run, that is the run in which all went well.

    cmake -B build && cmake --build build && cmake --build build --target yaflc
    bench/tasks/run_tasks.py
    bench/tasks/run_tasks.py --against ../yafl-main --workers 1,2,8 --only calls
"""
from __future__ import annotations

import argparse
import os
import re
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent

DEEP = 1000000
FIB = 29


def calls_of_fib(argument: int) -> int:
    this, following = 0, 1
    for _ in range(argument):
        this, following = following, this + following
    return 2 * following - 1


# async_bench's modes: what one is, the mode, its rounds and `work`, and how many a round has.
CALLS = (
    ("call that cannot suspend", "sync", 400000, 0, 20),
    ("call that could and does not", "hot", 400000, 0, 20),
    ("call that suspends", "suspend", 200000, 0, 20),
    ("turn of a loop that awaits", "loop", 200000, 0, 20),
    ("start 2, use both", "join2", 1000000, 0, 2),
    ("start 8, use all", "join8", 250000, 0, 8),
    ("let [future], read at once", "lazy", 1000000, 0, 1),
    ("fib, both calls [future]", "fib", 1, FIB, calls_of_fib(FIB)),
    ("[future] a million deep", "chain", 1, DEEP, DEEP),
    ("a million deep, forking at each", "comb", 1, DEEP, DEEP),
    ("ask the file system, one by one", "exists", 3000, 0, 20),
    ("ask the file system 8 at once", "exists8", 6000, 0, 8),
)

# fib's argument, and how many times. A policy that suits one size may well be wrong
# for another, so all of them count.
RECURSIONS = ((10, 5000), (15, 400), (20, 60), (25, 20), (29, 5), (33, 1), (35, 1), (37, 1), (39, 1))

# As for the calls, for work with some of it forked and with none.
SHAPES = (("one fork, with as much work beside it", "forkone", "forknone", 2),
          ("eight forks", "spread", "spreadnone", 8))
STEPS = (20, 50, 100, 200, 500, 1000, 3000, 10000, 100000)

# Whole programs: what one is, and shapes.yafl's mode, rounds, size and `work`.
PROGRAMS = (
    ("200 leaves of 0.16 ms, from a range", "range", 1, 200, 100000),
    ("4,000 of 8 us", "range", 1, 4000, 5000),
    ("20,000 of 1.6 us", "range", 1, 20000, 1000),
    ("a million that do nothing", "range", 1, 1000000, 0),
    ("2,000 ranges of 10 leaves", "range", 2000, 10, 1000),
    ("20,000 leaves, one side forked", "halves", 1, 20000, 1000),
    ("an uneven tree", "uneven", 1, 38, 1000),
    ("leaves of anything up to 0.16 ms", "mixed", 1, 2000, 1000),
    ("a loop with one fork ahead of it", "window", 1, 2000, 5000),
    ("nine queens", "queens", 1, 9, 0),
    ("lists built and joined", "lists", 1, 300000, 0),
    ("lists of lists, mapped", "nested", 1, 100, 1000),
    ("a merge sort down to 16", "sort", 1, 50000, 16),
    ("a merge sort down to 400", "sort", 1, 50000, 400),
    ("a merge sort down to 4,096", "sort", 1, 50000, 4096),
    ("a tree that asks the file system", "asking", 1, 100, 100000),
)

LEAF_MICROSECONDS = 1000

QUESTIONS = 2000


def build(checkout: Path, compiler: str) -> Path:
    """The programs, built with `checkout`'s runtime and compiler from THIS
    checkout's sources, so that both columns run the same ones."""
    output = checkout / "build" / "bench-tasks"
    output.mkdir(parents=True, exist_ok=True)
    subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-O3", "-DNDEBUG", f"-I{checkout / 'yafllib'}",
                    "-o", str(output / "task_bench"), str(HERE / "task_bench.c"),
                    str(checkout / "build/yafllib/libyafl.a"), "-lm", "-lpthread"], check=True)
    command = ([str(checkout / "build/yaflc")] if compiler == "port"
               else [sys.executable, str(checkout / "compiler/main.py")])
    for program in ("async_bench", "shapes"):
        subprocess.run([*command, "-O3", "-L", str(checkout / "build/stage"),
                        "-o", str(output / program), str(HERE / f"{program}.yafl")], check=True)
    return output


def run(command: list, workers: int) -> tuple[float, str]:
    """One run: its wall time in nanoseconds (infinite if it failed), and what it
    printed."""
    started = time.perf_counter_ns()
    result = subprocess.run([str(word) for word in command], env=dict(os.environ, YAFL_THREADS=str(workers)),
                            capture_output=True, text=True, timeout=600)
    wall = time.perf_counter_ns() - started
    return (wall if result.returncode == 0 else float("inf")), result.stdout + result.stderr


def measured(repetitions: int, configurations: dict) -> dict:
    """label -> `repetitions` measurements, taken round-robin."""
    figures = {label: [] for label in configurations}
    for _ in range(repetitions):
        for label, measure in configurations.items():
            figures[label].append(measure())
    return figures


def typical(repetitions: int, configurations: dict) -> dict:
    """label -> the median of `repetitions` measurements."""
    return {label: statistics.median(figures) for label, figures in measured(repetitions, configurations).items()}


def reported(name: str, text: str) -> float:
    """The figure task_bench printed as `name=`."""
    return float(re.search(rf"\b{name}=(-?[0-9.]+)", text).group(1))


class Table:
    """Rows of one figure for each checkout, in blocks of one worker count."""
    def __init__(self, title: str, checkouts: list[Path], workers: list[int], digits: int = 0):
        self.digits = digits
        print(f"\n{title}\n  {'':<40}" + "".join(
            f"{heading:>12}" for count in workers
            for heading in ([f"{count}w against", f"{count}w"] if len(checkouts) == 2 else [f"{count}w"])))

    def row(self, label: str, values: list[float]) -> None:
        print(f"  {label:<40}" + "".join(f"{value:12.{self.digits}f}" for value in values), flush=True)


def calls(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    table = Table("calls: nanoseconds each", checkouts, workers)
    for label, mode, rounds, work, each in CALLS:
        def wall(output: Path, mode: str, threads: int) -> float:
            return run([output / "async_bench", mode, rounds, work], threads)[0]

        figures = typical(repetitions, {
            **{(output, None): lambda output=output: wall(output, "none", 1) for output in checkouts},
            **{(output, threads): lambda output=output, threads=threads: wall(output, mode, threads)
               for threads in workers for output in checkouts}})
        table.row(label, [(figures[output, threads] - figures[output, None]) / rounds / each
                          for threads in workers for output in checkouts])


def recursion(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    table = Table("recursion: fib, both calls [future], nanoseconds a call", checkouts, workers, 1)
    for argument, rounds in RECURSIONS:
        def wall(output: Path, mode: str, threads: int) -> float:
            return run([output / "async_bench", mode, rounds, argument], threads)[0]

        figures = typical(repetitions, {
            **{(output, mode): lambda output=output, mode=mode: wall(output, mode, 1)
               for mode in ("none", "fibnone") for output in checkouts},
            **{(output, threads): lambda output=output, threads=threads: wall(output, "fib", threads)
               for threads in workers for output in checkouts}})
        count = rounds * calls_of_fib(argument)
        plain = min(figures[output, "fibnone"] - figures[output, "none"] for output in checkouts) / count
        table.row(f"fib({argument}); {plain:.1f} with no [future]",
                  [(figures[output, threads] - figures[output, "none"]) / count
                   for threads in workers for output in checkouts])


def forks(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    for title, forked, unforked, parts in SHAPES:
        table = Table(f"forks: {title}, times as fast as with none", checkouts, workers, 2)
        for steps in STEPS:
            rounds = max(20, int(1.5e8 / (steps * parts * 1.6 + 300)))

            def wall(output: Path, mode: str, threads: int) -> float:
                return run([output / "async_bench", mode, rounds, steps], threads)[0]

            figures = typical(repetitions, {
                **{(output, mode): lambda output=output, mode=mode: wall(output, mode, 1)
                   for mode in ("none", unforked) for output in checkouts},
                **{(output, threads): lambda output=output, threads=threads: wall(output, forked, threads)
                   for threads in workers for output in checkouts}})
            alone = min(figures[output, unforked] - figures[output, "none"] for output in checkouts)
            table.row(f"{alone / rounds / parts:,.0f} ns of work each",
                      [alone / (figures[output, threads] - figures[output, "none"])
                       for threads in workers for output in checkouts])


def shapes(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    table = Table("shapes: whole programs, milliseconds", checkouts, workers, 1)
    for label, *arguments in PROGRAMS:
        figures = typical(repetitions * 3, {
            (output, threads): lambda output=output, threads=threads: run(
                [output / "shapes", *arguments], threads)[0]
            for threads in workers for output in checkouts})
        table.row(label, [wall / 1e6 for wall in figures.values()])


def beside(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    shared = [threads for threads in workers if threads > 1]   # one alone computes first
    if not shared:
        return
    table = Table("beside: a file system question while another worker computes, microseconds", checkouts, shared, 1)

    def wall(output: Path, mode: str, threads: int) -> float:
        return run([output / "async_bench", mode, 1, QUESTIONS], threads)[0]

    nothing = typical(repetitions, {output: lambda output=output: wall(output, "none", 1) for output in checkouts})
    runs = measured(repetitions * 5, {
        (output, threads): lambda output=output, threads=threads: wall(output, "beside", threads) - nothing[output]
        for threads in shared for output in checkouts})
    table.row("typically", [statistics.median(figures) / QUESTIONS / 1000 for figures in runs.values()])
    table.row(f"in the worst run of {repetitions * 5}", [max(figures) / QUESTIONS / 1000 for figures in runs.values()])


def runtime(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    table = Table("runtime: nanoseconds each", checkouts, workers)
    for label, mode, count in (("make a task", "make", 5000000), ("a hop through the worker's own queue", "hop", 1000000),
                               ("a fork, from the fork before", "fork", 1000000)):
        figures = typical(repetitions, {
            (output, threads): lambda output=output, threads=threads: reported(
                "ns_each", run([output / "task_bench", mode, count], threads)[1])
            for threads in workers for output in checkouts})
        table.row(label, list(figures.values()))
    shared = [threads for threads in workers if threads > 1]
    if shared:
        table = Table("runtime: a fork while every other worker sleeps and this one is busy", checkouts, shared)
        texts = [run([output / "task_bench", "wake", 400], threads)[1] for threads in shared for output in checkouts]
        table.row("from fork to start, ns", [reported("ns_each", text) for text in texts])
        table.row("not started after 20 ms, of 400", [reported("stranded", text) for text in texts])


def scheduling(checkouts: list[Path], workers: list[int], repetitions: int) -> None:
    def total(output: Path, mode: str, count: int, microseconds: int, threads: int) -> float:
        return reported("total_ns", run([output / "task_bench", mode, count, microseconds], threads)[1])

    # What a sleeping leaf really takes, its oversleeping included.
    short, long = typical(repetitions, {
        count: lambda count=count, times=times: total(checkouts[0], "hold", count, LEAF_MICROSECONDS * times, 1) / count
        for count, times in ((64, 1), (4, 16))}).values()
    table = Table("scheduling: share of perfect speed", checkouts, workers, 2)
    for label, mode, count in (("256 equal leaves", "hold", 256), ("256, every 16th 16 times as long", "uneven", 256),
                               ("1024, every 16th 16 times as long", "uneven", 1024)):
        work = count * short if mode == "hold" else count * 15 / 16 * short + count / 16 * long
        figures = typical(repetitions, {
            (output, threads): lambda output=output, threads=threads: total(
                output, mode, count, LEAF_MICROSECONDS, threads)
            for threads in workers for output in checkouts})
        table.row(label, [max(work / threads, short if mode == "hold" else long) / figures[output, threads]
                          for threads in workers for output in checkouts])


def main() -> int:
    cores = os.cpu_count() or 1
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--against", type=Path, help="another checkout, already built, to compare with this one")
    parser.add_argument("--compiler", choices=["port", "python"], default="port",
                        help="each checkout's compiler to use (default: build/yaflc)")
    parser.add_argument("--workers", type=lambda text: [int(word) for word in text.split(",")],
                        default=[count for count in (1, 2, 4, 8, 16) if count <= cores],
                        help="worker counts (default: powers of two up to this machine's cores)")
    parser.add_argument("--reps", type=int, default=5, help="runs of each configuration (default 5)")
    tables = {"calls": calls, "recursion": recursion, "forks": forks, "shapes": shapes, "beside": beside,
              "runtime": runtime, "scheduling": scheduling}
    parser.add_argument("--only", choices=list(tables), help="print one table")
    arguments = parser.parse_args()

    checkouts = [build(checkout, arguments.compiler)
                 for checkout in ([arguments.against.resolve()] if arguments.against else []) + [REPO]]
    print(f"{cores} cores, the median of {arguments.reps} runs, or for the shapes of three times as many")
    for name, table in tables.items():
        if arguments.only in (None, name):
            workers = sorted({*arguments.workers, 4, 8, 16}) if name == "scheduling" else arguments.workers
            table(checkouts, workers, arguments.reps)
    return 0


if __name__ == "__main__":
    sys.exit(main())
