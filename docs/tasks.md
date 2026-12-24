# Tasks and workers: how work is suspended, shared and resumed

This is the map of the runtime's task system as it is built, for someone about to read `yafllib/task.c` (suspending and resuming), `yafllib/thread.c` (the workers) and `yafllib/io_thread.c` (IO). The other half is in the compiler, `lowering/async_lower.py`: [Architecture](architecture.md#async-lowering-task-based) says what it does. Where this page and the code disagree, the code is right.

What it is built for, in this order: a call that does not suspend costs what a plain call costs; one that does costs little more; and more workers never make a program slower than one worker does.

## A call that suspends

A function that may suspend becomes three kinds of C function.

- The **hot path** keeps the name. Where it wants the result of a call it tests whether that is a task, and that is all it knows about suspending.
- A **way out**, `foo$suspend$N`, is where the hot path ends when the task is still running. It saves the locals that live on to a **frame**, suspends the frame on the task, and returns it, tagged, as the caller's result.
- The **state machine**, `foo$async`, goes on from the frame when the task completes, and ends with a jump to `task_finish`.

A frame is itself the task that the caller awaits: its class extends the task class of the function's result. So one object is allocated for a suspended call. It is also reused at once: the compiler knows where a frame's result is read for the last time (`task_release`), and each worker keeps a few released frames of each size. Without that every suspension would write to memory last touched a whole collection ago.

**The chain.** When a call has to wait, so as a rule does its caller, and its caller's caller. The innermost waits for a **leaf**: a fork, or an IO operation. The leaf is not started until the whole chain has suspended and the worker is back at its dispatcher. Until then no other thread can see the frames, so they are linked with plain stores, not locked instructions. And when the leaf completes, `task_finish` jumps from each function to the one that awaits it, with no queue in between.

**Announcing.** A function may go on with other work while a call it made is pending, and then the leaf must not wait. The compiler sees where that is, and puts `TASK_ANNOUNCE` there: the leaf goes where other workers can have it, or to an IO thread.

## Whose turn it is

Each worker keeps the work it makes in a deque of its own, and shares it only by being stolen from. It starts its newest work first, while that is in its cache, and a thief takes the oldest, which for a fork that halves its range is the largest.

Three things ask for the oldest instead.

- Turns are long, 0.1 ms or more. What is still in the cache is then no gain to speak of, and the oldest, being the largest, forks enough for everybody.
- The oldest has not gone first for 10 ms. Work must not wait for ever.
- A long recursion of tiny forks runs faster once the backlog (below) is full, which newest first never makes it, however many forks there are. So after 16,384 tiny turns without once running out of work, the worker opens its oldest, for as long as they go on to fork.

For the first two the worker reads the clock, which takes as long as a tiny turn: after every turn at first, then less and less often, down to every 64, but always often enough for the length that turns have just been. IO that is done gets every other turn.

## How many forks may wait

A `[future]` forks only while fewer than `YAFL_TASK_BACKLOG` forks are waiting for each worker, in whichever deques they are: one worker may hold them all. Past that, its call runs in place, which costs little more than a plain call.

Nobody keeps an exact count, as then every fork would write to it. Each worker adds up what the others hold every so many pushes, and checks only its own deque against what that leaves it. Two rules see to it that nobody goes short meanwhile: a worker always has room for one fork, and one that looks for work in vain has the others count again.

## An idle worker

A worker with nothing to do looks for work for about as long as it takes to sleep and be woken, 50 µs, less and less often, and then sleeps. While one looks, a fork wakes nobody. A new worker does not look but sleeps, as the kernel puts a thread that is woken on a processor that is free.

With more workers than processors, one that looks is not always looking. It gives way to others on its processor, and may not get it back for milliseconds. So while it has given way it does not count, and a worker that relies on it, or on one it has woken, checks after each turn whether anybody has come, and wakes another if nobody does (`WAKING`, `thread.c`). Without that, a processor can stand idle beside waiting work.

But more workers than processors do not get work done sooner. They only have more of it in the making, and in memory, at a time. So once as many workers have work as there are processors, and the last one to be woken had to wait for one, nobody wakes another just because there is more to do (`CROWDED`, `thread.c`). Workers that are blocked, in a foreign call perhaps, do not have that effect: then the next one to be woken finds a processor at once.

An idle worker does not take whatever it sees. To move work to another worker costs the two of them some ten cache misses, a microsecond or more, and a small fork takes its owner less time than that. A fork does not say how large it is, so the thief learns: when what it stole last kept it busy for long, it takes the next at once; when not, it leaves an entry alone until it has waited a while, and doubles that each time it proves wrong (`THE THIEF'S PATIENCE`, `thread.c`).

## IO

Four threads do the operations that can block. A worker hands one over as the leaf of a chain, and the IO thread hands it back on a list that any worker takes from; there the operation finishes, and goes on with whoever awaits it as any other task does. Both sides look for a moment before they sleep, so a program that asks one thing after another need not wake a thread for each.

A thread that looks can be in the way: what it waits for may need the very processor it looks on. It can also lose that processor for milliseconds, if it gives way to a worker that computes. It learns which of the two it is from what comes of its looking, and stays or gives way accordingly (`GIVING WAY`, `thread.c`).

## Settings

| Setting | Default | What it is |
|---|---|---|
| `YAFL_THREADS` | one per processor, at most 16 | workers |
| `YAFL_TASK_BACKLOG` | 1024 | forks that may wait for each worker, counted over all of them; past it a `[future]` runs in place. 0: always |
| `YAFL_SEARCH_US` | 50 | how long an idle worker or IO thread looks before it sleeps |

## Measuring it

`bench/tasks/run_tasks.py` times ordinary async code — calls that suspend, loops that await, joins, recursive forks, file IO — with one worker and more, recursions and forked work by their size, whole programs of many shapes, IO beside a worker that computes, the runtime from C, and how well the workers are kept busy; with `--against`, beside another checkout. `compiler/yafl_tests/` checks what suspended functions compute; `compiler/tests/test_suspending.py` the C they become; and `test_frames`, `test_turns`, `test_backlog`, `test_fork_once` and `test_parallel` in `yafllib/tests/` the runtime by itself.
