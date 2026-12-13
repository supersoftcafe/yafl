
#include "yafl.h"
#include <pthread.h>


// The gate every compiler-emitted `lazy_fetch$<T>` takes before running a
// stub's initialiser (the flag's states are in yafl.h, lazy_thunk_t). Both are
// foreign functions to the compilers: lazy_acquire may suspend — its None result
// is the task pointer alone, NULL when the caller may go on — and lazy_release
// is [sync].

#define LAZY_DONE ((object_t*)1)


// ── Parked waiters, and the deadlock they can make ───────────────────────────
// A caller that finds the gate held parks on a waiter task, which the holder
// completes in lazy_release. If the holder is itself waiting, through any
// chain of tasks, on that caller, nobody ever completes the waiter. The
// compilers cannot rule it out: whether a `[lazy]` value forces itself can
// depend on data (check() rejects only a cycle that holds on every path).
//
// Finding it is a last resort, and costs the program nothing until a force
// actually parks. Each waiter is made a `lazy_wait_t` and put on a registry; a
// worker about to sleep (thread.c) calls lazy_deadlock_check, which walks, from
// every parked waiter, what has to complete before the waiter's continuation
// can run:
//
//   task -> the frame that registered on it (callback.o, an async state
//           object whose type name ends in `$state`) -> that frame's own task
//           (its second word, my_task)
//   a holder frame -> also every waiter on its stub, which its release
//           completes. The holder is the frame of `lazy_init$<T>`, the
//           function that runs a stub's initialiser; frames are told by the
//           function that resumes them (callback.f), since frames of different
//           functions with one layout share a type, and its name. The
//           compilers hand the runtime those functions (lazy_register_holders).
//
// A task met twice on one path is a cycle, and every task on it is pending, so
// none can ever complete: a real deadlock. The walk needs no quiet moment. A
// frame is blocked only once it has suspended, and suspending registers its
// link, so the links of a finished cycle exist; one still being formed is only
// a cycle missed until the next check, never one that is wrongly found.
//
// The registry is a stack of waiters (root `_waiting`), pushed by
// lazy_acquire. Completed ones stay on it until a check, the only remover,
// unlinks them.

typedef struct lazy_wait {
    task_t                        task;         // first: a waiter is a task
    _Atomic(struct lazy_wait*)    registered;   // the next waiter on the registry
} lazy_wait_t;

VTABLE_DECLARE_STRUCT(lazy_wait_vtable, 0);
HIDDEN struct lazy_wait_vtable LAZY_WAIT_VTABLE = {
    .object_size              = sizeof(lazy_wait_t),
    .array_el_size            = 0,
    .object_pointer_locations = maskof(lazy_wait_t, .task.callback.o)
                              | maskof(lazy_wait_t, .task.next)
                              | maskof(lazy_wait_t, .registered),
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 1,
    .name                     = "lazy_wait",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

static _Atomic(lazy_wait_t*) _waiting;

EXPORT void declare_roots_lazy(void(*declare)(object_t**)) {
    declare((object_t**)&_waiting);
}

static pthread_mutex_t _check_lock = PTHREAD_MUTEX_INITIALIZER;
static void _prune(void);

// Completed waiters stay on the registry until a check unlinks them, and a
// program whose workers never go idle never checks: every this many waiters
// the one that makes it prunes, so the registry stays near the size of what is
// parked.
#define PRUNE_EVERY 1024
static _Atomic(uint32_t) _registered_count;

// A waiter, already on the registry: a check may meet it before the caller has
// queued it on the stub or registered its continuation, and skips it then.
EXPORT object_t* lazy_wait_create(void) {
    lazy_wait_t* waiter = (lazy_wait_t*)object_create((vtable_t*)&LAZY_WAIT_VTABLE);
    task_init((object_t*)waiter);
    lazy_wait_t* expected = atomic_load(&_waiting);
    do {
        atomic_store(&waiter->registered, expected);   // not yet visible: a plain store
    } while (!GC_CAS(_waiting, &expected, waiter));
    if (atomic_fetch_add(&_registered_count, 1) % PRUNE_EVERY == PRUNE_EVERY - 1
            && pthread_mutex_trylock(&_check_lock) == 0) {
        _prune();
        pthread_mutex_unlock(&_check_lock);
    }
    return (object_t*)waiter;
}

#ifdef YAFL_LAZY_DEADLOCK_PROBE
// Test-only: how many waiters the registry holds.
int lazy_test_registry_size(void) {
    int size = 0;
    for (lazy_wait_t* waiter = atomic_load(&_waiting); waiter != NULL; waiter = atomic_load(&waiter->registered))
        ++size;
    return size;
}
#endif


EXPORT bool lazy_enqueue_waiter(object_t* flag_field, object_t* waiter_obj) {
    _Atomic(object_t*)* flag = (_Atomic(object_t*)*)flag_field;
    task_t* waiter = (task_t*)waiter_obj;
    object_t* expected = atomic_load(flag);
    do {
        if (expected == NULL || expected == LAZY_DONE)
            return false;
        // `waiter` is not yet visible, so its link is a plain store; what it
        // links, the head the CAS displaces, GC_CAS shades before the CAS:
        // the displaced head's only edge moves from the stub's flag — which
        // this cycle may already have scanned — onto `waiter->next`, and
        // `waiter` may already be marked without ever being SCANNED
        // (allocated black, or just published). GC_CAS also publishes a
        // GLOBAL stub's flag, a declared root, once the CAS lands: the
        // caller keeps only the tagged task, which the collector does not
        // see, leaving the flag the waiter's only reference (test_gc_lazy_step).
        atomic_store(&waiter->next, expected == LAZY_HELD ? NULL : (task_t*)expected);
    } while (!GC_CAS(*flag, &expected, waiter_obj));
#ifdef YAFL_LAZY_RACE_PROBE
    // Test-only hook (tests/test_lazy_runner.c), compiled into that target
    // alone: called once `waiter` is published, where the holder can release
    // — completing it — before this caller returns.
    { extern void lazy_test_race_probe(object_t*); lazy_test_race_probe(flag_field); }
#endif
    return true;
}


EXPORT object_t* lazy_acquire(object_t* self, object_t* flag_field) {
    (void)self;
    _Atomic(object_t*)* flag = (_Atomic(object_t*)*)flag_field;
    object_t* waiter = NULL;
    for (;;) {
        object_t* expected = atomic_load(flag);
        if (expected == LAZY_DONE)
            return NULL;
        // Free: this caller holds the gate and runs the initialiser. The
        // marker is a scalar, so the CAS owes the collector nothing.
        if (expected == NULL) {
            if (atomic_compare_exchange_weak(flag, &expected, LAZY_HELD))
                return NULL;
            continue;
        }
        // Held: queue a waiter and suspend on it. Allocated once, on the first
        // pass that needs it; one left over when the gate completes meanwhile
        // is garbage like any other. Completed already, by a release since the
        // enqueue, its continuation is simply queued at once (task_on_complete).
        if (waiter == NULL)
            waiter = lazy_wait_create();
        if (lazy_enqueue_waiter(flag_field, waiter))
            return (object_t*)((uintptr_t)waiter | PTR_TAG_TASK);
    }
}


EXPORT object_t* lazy_release(object_t* self, object_t* flag_field) {
    (void)self;
    // The value is stored before this exchange, which publishes it: a reader
    // that sees LAZY_DONE (lazy_global_init_complete, with its acquire fence)
    // reads the value after. Both exchanges DELETE a reference — the stub's
    // edge to the chain, a waiter's edge to the next — so both owe the
    // snapshot barrier, as any overwrite does: during a cycle, a chain
    // reachable at the snapshot through a stub not yet scanned would otherwise
    // live on only in this thread's locals, which its root scan may already
    // have passed, and be freed mid-walk. GC_EXCHANGE pays it.
    object_t* head = GC_EXCHANGE(*(_Atomic(object_t*)*)flag_field, LAZY_DONE);
    task_t*   w    = head == LAZY_HELD ? NULL : (task_t*)head;
    while (w) {
        task_t* next = (task_t*)GC_EXCHANGE(w->next, NULL);
        task_complete_deferred((object_t*)w);
        w = next;
    }
    return NULL;
}


// `[future]` bind-time spawn: post a worker task whose callback is the
// compiler-emitted per-type runner (`future_run$<T>`) bound to the stub —
// the runner calls `lazy_fetch$<T>` and discards, so taking the gate
// evaluates the thunk on the worker and releases the waiters, while finding
// it held or done is harmless (the readers own the protocol either way).
// Round-robin across workers like future_yield, since the point is running
// elsewhere. When the
// pool is not accepting, do nothing: the binding degrades to exactly [lazy]
// — the first reader evaluates in place.
EXPORT object_t* future_post(fun_t cb) {
    if (thread_work_accepting()) {
        object_t* task = task_create(NULL);
        task_on_complete(task, cb);   // PENDING -> CALLBACK, fired when popped
        thread_work_post_parallel(task);
    }
    return NULL;
}


// ── The check ────────────────────────────────────────────────────────────────

static bool _has_prefix(const char* text, const char* prefix) {
    return strncmp(text, prefix, strlen(prefix)) == 0;
}

static bool _has_suffix(const char* text, const char* suffix) {
    size_t length = strlen(text), tail = strlen(suffix);
    return length >= tail && strcmp(text + length - tail, suffix) == 0;
}

// The name of the type of the heap object a reference word names, or NULL when
// the word is not one (null, or a tagged scalar).
static const char* _type_name(object_t* word) {
    if (word == NULL || !PTR_IS_OBJECT(word))
        return NULL;
    return object_get_vtable(word)->name;
}

// An async state frame is `<fn>$state`: its header is (vtable, my_task).
static bool _is_frame(object_t* word) {
    const char* name = _type_name(word);
    return name != NULL && _has_suffix(name, "$state");
}

static bool _is_task_object(object_t* word) {
    const char* name = _type_name(word);
    return name != NULL && (_has_prefix(name, "task") || strcmp(name, "lazy_wait") == 0);
}

// The functions that resume the frames of stub initialisers, as the compiled
// program hands them over before any worker starts.
static const void* const* _holders;
static size_t             _holder_count;

EXPORT void lazy_register_holders(const void* const* resumes, size_t count) {
    _holders      = resumes;
    _holder_count = count;
}

static bool _is_holder(fun_t callback) {
    for (size_t index = 0; index < _holder_count; ++index)
        if (_holders[index] == (const void*)callback.f) return true;
    return false;
}

// The frame that will run when `task` completes, or NULL.
static object_t* _continuation_of(task_t* task) {
    if (atomic_load(&task->state) != TASK_CALLBACK)
        return NULL;
    object_t* frame = task->callback.o;
    return _is_frame(frame) ? frame : NULL;
}

// The stub whose initialiser a holder frame is running: the one pointer it
// holds that is a `Lazy$<T>`.
static lazy_thunk_t* _stub_of(object_t* frame) {
    vtable_t* vtable = object_get_vtable(frame);
    object_t** words = (object_t**)frame;
    size_t fixed = vtable->object_size / sizeof(object_t*);
    for (size_t slot = 0; slot < fixed; ++slot) {
        bool mapped = slot < 64 ? (vtable->object_pointer_locations >> slot) & 1
                                : vtable->object_pointer_masks
                                  && (vtable->object_pointer_masks[slot / 64] >> (slot % 64)) & 1;
        const char* held = mapped ? _type_name(gc_ref(words[slot])) : NULL;
        if (held != NULL && _has_prefix(held, "Lazy$"))
            return (lazy_thunk_t*)words[slot];
    }
    if (vtable->array_len_offset != 0) {
        uint32_t length = *(uint32_t*)((char*)frame + vtable->array_len_offset);
        object_t** array = (object_t**)((char*)frame + vtable->object_size);
        for (uint32_t index = 0; index < length; ++index) {
            const char* held = _type_name(gc_ref(array[index]));
            if (held != NULL && _has_prefix(held, "Lazy$"))
                return (lazy_thunk_t*)array[index];
        }
    }
    return NULL;
}

#define WALK_LIMIT 4096

typedef struct {
    task_t* path[WALK_LIMIT];     // the tasks being walked, outermost first
    task_t* done[WALK_LIMIT];     // the tasks walked out of, none of them on a cycle
    int     depth, finished;
    int     cycle;                // where on the path the cycle begins
} walk_t;

static bool _on(task_t** tasks, int count, task_t* task) {
    for (int index = 0; index < count; ++index)
        if (tasks[index] == task) return true;
    return false;
}

static bool _walk(walk_t* walk, task_t* task);

// A waiter chain, as lazy_release walks it: tasks linked by `next`, ending at
// NULL, behind a flag that is LAZY_HELD, LAZY_DONE or the first waiter.
static bool _walk_waiters(walk_t* walk, lazy_thunk_t* stub) {
    object_t* flag = (object_t*)atomic_load(&stub->flag);
    if (flag == NULL || flag == LAZY_DONE || flag == LAZY_HELD)
        return false;
    for (task_t* waiter = (task_t*)flag; waiter != NULL; waiter = atomic_load(&waiter->next))
        if (_walk(walk, waiter)) return true;
    return false;
}

static bool _walk(walk_t* walk, task_t* task) {
    if (_on(walk->path, walk->depth, task)) {
        for (walk->cycle = 0; walk->path[walk->cycle] != task; ++walk->cycle) {}
        return true;
    }
    if (_on(walk->done, walk->finished, task) || walk->depth == WALK_LIMIT)
        return false;
    walk->path[walk->depth++] = task;
    object_t* frame = _continuation_of(task);
    if (frame != NULL) {
        object_t* own = ((object_t**)frame)[1];
        if (_is_task_object(own) && _walk(walk, (task_t*)own)) return true;
        lazy_thunk_t* stub = _is_holder(task->callback) ? _stub_of(frame) : NULL;
        if (stub != NULL && _walk_waiters(walk, stub)) return true;
    }
    --walk->depth;
    if (walk->finished < WALK_LIMIT)
        walk->done[walk->finished++] = task;
    return false;
}

// Frames of different functions with one layout share a type and its name, so
// a name says what the frame holds, not which function it is: the holders are
// the one kind told apart, by their resume function.
static void _report(walk_t* walk) {
#ifdef YAFL_LAZY_DEADLOCK_PROBE
    // Test-only hook (tests/test_lazy_deadlock.c), compiled into that target
    // alone: told the cycle's length instead of exiting.
    { extern void lazy_test_deadlock_probe(int); lazy_test_deadlock_probe(walk->depth - walk->cycle); }
#else
    fprintf(stderr, "yafl: deadlock: a lazy value cannot be computed, because computing it waits for itself\n");
    for (int index = walk->cycle; index < walk->depth; ++index) {
        task_t* task = walk->path[index];
        object_t* frame = _continuation_of(task);
        if (frame != NULL && _is_holder(task->callback))
            fprintf(stderr, "  initialising a lazy value\n");
        else
            fprintf(stderr, "  waiting in a frame of type %s\n", frame != NULL ? object_get_vtable(frame)->name : "-");
    }
    fflush(stderr);
    exit(1);
#endif
}

static bool _completed(lazy_wait_t* waiter) {
    return atomic_load(&waiter->task.state) == TASK_COMPLETE;
}

// Unlink the completed waiters. Only a check removes, so only the head races
// (with a push); an interior link has no other writer.
static void _prune(void) {
    for (;;) {
        lazy_wait_t* head = atomic_load(&_waiting);
        if (head == NULL || !_completed(head)) break;
        lazy_wait_t* expected = head;
        if (GC_CAS(_waiting, &expected, atomic_load(&head->registered))) continue;
    }
    for (lazy_wait_t* before = atomic_load(&_waiting); before != NULL; ) {
        lazy_wait_t* waiter = atomic_load(&before->registered);
        if (waiter != NULL && _completed(waiter))
            GC_STORE_MUTABLE_IN(before, before->registered, 1, atomic_load(&waiter->registered));
        else
            before = waiter;
    }
}

// Called by a worker that has found nothing to run and is about to sleep: the
// moment a program that has deadlocked has nothing left to do. A program with
// no parked waiter pays one load.
EXPORT void lazy_deadlock_check(void) {
    if (atomic_load_explicit(&_waiting, memory_order_relaxed) == NULL)
        return;
    if (pthread_mutex_trylock(&_check_lock) != 0)
        return;
    _prune();
    walk_t* walk = malloc(sizeof(walk_t));
    if (walk != NULL) {
        for (lazy_wait_t* waiter = atomic_load(&_waiting); waiter != NULL; waiter = atomic_load(&waiter->registered)) {
            walk->depth = walk->finished = 0;
            if (!_completed(waiter) && _walk(walk, &waiter->task))
                _report(walk);
        }
        free(walk);
    }
    pthread_mutex_unlock(&_check_lock);
}
