// Every fork runs, and runs once, whichever worker gets it.
//
// A round halves [0, LEAVES) down to single leaves, every half a fork made the
// way a [future] function makes one: future_yield, then the body registered on
// the task it answers. Each leaf counts itself. The leaves differ in length, so
// a worker's own forks and another's steals meet on its last one, and a few
// sleep, long enough for the other workers to run dry, fall asleep and have to
// be woken. A fork lost leaves the round short, and the test hangs; one run
// twice shows in its leaf's count at the end of the round.

#define _GNU_SOURCE   // usleep under -std=c11
#include "../yafl.h"
#include <stdio.h>
#include <unistd.h>

enum { LEAVES = 4096, ROUNDS = 200, WORKERS = 4 };

typedef struct {
    object_t parent;
    int32_t  low;
    int32_t  high;
} range_t;

VTABLE_DECLARE_STRUCT(range_vtable, 16);   // it has no functions, but a vtable_t is this long with assertions on
static struct range_vtable _range_vtable = {
    .object_size              = sizeof(range_t),
    .array_el_size            = 0,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 0,
    .name                     = "range",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

static _Atomic(int32_t) _ran[LEAVES];
static _Atomic(int32_t) _to_run;
static int32_t          _round;
static fun_t            _continuation;

static void _start_round(void);
static void _run_range(int32_t low, int32_t high);

static void _finish(int32_t status) {
    ((void(*)(object_t*, object_t*))_continuation.f)(_continuation.o, integer_from_int32(status));
}

static void _run_leaf(int32_t leaf) {
    atomic_fetch_add(&_ran[leaf], 1);
    uint32_t length = (uint32_t)leaf * 2654435761u >> 24;   // 0 to 255, no pattern to it
    if (length == 7)
        usleep(100);
    for (volatile uint32_t step = 0; step < length * 4; ++step) {}
    if (atomic_fetch_sub(&_to_run, 1) == 1)
        _start_round();
}

static object_t* _range_body(object_t* self, object_t* yielded) {
    (void)yielded;
    int32_t low = ((range_t*)self)->low, high = ((range_t*)self)->high;
    if (low < 0 || low >= high || high > LEAVES) {
        printf("a range from %d to %d: its object has been overwritten\n", low, high);
        _finish(1);
        return NULL;
    }
    if (high - low == 1) {
        _run_leaf(low);
        return NULL;
    }
    int32_t middle = low + (high - low) / 2;
    _run_range(low, middle);
    _run_range(middle, high);
    return NULL;
}

static void _run_range(int32_t low, int32_t high) {
    range_t* range = object_new((vtable_t*)&_range_vtable, false);
    range->low  = low;
    range->high = high;
    object_t* yielded = future_yield(NULL);
    if (yielded != NULL)
        task_on_complete(TASK_UNTAG(yielded), (fun_t){ .f = (void*)_range_body, .o = (object_t*)range });
    else
        _range_body((object_t*)range, NULL);
}

static void _start_round(void) {
    for (int32_t leaf = 0; leaf < LEAVES; ++leaf) {
        int32_t ran = atomic_load(&_ran[leaf]);
        if (ran != _round) {
            printf("leaf %d ran %d times in %d rounds\n", leaf, ran, _round);
            _finish(1);
            return;
        }
    }
    if (_round == ROUNDS) {
        printf("%d forks ran once each\n", ROUNDS * (2 * LEAVES - 1));
        _finish(0);
        return;
    }
    ++_round;
    atomic_store(&_to_run, LEAVES);
    _run_range(0, LEAVES);
}

static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self;
    _continuation = continuation;
    _start_round();
}

int main(void) {
    char workers[4];
    snprintf(workers, sizeof workers, "%d", WORKERS);
    setenv("YAFL_THREADS", workers, 0);   // more than most cores: they must take turns
    thread_start(_entrypoint);
    return 0;
}
