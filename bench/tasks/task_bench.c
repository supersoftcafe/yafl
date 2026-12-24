// task_bench — what the task framework itself costs (#258).
//
//   task_bench <mode> <count> [microseconds]
//
// Each mode drives the runtime's public task API from C, with no compiled YAFL
// in the way, so a change to task.c or thread.c shows up undiluted. The worker
// count is YAFL_THREADS, as for any program.
//
//   make    make a task: the allocation and task_init
//   hop     a chain of `count` hops through this worker's own queue: make a
//           task, complete it, register on it, and be called back
//   fork    a chain of `count` forks, each made by the one before: nothing for
//           a second worker to do
//   wake    `count` times: let the pool fall asleep, fork once, and stay busy on
//           this worker until another has started it. ns_each is the time from
//           fork to start, and stranded how many had not started after 20 ms
//           with every other worker asleep. Needs two workers
//   hold    halve [0, count) into forks down to single leaves, each of which
//           HOLDS its worker for some microseconds asleep. It needs no CPU, so it
//           shows how well the scheduler keeps any number of workers busy on
//           any machine
//   uneven  `hold` with every 16th leaf 16 times as long
//
// Prints one line of name=value pairs. run_tasks.py, beside this file, builds it
// against build/yafllib/libyafl.a.

#define _GNU_SOURCE   // usleep under -std=c11
#include "yafl.h"
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>


static const char*      _mode;
static intptr_t         _count;
static intptr_t         _microseconds;
static bool             _uneven;
static int64_t          _started;
static _Atomic(intptr_t) _to_go;

static int64_t _now(void) {
    struct timespec time;
    clock_gettime(CLOCK_MONOTONIC, &time);
    return time.tv_sec * 1000000000ll + time.tv_nsec;
}

static void _report(int64_t total, intptr_t stranded) {
    printf("mode=%s count=%ld total_ns=%lld ns_each=%.1f stranded=%ld\n", _mode, (long)_count,
           (long long)total, (double)total / (double)_count, (long)stranded);
    fflush(stdout);
    _exit(0);
}

static void _one_less(void) {
    if (atomic_fetch_sub_explicit(&_to_go, 1, memory_order_relaxed) == 1)
        _report(_now() - _started, 0);
}

static void _fork(object_t*(*body)(object_t*, object_t*), object_t* object) {
    task_on_complete(TASK_UNTAG(future_yield(NULL)), (fun_t){ .f = (void*)body, .o = object });
}

static object_t* _packed(intptr_t value)     { return (object_t*)(((uintptr_t)value << 3) | PTR_TAG_INTEGER); }
static intptr_t  _unpacked(object_t* packed) { return (intptr_t)packed >> 3; }


// ── chains ──────────────────────────────────────────────────────────────────

static object_t* _hop(object_t* self, object_t* completed) {
    (void)self; (void)completed;
    _one_less();
    object_t* task = task_create(NULL);
    task_complete(task);
    task_on_complete(task, (fun_t){ .f = (void*)_hop, .o = NULL });
    return NULL;
}

static object_t* _next_fork(object_t* self, object_t* completed) {
    (void)self; (void)completed;
    _one_less();
    _fork(_next_fork, NULL);
    return NULL;
}


// ── waking a sleeper ────────────────────────────────────────────────────────

static _Atomic(intptr_t) _woken_for;   // the fork that started last, and when
static _Atomic(int64_t)  _woken_at;

static object_t* _woken(object_t* self, object_t* completed) {
    (void)completed;
    atomic_store(&_woken_at, _now());
    atomic_store(&_woken_for, _unpacked(self));
    return NULL;
}

static void _wake(void) {
    int64_t  latency  = 0;
    intptr_t stranded = 0;
    for (intptr_t number = 1; number <= _count; ++number) {
        usleep(300);
        int64_t before = _now();
        _fork(_woken, _packed(number));
        while (atomic_load(&_woken_for) != number && _now() - before < 20000000)
            GC_SAFE_POINT();
        if (atomic_load(&_woken_for) == number)
            latency += atomic_load(&_woken_at) - before;
        else
            ++stranded;
    }
    _report(stranded < _count ? latency * _count / (_count - stranded) : 0, stranded);
}


// ── a tree of forks ─────────────────────────────────────────────────────────

enum { SHIFT = 24 };   // a range is packed as low and high, 24 bits each

static object_t* _range(object_t* self, object_t* completed) {
    (void)completed;
    intptr_t low = _unpacked(self) >> SHIFT, high = _unpacked(self) & ((1 << SHIFT) - 1);
    if (high - low == 1) {
        usleep((useconds_t)(_uneven && low % 16 == 0 ? _microseconds * 16 : _microseconds));
        _one_less();
        return NULL;
    }
    intptr_t middle = low + (high - low) / 2;
    _fork(_range, _packed(low << SHIFT | middle));
    _fork(_range, _packed(middle << SHIFT | high));
    return NULL;
}


// ── entry point ─────────────────────────────────────────────────────────────

static object_t* _run(object_t* self, object_t* completed) {
    (void)self; (void)completed;
    atomic_store(&_to_go, _count);
    _started = _now();
    if (!strcmp(_mode, "make")) {
        for (intptr_t made = 0; made < _count; ++made) {
            object_t* task = task_create(NULL);
            __asm__ volatile("" : : "r"(task) : "memory");
            GC_SAFE_POINT();
        }
        _report(_now() - _started, 0);
    }
    else if (!strcmp(_mode, "hop"))  _hop(NULL, NULL);
    else if (!strcmp(_mode, "fork")) _next_fork(NULL, NULL);
    else if (!strcmp(_mode, "wake")) _wake();
    else                             _range(_packed(_count), NULL);   // hold, uneven: from 0
    return NULL;
}

// Let every worker reach its queue and fall asleep before the clock starts.
static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self; (void)continuation;
    usleep(20000);
    thread_dispatch((fun_t){ .f = (void*)_run, .o = NULL });
}

int main(int argc, char** argv) {
    if (argc < 3 || !strstr(" make hop fork wake hold uneven ", argv[1])) {
        printf("usage: task_bench <make|hop|fork|wake|hold|uneven> <count> [microseconds]\n");
        return 2;
    }
    _mode         = argv[1];
    _count        = strtol(argv[2], NULL, 10);
    _microseconds = argc > 3 ? strtol(argv[3], NULL, 10) : 0;
    _uneven       = !strcmp(_mode, "uneven");
    thread_start(_entrypoint);
    return 0;
}
