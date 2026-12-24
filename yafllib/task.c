
#include "yafl.h"
#include "io_internal.h"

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

// A frame that a worker keeps for reuse: an object with no fields.
EXPORT struct task_vtable FREE_FRAME_VTABLE = {
    .object_size              = GC_SLOT_SIZE,
    .array_el_size            = 0,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 1,
    .name                     = "free_frame",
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
    task->thread_id   = (int16_t)thread_current_id();
    task->frame_slots = 0;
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
    task_chain_visible();   // `callback` may lead to its frames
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


// ── suspending, and going on (yafl.h) ────────────────────────────────────────

// No frame of this size is kept, or a cycle is marking.
EXPORT void* frame_alloc(size_t size) {
    return object_alloc_fast_raw(size, true);
}


// Before anything other threads can see leads to the chain. Its newest frame is
// the only one that nobody awaits, so the only one whose state has to change:
// from here on, whoever comes to await it races with its completion.
HIDDEN void task_chain_visible(void) {
    task_t* top = yafl_worker.top;
    if (top != NULL) {
        yafl_worker.top = NULL;
        if (atomic_load_explicit(&top->state, memory_order_relaxed) == TASK_PRIVATE)
            atomic_store_explicit(&top->state, TASK_PENDING, memory_order_relaxed);
    }
}


EXPORT object_t* task_announce(void) {
    task_chain_visible();
    fun_t leaf = yafl_worker.leaf;
    if (leaf.f != NULL) {
        yafl_worker.leaf = (fun_t){ NULL, NULL };
        thread_fork(leaf);
    }
    io_job_t* job = yafl_worker.leaf_job;
    if (job != NULL) {
        yafl_worker.leaf_job = NULL;
        _io_enqueue(job);
    }
    return NULL;
}


HIDDEN void task_await_job(io_job_t* job) {
    task_announce();   // not reached with one pending: the compiler has announced it
    atomic_store_explicit(&job->task.state, TASK_PRIVATE, memory_order_relaxed);
    yafl_worker.leaf_job = job;
    yafl_worker.top = (task_t*)job;
}


EXPORT object_t* task_suspend(object_t* self, fun_t resume) {
    task_t* awaited = (task_t*)self;
    task_t* frame   = (task_t*)resume.o;
    bool    private = atomic_load_explicit(&frame->state, memory_order_relaxed) == TASK_PRIVATE;

    // The next link of the chain. Plain stores: no other thread can see
    // `awaited`. The collector is owed nothing: the field was NULL, and if this
    // thread's root scan is still to come, it finds the chain from its leaf.
    if (LIKELY(atomic_load_explicit(&awaited->state, memory_order_relaxed) == TASK_PRIVATE)) {
        awaited->callback.o = resume.o;
        awaited->callback.f = resume.f;
        atomic_store_explicit(&awaited->state, TASK_CALLBACK, memory_order_relaxed);
        yafl_worker.top = private ? frame : NULL;
        return NULL;
    }

    // A chain begins, at a fork.
    if (awaited == &_yielded) {
        task_announce();   // not reached with one pending: the compiler has announced it
        yafl_worker.leaf = resume;
        yafl_worker.top  = private ? frame : NULL;
        return NULL;
    }

    // Other threads can see `awaited`, and so `frame` once it is registered.
    if (private)
        atomic_store_explicit(&frame->state, TASK_PENDING, memory_order_relaxed);
    return task_on_complete(self, resume);
}


// Nobody has asked for the result yet. What the function captured must not live
// as long as its result may: the frame becomes a plain task of its result's
// type, which its class extends. While a cycle marks, the fields that go are
// part of the snapshot, so they are shaded.
static void _drop_captured(task_t* frame) {
    vtable_t* vtable = object_get_vtable((object_t*)frame);
    vtable_t* plain  = vtable->implements_array[0];
    if (frame->frame_slots == 0 || plain == NULL)
        return;
    if (UNLIKELY(gc_write_barrier_requested)) {
        _gc_write_barrier2((object_t**)frame, (ptr_mask_t)vtable->object_pointer_locations);
        object_t** elements = (object_t**)((char*)frame + vtable->object_size);
        int32_t    length   = *(int32_t*)((char*)frame + vtable->array_len_offset);
        for (int32_t index = 0; index < length; ++index)
            _gc_write_barrier2(&elements[index], 1);
    }
    frame->type = vtable_tag(plain);
}

static NOINLINE void _finish_slowly(task_t* frame) {
    int32_t state = atomic_load_explicit(&frame->state, memory_order_relaxed);
    if (state == TASK_PRIVATE) {
        // Started by its caller on the caller's own stack, and never suspended.
        atomic_store_explicit(&frame->state, TASK_COMPLETE, memory_order_relaxed);
        if (yafl_worker.top == frame)
            yafl_worker.top = NULL;
        return;
    }
    if (state == TASK_PENDING) {
        _drop_captured(frame);
        // Races with a registration (task_on_complete).
        if (atomic_exchange(&frame->state, TASK_COMPLETE) == TASK_PENDING)
            return;
    } else {
        atomic_store_explicit(&frame->state, TASK_COMPLETE, memory_order_release);
    }
    thread_work_next((object_t*)frame);
}

EXPORT void task_finish(object_t* unused, object_t* self) {
    (void)unused;
    task_t* frame = (task_t*)self;
    // Once a function is registered, only this thread goes on using the frame.
    // Through the dispatcher when the collector wants a safe point, or where a
    // C compiler has made calls of these jumps and the stack grows.
    if (LIKELY(atomic_load_explicit(&frame->state, memory_order_acquire) == TASK_CALLBACK)
            && LIKELY(atomic_load_explicit(&gc_alloc_tl.safe_point_request, memory_order_relaxed) == 0)
            && LIKELY((char*)__builtin_frame_address(0) > yafl_worker.deep)) {
        atomic_store_explicit(&frame->state, TASK_COMPLETE, memory_order_relaxed);
        fun_t next = frame->callback;
        ((void(*)(object_t*, object_t*))next.f)(next.o, self);
        return;
    }
    _finish_slowly(frame);
}
