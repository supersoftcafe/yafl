// The backlog (THE BACKLOG, thread.c) is the whole pool's: a worker may have as
// many forks waiting as the limit allows all the workers together, less what the
// others have, whatever those had when it last looked.
//
// Two workers, and a limit of 8 for each. Worker 0 stays in this file's entry
// point; the forks tell worker 1 what to do. Every wait is for something that must
// happen, and the test hangs if it never does.

#include "../yafl.h"
#include <stdio.h>
#include <stdlib.h>

enum { FOR_EACH = 8, WORKERS = 2 };

static fun_t             _continuation;
static _Atomic(int32_t)  _held;      // forks of _hold that have started
static _Atomic(int32_t)  _released;  // ...and how many of them may end
static _Atomic(int32_t)  _made;      // by worker 1
static _Atomic(int32_t)  _ran;

static void _fork(object_t*(*body)(object_t*, object_t*)) {
    task_on_complete(TASK_UNTAG(future_yield(NULL)), (fun_t){ .f = (void*)body, .o = NULL });
}

static void _wait_for(_Atomic(int32_t)* count, int32_t least) {
    while (atomic_load(count) < least)
        GC_SAFE_POINT();
}

static object_t* _hold(object_t* self, object_t* task) {
    (void)self; (void)task;
    _wait_for(&_released, atomic_fetch_add(&_held, 1) + 1);
    return NULL;
}

static object_t* _run(object_t* self, object_t* task) {
    (void)self; (void)task;
    atomic_fetch_add(&_ran, 1);
    return NULL;
}

// Forks for as long as it is asked to: how many that is.
static int32_t _fill(void) {
    int32_t made = 0;
    for (; thread_work_accepting(); ++made)
        _fork(_run);
    return made;
}

static object_t* _fill_and_hold(object_t* self, object_t* task) {
    (void)self; (void)task;
    int32_t made = _fill();
    atomic_store(&_made, made);
    _wait_for(&_released, atomic_fetch_add(&_held, 1) + 1);
    return NULL;
}

static bool _expect(const char* what, int32_t least, int32_t most, int32_t got) {
    bool right = got >= least && got <= most;
    printf("%s: %d%s\n", what, got, right ? "" : "  <- WRONG");
    return right;
}

static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self;
    _continuation = continuation;
    bool right = true;

    // Worker 1 is busy and has nothing waiting: all the room there is, is ours.
    _fork(_hold);
    _wait_for(&_held, 1);
    int32_t made = _fill();
    right &= _expect("forks waiting for one worker, the other having none", WORKERS * FOR_EACH, WORKERS * FOR_EACH, made);
    atomic_store(&_released, 1);
    _wait_for(&_ran, made);   // worker 1 runs them all: this one does not go back to its dispatcher

    // Now worker 1 fills it. We find that out within a quarter of our own share
    // (_count_every), and there is always room for one.
    _fork(_fill_and_hold);
    _wait_for(&_held, 2);
    int32_t theirs = atomic_load(&_made);
    right &= _expect("...for that other, in its turn", WORKERS * FOR_EACH, WORKERS * FOR_EACH, theirs);
    int32_t few = _fill();
    right &= _expect("...for the first, while the other has those", 1, FOR_EACH / 4, few);

    // It runs its own and then ours, and there is room for as many again.
    atomic_store(&_released, 2);
    _wait_for(&_ran, made + theirs + few);
    _fork(_hold);
    _wait_for(&_held, 3);
    int32_t again = _fill();
    right &= _expect("...and once they have run", WORKERS * FOR_EACH, WORKERS * FOR_EACH, again);
    atomic_store(&_released, 3);
    _wait_for(&_ran, made + theirs + few + again);

    ((void(*)(object_t*, object_t*))_continuation.f)(_continuation.o, integer_from_int32(right ? 0 : 1));
}

int main(void) {
    setenv("YAFL_THREADS", "2", 1);
    setenv("YAFL_TASK_BACKLOG", "8", 1);
    thread_start(_entrypoint);
    return 0;
}
