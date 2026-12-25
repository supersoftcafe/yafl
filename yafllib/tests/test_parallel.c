// The task runtime under the loads YAFL programs put on it. Each is written as
// the compiler lowers it: a result that is a value or a task, a frame made only
// when a function suspends, a callback that resumes it. Every total is checked
// against the same sum worked out by plain calls, so a task lost, run twice or
// resumed with another's result fails the test (or hangs it).
//
//   tree     every call forks two, as powerMap does
//   loop     one function posts every item before it reads any
//   callers  a chain of functions waits on one fork
//   burst    one function posts far more tasks than a queue starts with room for

#include "../yafl.h"
#include <stdio.h>

// ── What the compiler emits: results, tasks, frames ─────────────────────────

typedef struct { int32_t value; object_t* task; } result_t;
typedef struct { task_t task; int32_t value; } value_task_t;

typedef struct {
    vtable_t* type;
    object_t* task;       // the task this function's caller waits on
    object_t* other;      // the second result's task, or the stub being read
    int32_t   step, first, second, third, value;
} frame_t;

typedef struct {
    lazy_thunk_t lazy;
    int32_t      value;
} stub_t;

typedef struct { vtable_t* type; int32_t grain, seed; } capture_t;

static vtable_t* const frame_vtable = VTABLE_DECLARE(0){
    .object_size = sizeof(frame_t), .is_mutable = 1, .name = "frame",
    .object_pointer_locations = maskof(frame_t, .task) | maskof(frame_t, .other),
    .implements_array = VTABLE_IMPLEMENTS(0),
};
static vtable_t* const stub_vtable = VTABLE_DECLARE(0){
    .object_size = sizeof(stub_t), .is_mutable = 1, .name = "stub",
    .object_pointer_locations = maskof(stub_t, .lazy.flag) | maskof(stub_t, .lazy.closure.o),
    .implements_array = VTABLE_IMPLEMENTS(0),
};
static vtable_t* const capture_vtable = VTABLE_DECLARE(0){
    .object_size = sizeof(capture_t), .name = "capture",
    .implements_array = VTABLE_IMPLEMENTS(0),
};
// Its pointers are task_t's own, whatever that layout is: set in main.
static VTABLE_DECLARE_STRUCT(value_task_vtable, 0) value_task_vtable = {
    .object_size = sizeof(value_task_t), .is_mutable = 1, .name = "value_task",
    .implements_array = VTABLE_IMPLEMENTS(0),
};

typedef void (*resume_t)(object_t* frame, object_t* completed);

static int32_t value_of(result_t result) {
    return result.task ? ((value_task_t*)result.task)->value : result.value;
}

static frame_t* frame_create(void) {
    frame_t* frame = object_new(frame_vtable, false);
    frame->task = frame->other = NULL;
    object_t* task = object_new((vtable_t*)&value_task_vtable, false);
    task_init(task);
    GC_STORE_IN(frame, frame->task, 1, task);
    return frame;
}

static result_t suspend(frame_t* frame, int32_t step, object_t* waiting, resume_t resume) {
    frame->step = step;
    object_t* task = frame->task;
    task_on_complete(waiting, (fun_t){ .f = (void*)resume, .o = frame });
    return (result_t){ .task = task };
}

// A function that never suspended has no frame, and returns its value.
static result_t finish(frame_t* frame, int32_t value) {
    if (frame == NULL)
        return (result_t){ .value = value };
    ((value_task_t*)frame->task)->value = value;
    task_complete(frame->task);
    return (result_t){ .task = NULL };
}

static NOINLINE int32_t spin(int32_t count, int32_t seed) {
    uint32_t value = (uint32_t)seed;
    for (int32_t step = 0; step < count; ++step) {
        GC_SAFE_POINT();
        value = (value ^ (value >> 13)) * 1103515245u + (uint32_t)step;
    }
    return (int32_t)value;
}

static int32_t add(int32_t left, int32_t right) {
    return (int32_t)((uint32_t)left + (uint32_t)right);
}

// ── tree: every call forks two, as powerMap's halving does ──────────────────

static result_t tree(int32_t depth, int32_t seed, int32_t grain);
static void tree_resume(object_t* self, object_t* completed);

static result_t tree_join(frame_t* frame, result_t left, result_t right, int32_t depth) {
    if (TASK_RUNNING(left.task)) {
        if (frame == NULL) frame = frame_create();
        frame->first = depth;
        frame->value = right.value;
        GC_STORE_MUTABLE_IN(frame, frame->other, 1, right.task);
        return suspend(frame, 1, left.task, tree_resume);
    }
    if (TASK_RUNNING(right.task)) {
        if (frame == NULL) frame = frame_create();
        frame->first = depth;
        frame->value = value_of(left);
        return suspend(frame, 2, right.task, tree_resume);
    }
    return finish(frame, add(value_of(left), add(value_of(right), depth)));
}

static result_t tree_body(frame_t* frame, int32_t depth, int32_t seed, int32_t grain) {
    if (depth == 0)
        return finish(frame, spin(grain, seed));
    result_t left  = tree(depth - 1, seed * 2, grain);
    result_t right = tree(depth - 1, seed * 2 + 1, grain);
    return tree_join(frame, left, right, depth);
}

static NOINLINE void tree_resume(object_t* self, object_t* completed) {
    frame_t* frame = (frame_t*)self;
    switch (frame->step) {
        case 0:
            tree_body(frame, frame->first, frame->second, frame->third);
            return;
        case 1:
            tree_join(frame, (result_t){ .task = completed },
                      (result_t){ .value = frame->value, .task = frame->other }, frame->first);
            return;
        default:
            tree_join(frame, (result_t){ .value = frame->value },
                      (result_t){ .task = completed }, frame->first);
    }
}

static NOINLINE result_t tree(int32_t depth, int32_t seed, int32_t grain) {
    object_t* yielded = future_yield(NULL);
    if (PTR_IS_TASK(yielded)) {
        frame_t* frame = frame_create();
        frame->first = depth;
        frame->second = seed;
        frame->third = grain;
        return suspend(frame, 0, TASK_UNTAG(yielded), tree_resume);
    }
    return tree_body(NULL, depth, seed, grain);
}

static int32_t tree_plain(int32_t depth, int32_t seed, int32_t grain) {
    return depth == 0 ? spin(grain, seed)
        : add(tree_plain(depth - 1, seed * 2, grain), add(tree_plain(depth - 1, seed * 2 + 1, grain), depth));
}

// ── callers: a chain of plain functions waits on one fork ───────────────────

static void callers_resume(object_t* self, object_t* completed) {
    frame_t* frame = (frame_t*)self;
    finish(frame, value_of((result_t){ .task = completed }) ^ frame->first);
}

static NOINLINE result_t callers(int32_t depth, int32_t seed, int32_t grain) {
    if (depth == 0)
        return tree(0, seed, grain);
    result_t result = callers(depth - 1, seed, grain);
    if (TASK_RUNNING(result.task)) {
        frame_t* frame = frame_create();
        frame->first = depth;
        return suspend(frame, 0, result.task, callers_resume);
    }
    return finish(NULL, value_of(result) ^ depth);
}

static int32_t callers_plain(int32_t depth, int32_t seed, int32_t grain) {
    return depth == 0 ? spin(grain, seed) : callers_plain(depth - 1, seed, grain) ^ depth;
}

// ── let [future]: a stub any worker may evaluate and any reader may wait on ──

static int32_t stub_evaluate(object_t* self) {
    capture_t* capture = (capture_t*)self;
    return spin(capture->grain, capture->seed);
}

static stub_t* stub_create(int32_t grain, int32_t seed) {
    capture_t* capture = object_new(capture_vtable, false);
    capture->grain = grain;
    capture->seed = seed;
    stub_t* stub = object_new(stub_vtable, false);
    atomic_store_explicit(&stub->lazy.flag, (task_t*)NULL, memory_order_relaxed);
    stub->lazy.closure = (fun_t){ .f = (void*)stub_evaluate, .o = capture };
    return stub;
}

static void stub_fetch_resume(object_t* self, object_t* completed) {
    (void)completed;
    frame_t* frame = (frame_t*)self;
    finish(frame, ((stub_t*)frame->other)->value);
}

static NOINLINE result_t stub_fetch(object_t* self) {
    stub_t* stub = (stub_t*)self;
    if (!lazy_global_init_complete((object_t*)atomic_load_explicit(&stub->lazy.flag, memory_order_relaxed))) {
        object_t* held = lazy_acquire(NULL, (object_t*)&stub->lazy.flag);
        if (PTR_IS_TASK(held)) {
            frame_t* frame = frame_create();
            GC_STORE_IN(frame, frame->other, 1, self);
            return suspend(frame, 0, TASK_UNTAG(held), stub_fetch_resume);
        }
        if (!lazy_global_init_complete((object_t*)atomic_load_explicit(&stub->lazy.flag, memory_order_relaxed))) {
            fun_t closure = stub->lazy.closure;
            stub->value = ((int32_t(*)(object_t*))closure.f)(closure.o);
            GC_STORE_IN(stub, stub->lazy.closure, 1, (fun_t){ 0 });
            lazy_release(NULL, (object_t*)&stub->lazy.flag);
        }
    }
    return (result_t){ .value = stub->value };
}

static object_t* stub_run(object_t* self, object_t* task) {
    (void)task;
    stub_fetch(self);
    return NULL;
}

// ── loop: one function posts every item before it reads any ─────────────────

// Every sixteenth item is sixteen times the work: a negative grain asks for it.
static int32_t item_grain(int32_t item, int32_t grain) {
    return grain >= 0 ? grain : item % 16 == 0 ? grain * -16 : -grain;
}

static void loop_resume(object_t* self, object_t* completed);

static result_t loop_join(frame_t* frame, object_t* stub, int32_t rest) {
    result_t mine = stub_fetch(stub);
    if (TASK_RUNNING(mine.task)) {
        if (frame == NULL) frame = frame_create();
        frame->value = rest;
        return suspend(frame, 1, mine.task, loop_resume);
    }
    return finish(frame, add(value_of(mine), rest));
}

static void loop_resume(object_t* self, object_t* completed) {
    frame_t* frame = (frame_t*)self;
    int32_t value = value_of((result_t){ .task = completed });
    if (frame->step == 0)
        loop_join(frame, frame->other, value);
    else
        finish(frame, add(value, frame->value));
}

static NOINLINE result_t loop(int32_t items, int32_t seed, int32_t grain) {
    if (items == 0)
        return (result_t){ .value = 0 };
    object_t* stub = (object_t*)stub_create(item_grain(items, grain), seed + items);
    future_post((fun_t){ .f = (void*)stub_run, .o = stub });
    result_t rest = loop(items - 1, seed, grain);
    if (TASK_RUNNING(rest.task)) {
        frame_t* frame = frame_create();
        GC_STORE_IN(frame, frame->other, 1, stub);
        return suspend(frame, 0, rest.task, loop_resume);
    }
    return loop_join(NULL, stub, value_of(rest));
}

static int32_t loop_plain(int32_t items, int32_t seed, int32_t grain) {
    int32_t total = 0;
    for (int32_t item = 1; item <= items; ++item)
        total = add(total, spin(item_grain(item, grain), seed + item));
    return total;
}

// ── burst: a queue grows while idle workers steal from it ───────────────────

#define BURST 200000

static _Atomic(int32_t) _burst_left, _burst_total;
static object_t*        _burst_task;

static object_t* burst_run(object_t* self, object_t* completed) {
    (void)completed;
    atomic_fetch_add(&_burst_total, ((capture_t*)self)->seed);
    if (atomic_fetch_sub(&_burst_left, 1) == 1) {
        ((value_task_t*)_burst_task)->value = atomic_load(&_burst_total);
        task_complete(_burst_task);
    }
    return NULL;
}

static result_t burst(int32_t items, int32_t seed, int32_t grain) {
    object_t* task = object_new((vtable_t*)&value_task_vtable, false);
    task_init(task);
    GC_ROOT_STORE(_burst_task, 1, task);
    atomic_store(&_burst_total, 0);
    atomic_store(&_burst_left, items);
    for (int32_t item = 0; item < items; ++item) {
        GC_SAFE_POINT();
        capture_t* capture = object_new(capture_vtable, false);
        capture->grain = grain;
        capture->seed = seed + item % 7;
        future_post((fun_t){ .f = (void*)burst_run, .o = capture });
    }
    return (result_t){ .task = task };
}

static int32_t burst_plain(int32_t items, int32_t seed, int32_t grain) {
    (void)grain;
    int32_t total = 0;
    for (int32_t item = 0; item < items; ++item)
        total = add(total, seed + item % 7);
    return total;
}

// ── Running them ────────────────────────────────────────────────────────────

typedef struct {
    const char* name;
    result_t (*run)(int32_t size, int32_t seed, int32_t grain);
    int32_t  (*plain)(int32_t size, int32_t seed, int32_t grain);
    int32_t  size, grain;
} load_t;

static const load_t loads[] = {
    { "tree, no work",      tree,    tree_plain,      14,     0 },
    { "tree, medium work",  tree,    tree_plain,       8,  5000 },
    { "loop, no work",      loop,    loop_plain,    2000,     0 },
    { "loop, uneven work",  loop,    loop_plain,      64, -5000 },
    { "callers, 1000 deep", callers, callers_plain, 1000,     0 },
    { "burst",              burst,   burst_plain,  BURST,     0 },
};
#define LOAD_COUNT ((int)(sizeof loads / sizeof loads[0]))
#define REPEATS 5

static fun_t _continuation;
static int   _load = 0, _repeat = 0, _failures = 0;

static void check(int32_t total) {
    const load_t* load = &loads[_load];
    int32_t expected = load->plain(load->size, _repeat, load->grain);
    if (total != expected) {
        printf("  %-22s FAIL: expected %d, got %d\n", load->name, expected, total);
        ++_failures;
    }
    if (++_repeat == REPEATS) {
        printf("  %-22s done\n", load->name);
        fflush(stdout);
        _repeat = 0;
        ++_load;
    }
}

static void drive_resume(object_t* self, object_t* completed);

// Runs until a load suspends; its completion comes back through drive_resume.
static void drive(void) {
    while (_load < LOAD_COUNT) {
        const load_t* load = &loads[_load];
        result_t result = load->run(load->size, _repeat, load->grain);
        if (result.task) {   // complete already, or not yet: registering takes either
            task_on_complete(result.task, (fun_t){ .f = (void*)drive_resume, .o = NULL });
            return;
        }
        check(value_of(result));
    }
    ((void(*)(object_t*, object_t*))_continuation.f)(_continuation.o, integer_from_int32(_failures != 0));
}

static void drive_resume(object_t* self, object_t* completed) {
    (void)self;
    check(value_of((result_t){ .task = completed }));
    drive();
}

static void entrypoint(object_t* self, fun_t continuation) {
    (void)self;
    _continuation = continuation;
    drive();
}

static roots_declaration_func_t _previous_roots;
static void declare_roots(void(*declare)(object_t**)) {
    _previous_roots(declare);
    declare(&_burst_task);
}

int main(void) {
    value_task_vtable.object_pointer_locations = ((vtable_t*)&TASK_VTABLE)->object_pointer_locations;
    _previous_roots = add_roots_declaration_func(declare_roots);
    thread_start(entrypoint);
}
