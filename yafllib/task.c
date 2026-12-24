
#include "yafl.h"

// Task states (TASK_PENDING … TASK_YIELDED) are in yafl.h.

VTABLE_DECLARE_STRUCT(task_vtable, 0);
EXPORT struct task_vtable TASK_VTABLE = {
    .object_size              = sizeof(task_t),
    .array_el_size            = 0,
    .object_pointer_locations = maskof(task_t, .callback.o)
                              | maskof(task_t, .next),
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 1,
    .name                     = "task",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

EXPORT struct task_vtable TASK_OBJ_VTABLE = {
    .object_size              = sizeof(task_obj_t),
    .array_el_size            = 0,
    .object_pointer_locations = maskof(task_obj_t, .callback.o)
                              | maskof(task_obj_t, .next)
                              | maskof(task_obj_t, .result),
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 1,
    .name                     = "task_obj",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

// A String result: its GC word is result.head.
EXPORT struct task_vtable TASK_STR_VTABLE = {
    .object_size              = sizeof(task_str_t),
    .array_el_size            = 0,
    .object_pointer_locations = maskof(task_str_t, .callback.o)
                              | maskof(task_str_t, .next)
                              | maskof(task_str_t, .result.head),
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 1,
    .name                     = "task_str",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

// A thread that is not a worker has no deque, and so no room for forks.
static _Atomic(uint8_t) _no_deque = DEQUE_FULL;
EXPORT thread_local _Atomic(uint8_t)* yafl_worker_note = &_no_deque;
EXPORT thread_local worker_t yafl_worker;

// Compiler-facing vtable aliases (obj_task, obj_task_obj, obj_task_str) are defined as
// macros in yafl.h so they expand to constant expressions usable inside
// VTABLE_IMPLEMENTS' static initializer.


// Fire a queued task's callback exactly once. This is the WORKER LOOP's
// entry — continuations only ever run from a clean dispatch frame. Keying on
// callback presence (not task state) lets one queue carry both spawned tasks
// (callback = the body) and deferred completions (state already COMPLETE).
HIDDEN void _task_fire(void* self) {
    task_t* task = (task_t*)self;
    // Release is enough: nothing here has to be ordered before a later load.
    atomic_store_explicit(&task->state, TASK_COMPLETE, memory_order_release);
    fun_t cb = task->callback;
    if (cb.f) {
        // Single-fire: clear the stored copy before invoking. A fired
        // callback left in place RETAINS the whole continuation graph (the
        // state object, its captured locals, and through them every
        // intermediate structure the suspended function ever held —
        // observed: a returned function's state object keeping two
        // 480k-cell lists alive for the process lifetime).
        GC_STORE_MUTABLE_IN(task, task->callback, 1, (fun_t){ NULL, NULL });
        ((object_t*(*)(object_t*,object_t*))cb.f)(cb.o, (object_t*)task);
    }
}


// All task_t subclasses must initialise through here to ensure thread_id is set.
EXPORT object_t* task_init(object_t* self) {
    task_t* task = (task_t*)self;
    // A new task is this thread's alone: whatever publishes it (a queue, a
    // frame, a return) orders these stores, so they need no order themselves.
    atomic_store_explicit(&task->state, TASK_PENDING, memory_order_relaxed);
    task->thread_id = thread_current_id();
    atomic_store_explicit(&task->next, (task_t*)NULL, memory_order_relaxed);
    return NULL;
}


EXPORT object_t* task_create(object_t* self) {
    (void)self;
    object_t* task = object_create((vtable_t*)&TASK_VTABLE);
    task_init(task);
    return task;
}


EXPORT object_t* task_obj_create(object_t* self) {
    (void)self;
    task_obj_t* task = (task_obj_t*)object_create((vtable_t*)&TASK_OBJ_VTABLE);
    task_init((object_t*)task);
    GC_STORE_MUTABLE_IN(task, task->result, 1, NULL);   // object_create zeroed it; mark-old is a no-op but keeps every store uniform
    return (object_t*)task;
}


EXPORT object_t* task_str_create(object_t* self) {
    (void)self;
    task_str_t* task = (task_str_t*)object_create((vtable_t*)&TASK_STR_VTABLE);
    task_init((object_t*)task);   // object_create zeroed result: None
    return (object_t*)task;
}


EXPORT object_t* task_complete(object_t* self) {
    task_t* task = (task_t*)self;
    int32_t old = atomic_exchange(&task->state, TASK_COMPLETE);
    // DEFERRED resumption: the continuation is queued, never called nested
    // inside the completer's frame. A synchronous cascade keeps the entire
    // await-resumption ancestry alive on the C stack — every ancestor's
    // callback locals (state objects, and everything they captured) become
    // conservatively pinned for as long as the continuation runs, and a
    // deep chain can overflow the stack outright. Suspensions go through
    // the queue; so do resumptions. (Exchange BEFORE post closes the lost
    // wake-up race the old load-then-store deferred path had: an awaiter
    // registering concurrently either sees COMPLETE and posts itself, or
    // its CALLBACK state is seen here.)
    if (old == TASK_CALLBACK)
        thread_work_next(self);
    return NULL;
}


// Like task_complete, for a caller that goes on with work of its own
// (lazy_release): the continuation goes where another worker can take it.
EXPORT object_t* task_complete_deferred(object_t* self) {
    if (atomic_exchange(&((task_t*)self)->state, TASK_COMPLETE) == TASK_CALLBACK)
        thread_work_post(self);
    return NULL;
}


// What future_yield answers: complete, and the same for every fork, so making
// a fork allocates nothing.
static task_t _yielded __attribute__((aligned(GC_ALLOC_GRANULE))) = {
    .type = VTABLE_TAG_CONST(&TASK_VTABLE), .state = TASK_YIELDED };

HIDDEN object_t* task_yielded(void) {
    return (object_t*)&_yielded;
}


// Store a continuation into `task`, a word at a time. Copied whole, gcc spills
// the two registers it arrives in and reloads them as one vector, which no
// store buffer can forward: a stall of about 20 ns on every call.
static inline void _set_callback(task_t* task, fun_t callback) {
    GC_WRITE_BARRIER_IN(task, task->callback, 1);
    task->callback.o = callback.o;
    task->callback.f = callback.f;
}


EXPORT object_t* task_on_complete(object_t* self, fun_t callback) {
    task_t* task = (task_t*)self;
    // The one yielded task stands for every fork: the continuation is all
    // there is to one, and the deque holds it by value.
    if (task == &_yielded) {
        thread_fork(callback);
        return NULL;
    }
    // Publishes the continuation: once the caller suspends, the task's
    // callback.o is the only reference to that continuation state, and the
    // task may be one this cycle never scans (born after its thread's root
    // scan). The value is shaded, not the field, as the task may have
    // completed, and cleared it, by now. It needs no fence after the store: if
    // the flag reads down here, this thread has yet to acknowledge the cycle,
    // and none scans before it has (THE OPENING HANDSHAKE, object.c).
    _set_callback(task, callback);
    int32_t expected = TASK_PENDING;
    bool registered = atomic_compare_exchange_strong(&task->state, &expected, TASK_CALLBACK);
    GC_MARK_SEEN(callback.o);
    if (registered)
        return NULL;
    // Task already complete: defer all the same — running the continuation
    // here would nest it in the REGISTRANT's frames with the same pinned
    // ancestry problem as a completion-side cascade.
    thread_work_post(self);
    return NULL;
}


// A `[future]` function's first step: hand the rest of the body to a worker.
// The returned task is already complete, so the caller suspends on it and
// returns its own task; registering the continuation (task_on_complete) puts
// it on this worker's deque, where any idle worker can steal it. When the pool
// is not accepting, the body runs in place: NULL is an ordinary sync None.
EXPORT object_t* future_yield_slowly(void) {
    if (!thread_fork_wanted())
        return NULL;
    return (object_t*)((uintptr_t)&_yielded | PTR_TAG_TASK);
}
