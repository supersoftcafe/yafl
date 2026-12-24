// Whose turn it is (thread.c): a worker starts its newest work first, and still
// all of it runs. One worker, so nobody else can help out. Each stage from
// _oldest_fork on keeps it in new work until something older has run, and hangs if
// that never does.

#include "../yafl.h"
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>

enum {
    MANY           = 20000,             // more than a worker's deque can hold
    A_FEW          = 200,               // turns; the worker reads the clock in the course of them
    LONG_TURN_NS   = 100 * 1000         // as in thread.c
};

static fun_t    _continuation;
static bool     _older_ran;
static int32_t  _ran;
static int32_t  _expected;
static void   (*_next_stage)(void);

static void _fork(object_t* yielded, object_t*(*body)(object_t*, object_t*)) {
    task_on_complete(TASK_UNTAG(yielded), (fun_t){ .f = (void*)body, .o = NULL });
}

static object_t* _older(object_t* self, object_t* task) {
    (void)self; (void)task;
    _older_ran = true;
    return NULL;
}

// New work, for as long as the older has not run.
static object_t* _newer(object_t* self, object_t* task) {
    (void)self; (void)task;
    if (_older_ran) {
        _older_ran = false;
        _next_stage();
    } else {
        _fork(future_yield(NULL), _newer);
    }
    return NULL;
}

// A fork that has not waited for long stays where it is, for others to steal, though
// the worker reads its clock for the first time. That holds while turns are short, so
// if one was long, on a machine that is busy or emulated, the order says nothing. What
// the worker takes for one turn lies within two of those timed here.
static int64_t _last_at;
static bool    _was_long;
static int32_t _turns;
static int32_t _done;

static int64_t _now_ns(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000000000ll + now.tv_nsec;
}

static void _time_turn(void) {
    int64_t now = _now_ns();
    _was_long  |= now - _last_at >= LONG_TURN_NS / 2;
    _last_at    = now;
}

static void _one_of_two_done(void) {
    if (++_done == 2)
        _next_stage();
}

static object_t* _left_for_others(object_t* self, object_t* task) {
    (void)self; (void)task;
    _time_turn();
    if (_turns < A_FEW && !_was_long) {
        printf("a fork went before newer ones though it had not waited\n");
        exit(1);
    }
    _one_of_two_done();
    return NULL;
}

static object_t* _a_few_newer(object_t* self, object_t* task) {
    (void)self; (void)task;
    _time_turn();
    if (++_turns < A_FEW)
        _fork(future_yield(NULL), _a_few_newer);
    else
        _one_of_two_done();
    return NULL;
}

static void _no_long_wait(void) {
    _turns = _done = 0;
    _was_long = false;
    _last_at  = _now_ns();
    _fork(future_yield(NULL), _left_for_others);
    _fork(future_yield(NULL), _a_few_newer);
}

static object_t* _count(object_t* self, object_t* task) {
    (void)self; (void)task;
    if (++_ran == _expected)
        _next_stage();
    return NULL;
}


static void _finish(void) {
    printf("the oldest fork, finished IO and a fork past a full deque all ran\n");
    ((void(*)(object_t*, object_t*))_continuation.f)(_continuation.o, integer_from_int32(0));
}

// The deque had room when this fork was accepted, and has none when it comes.
static void _fork_into_a_full_deque(void) {
    _next_stage = _finish;
    _ran        = 0;
    _expected   = MANY + 1;
    object_t* yielded = future_yield(NULL);
    for (int32_t index = 0; index < MANY; ++index)
        thread_dispatch((fun_t){ .f = (void*)_count, .o = NULL });
    _fork(yielded, _count);
}

static void _finished_io(void) {
    _next_stage = _fork_into_a_full_deque;
    object_t* asked = fs_exists(NULL, str_from_cstr("/"));
    task_on_complete(TASK_UNTAG(asked), (fun_t){ .f = (void*)_older, .o = NULL });
    _fork(future_yield(NULL), _newer);
}

static void _oldest_fork(void) {
    _next_stage = _finished_io;
    _fork(future_yield(NULL), _older);
    _fork(future_yield(NULL), _newer);
}

// Where turns are long the oldest goes first, though the turns between them are tiny.
// The worker learns of it when it reads the clock, which it does in good time.
static int32_t _oldest_left;

static object_t* _long_or_tiny(object_t* self, object_t* task) {
    (void)task;
    int32_t number = int32_from_integer_truncate(self);
    if (number == _oldest_left)
        ++_oldest_left;
    else if (_oldest_left > 0 || _ran >= A_FEW / 2) {
        printf("fork %d of %d ran before fork %d, though turns are long\n", number, A_FEW, _oldest_left);
        exit(1);
    }
    if (number % 2 != 0)
        usleep(10 * LONG_TURN_NS / 1000);
    if (++_ran == A_FEW)
        _next_stage();
    return NULL;
}

static void _long_turns(void) {
    _next_stage  = _oldest_fork;
    _oldest_left = 0;
    _ran         = 0;
    for (int32_t number = 0; number < A_FEW; ++number)
        thread_dispatch((fun_t){ .f = (void*)_long_or_tiny, .o = integer_from_int32(number) });
}

static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self;
    _continuation = continuation;
    _next_stage   = _long_turns;
    _no_long_wait();
}

int main(void) {
    setenv("YAFL_THREADS", "1", 1);
    thread_start(_entrypoint);
    return 0;
}
