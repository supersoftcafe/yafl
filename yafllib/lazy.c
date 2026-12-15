
#include "yafl.h"
#include <pthread.h>


// The gate every compiler-emitted `lazy_fetch$<T>` takes before running a
// stub's initialiser (the flag's states are in yafl.h, lazy_thunk_t). Both are
// foreign functions to the compilers: lazy_acquire may suspend — its None result
// is the task pointer alone, NULL when the caller may go on — and lazy_release
// is [sync].

#define LAZY_DONE ((object_t*)1)

static object_t* lazy_wait_create(object_t* flag_field);
static void      lazy_wait_register(object_t* waiter);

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
            waiter = lazy_wait_create(flag_field);
#ifdef YAFL_LAZY_DEADLOCK_PROBE
        // Test-only hook (tests/test_lazy_deadlock.c): the window in which the
        // holder can release before this waiter is queued.
        { extern void lazy_test_before_enqueue(object_t*); lazy_test_before_enqueue(flag_field); }
#endif
        if (lazy_enqueue_waiter(flag_field, waiter)) {
            // Registered only once it is a waiter: one the gate never took
            // would stay pending, and on the registry, for good.
            lazy_wait_register(waiter);
            return (object_t*)((uintptr_t)waiter | PTR_TAG_TASK);
        }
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


// ── A lazy value that waits for itself ──────────────────────────────────────
// A caller that finds the gate held parks on a waiter, which the holder
// completes in lazy_release. If the holder is waiting, through any chain of
// tasks, on that same caller, the waiter is never completed and the program
// hangs. The compilers cannot rule it out: whether an initialiser forces its
// own value can depend on data (check() rejects only a cycle on every path).
//
// Finding it is a last resort, and costs nothing until a force parks. Each
// parked waiter is a `lazy_wait`, kept on a registry. A worker with nothing to
// run calls lazy_deadlock_check before it sleeps.
//
// The check reads only what suspension writes anyway; nothing extra is passed
// or stored on any call:
//   * a task's continuation: `callback`, which task_on_complete stores. Its
//     `o` is the suspended frame, an async state object (a type whose name
//     ends in `$state`), and the frame's second word is the frame's own task,
//     `my_task` (async_lower's state object header);
//   * whether that frame is running a stub's initialiser: then `callback.f` is
//     a `lazy_initialise$<T>$async`, which the compiled program registers
//     (lazy_register_holders). Frames of different functions with one layout
//     share a state type, so a frame cannot be told by its type.
// Following continuation and own task from a waiter climbs its flow: the
// frames that cannot finish before the waiter is completed. Every stub held by
// a frame on that climb cannot complete before the waiter does.
//
// So the check is a fixed point over the parked waiters. A waiter is resolved
// once nothing that its stub's completion needs is an unresolved waiter's flow;
// each round resolves every waiter no unresolved flow climbs through the holder
// of. Those left when a round resolves none wait, around a cycle, on one
// another: every link read is a "cannot finish before", so the cycle is real.
// A link not formed yet only delays the finding; a frame is blocked only once
// it has suspended, and suspending stores its link.
//
// The check's state lives in the waiters, and the climbs are walks along
// links: no allocation, no recursion and no limit.

typedef struct lazy_wait {
    task_t                     task;         // first: a waiter is a task
    _Atomic(struct lazy_wait*) registered;   // the next waiter on the registry
    object_t*                  stub;         // the stub it waits on
    int32_t                    unresolved;   // the check's, under _check_lock
    int32_t                    blocked;      // the check's, under _check_lock
} lazy_wait_t;

VTABLE_DECLARE_STRUCT(lazy_wait_vtable, 0);
HIDDEN struct lazy_wait_vtable LAZY_WAIT_VTABLE = {
    .object_size              = sizeof(lazy_wait_t),
    .array_el_size            = 0,
    .object_pointer_locations = maskof(lazy_wait_t, .task.callback.o)
                              | maskof(lazy_wait_t, .task.next)
                              | maskof(lazy_wait_t, .registered)
                              | maskof(lazy_wait_t, .stub),
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = 0,
    .is_mutable               = 1,
    .name                     = "lazy_wait",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};


// ── The registry ─────────────────────────────────────────────────────────────
// A stack of waiters (root `_waiting`), pushed once each is queued on its
// stub. Completed waiters are unlinked under _check_lock: by each check, and
// every PRUNE_EVERY registrations, so a program whose workers never go idle
// does not keep them.

static _Atomic(lazy_wait_t*) _waiting;
static pthread_mutex_t       _check_lock = PTHREAD_MUTEX_INITIALIZER;
static _Atomic(uint32_t)     _registered_count;

#define PRUNE_EVERY 1024

EXPORT void declare_roots_lazy(void(*declare)(object_t**)) {
    declare((object_t**)&_waiting);
}

// The stub a gate belongs to: the flag is its second word.
static object_t* _stub_of_flag(object_t* flag_field) {
    return (object_t*)((char*)flag_field - offsetof(lazy_thunk_t, flag));
}

static object_t* lazy_wait_create(object_t* flag_field) {
    lazy_wait_t* waiter = (lazy_wait_t*)object_create((vtable_t*)&LAZY_WAIT_VTABLE);
    task_init((object_t*)waiter);
    waiter->stub = _stub_of_flag(flag_field);   // not yet visible: a plain store
    return (object_t*)waiter;
}

static bool _completed(lazy_wait_t* waiter) {
    return atomic_load(&waiter->task.state) == TASK_COMPLETE;
}

// Unlink the completed waiters, under _check_lock. Only the head races, with a
// push; an interior link has no other writer. An unlinked waiter drops its own
// link, so one still referenced elsewhere keeps nothing after it alive.
static void _prune(void) {
    for (;;) {
        lazy_wait_t* head = atomic_load(&_waiting);
        if (head == NULL || !_completed(head))
            break;
        lazy_wait_t* expected = head;
        if (GC_CAS(_waiting, &expected, atomic_load(&head->registered)))
            GC_STORE_MUTABLE_IN(head, head->registered, 1, NULL);
    }
    for (lazy_wait_t* before = atomic_load(&_waiting); before != NULL; ) {
        lazy_wait_t* waiter = atomic_load(&before->registered);
        if (waiter != NULL && _completed(waiter)) {
            GC_STORE_MUTABLE_IN(before, before->registered, 1, atomic_load(&waiter->registered));
            GC_STORE_MUTABLE_IN(waiter, waiter->registered, 1, NULL);
        } else {
            before = waiter;
        }
    }
}

static void lazy_wait_register(object_t* waiter_object) {
    lazy_wait_t* waiter = (lazy_wait_t*)waiter_object;
    lazy_wait_t* expected = atomic_load(&_waiting);
    do {
        atomic_store(&waiter->registered, expected);   // not yet on the registry: a plain store
    } while (!GC_CAS(_waiting, &expected, waiter));
    if (atomic_fetch_add(&_registered_count, 1) % PRUNE_EVERY == PRUNE_EVERY - 1
            && pthread_mutex_trylock(&_check_lock) == 0) {
        _prune();
        pthread_mutex_unlock(&_check_lock);
    }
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


// ── What the compiled program registers ─────────────────────────────────────

static const void* const*  _holders;        // the lazy_initialise$<T>$async functions
static size_t              _holder_count;
static const lazy_value_t* _values;         // each lazy value's initialiser, and its name
static size_t              _value_count;

EXPORT void lazy_register_holders(const void* const* resumes, size_t count) {
    _holders      = resumes;
    _holder_count = count;
}

EXPORT void lazy_register_values(const lazy_value_t* values, size_t count) {
    _values      = values;
    _value_count = count;
}


// ── Climbing a flow ──────────────────────────────────────────────────────────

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

// Task types are the runtime's (`task`, `task_obj`, `task_str`, task.c), the
// compilers' result subtypes (`task$<T>`, lowering/task_abi.py), and waiters.
static bool _is_task(object_t* word) {
    const char* name = _type_name(word);
    return name != NULL && (_has_prefix(name, "task") || strcmp(name, "lazy_wait") == 0);
}

static bool _is_holder(fun_t callback) {
    for (size_t index = 0; index < _holder_count; ++index)
        if (_holders[index] == (const void*)callback.f)
            return true;
    return false;
}

// What runs when `task` completes, when that is a suspended frame (`o`), or
// nothing. Read once, so that its function and its frame are one pair.
static fun_t _continuation_of(task_t* task) {
    fun_t nothing = { NULL, NULL };
    if (atomic_load(&task->state) != TASK_CALLBACK)
        return nothing;
    fun_t continuation = task->callback;
    const char* name = _type_name(continuation.o);
    return name != NULL && _has_suffix(name, "$state") ? continuation : nothing;
}

// The frame's own task: the next step of the climb, or NULL at its top.
static task_t* _own_task(object_t* frame) {
    object_t* own = ((object_t**)frame)[1];
    return _is_task(own) ? (task_t*)own : NULL;
}

static task_t* _step(task_t* task) {
    if (task == NULL)
        return NULL;
    object_t* frame = _continuation_of(task).o;
    return frame == NULL ? NULL : _own_task(frame);
}

// The stub a holder frame is initialising: the one pointer it holds to a
// `Lazy$<T>` (lazy_initialise's `this`).
static object_t* _stub_held_by(object_t* frame) {
    vtable_t* vtable = object_get_vtable(frame);
    object_t** words = (object_t**)frame;
    size_t fixed = vtable->object_size / sizeof(object_t*);
    for (size_t slot = 0; slot < fixed; ++slot) {
        bool mapped = slot < 64 ? (vtable->object_pointer_locations >> slot) & 1
                                : vtable->object_pointer_masks != NULL
                                  && (vtable->object_pointer_masks[slot / 64] >> (slot % 64)) & 1;
        object_t* word = mapped ? gc_ref(words[slot]) : NULL;
        const char* held = _type_name(word);
        if (held != NULL && _has_prefix(held, "Lazy$"))
            return word;
    }
    if (vtable->array_len_offset != 0) {
        uint32_t length = *(uint32_t*)((char*)frame + vtable->array_len_offset);
        object_t** array = (object_t**)((char*)frame + vtable->object_size);
        for (uint32_t index = 0; index < length; ++index) {
            object_t* word = gc_ref(array[index]);
            const char* held = _type_name(word);
            if (held != NULL && _has_prefix(held, "Lazy$"))
                return word;
        }
    }
    return NULL;
}

// Each stub held on the climb from `start`, to `visit`. A climb is a chain of
// single links, so it needs no memory; one that loops (which a well-formed
// program cannot make) is cut where the second pointer, at twice the pace,
// meets the first.
static void _climb(task_t* start, void(*visit)(object_t* stub, void* context), void* context) {
    task_t* ahead = start;
    for (task_t* task = start; task != NULL; task = _step(task)) {
        fun_t continuation = _continuation_of(task);
        if (continuation.o == NULL)
            return;
        if (_is_holder(continuation)) {
            object_t* stub = _stub_held_by(continuation.o);
            if (stub != NULL)
                visit(stub, context);
        }
        ahead = _step(_step(ahead));
        if (ahead != NULL && ahead == _step(task))
            return;
    }
}


// ── The fixed point ──────────────────────────────────────────────────────────

#define EACH_WAITER(waiter) \
    for (lazy_wait_t* waiter = atomic_load(&_waiting); waiter != NULL; waiter = atomic_load(&waiter->registered))

// The waiters on `stub` (lazy_release's chain) cannot complete before the
// climb's waiter: they are blocked.
static void _block_waiters_of(object_t* stub, void* context) {
    (void)context;
    object_t* flag = (object_t*)atomic_load(&((lazy_thunk_t*)stub)->flag);
    if (flag == NULL || flag == LAZY_DONE || flag == LAZY_HELD)
        return;
    for (task_t* task = (task_t*)flag; task != NULL; task = atomic_load(&task->next))
        if (object_get_vtable((object_t*)task) == (vtable_t*)&LAZY_WAIT_VTABLE)
            ((lazy_wait_t*)task)->blocked = 1;
}

// Resolve what can be; answer how many waiters are left.
static int _settle(void) {
    EACH_WAITER(waiter)
        waiter->unresolved = !_completed(waiter);
    for (;;) {
        EACH_WAITER(waiter)
            waiter->blocked = 0;
        EACH_WAITER(waiter)
            if (waiter->unresolved)
                _climb(&waiter->task, _block_waiters_of, NULL);
        bool changed = false;
        EACH_WAITER(waiter)
            if (waiter->unresolved && !waiter->blocked) {
                waiter->unresolved = 0;
                changed = true;
            }
        if (!changed)
            break;
    }
    int left = 0;
    EACH_WAITER(waiter)
        left += waiter->unresolved;
    return left;
}


// ── The report ───────────────────────────────────────────────────────────────
// The cycle is read off the unresolved waiters: each is blocked by one whose
// flow holds the stub it waits on, the next round the cycle. Between the two,
// that flow may be computing other values nested in that stub's initialiser,
// which wait in turn; they are named in between, outermost first. Nothing is
// stored: each is found again by climbing.

typedef struct {
    object_t* until;    // the climb stops at this stub
    int       wanted;   // the index of the stub to find, or -1 to count them
    int       seen;     // how many stubs the climb has passed, short of `until`
    bool      stopped;  // reached `until`
    object_t* found;
} climb_count_t;

static void _count_until(object_t* stub, void* context) {
    climb_count_t* count = (climb_count_t*)context;
    if (count->stopped)
        return;
    if (stub == count->until) {
        count->stopped = true;
        return;
    }
    if (count->seen == count->wanted)
        count->found = stub;
    ++count->seen;
}

// A waiter left unresolved whose flow holds the stub `waiter` waits on.
static lazy_wait_t* _next_around(lazy_wait_t* waiter) {
    EACH_WAITER(other) {
        if (!other->unresolved)
            continue;
        climb_count_t count = { waiter->stub, -1, 0, false, NULL };
        _climb(&other->task, _count_until, &count);
        if (count.stopped)
            return other;
    }
    return NULL;
}

// The values the flow of `next` is computing inside `stub`'s initialiser,
// innermost first: index 0 is the one nearest `next`'s own wait.
static int _nested_count(lazy_wait_t* next, object_t* stub) {
    climb_count_t count = { stub, -1, 0, false, NULL };
    _climb(&next->task, _count_until, &count);
    return count.seen;
}

static object_t* _nested_at(lazy_wait_t* next, object_t* stub, int index) {
    climb_count_t count = { stub, index, 0, false, NULL };
    _climb(&next->task, _count_until, &count);
    return count.found;
}

// Each value round the cycle, in order, to `name`: the value a waiter waits
// for, then the ones nested inside it down to the next waiter. Answers how
// many there are.
static int _round_the_cycle(lazy_wait_t* start, int waiters, void(*name)(object_t* stub)) {
    int values = 0;
    lazy_wait_t* waiter = start;
    for (int step = 0; step < waiters && waiter != NULL; ++step) {
        if (name != NULL) name(waiter->stub);
        ++values;
        lazy_wait_t* next = _next_around(waiter);
        if (next == NULL)
            break;
        for (int index = _nested_count(next, waiter->stub) - 1; index >= 0; --index) {
            if (name != NULL) name(_nested_at(next, waiter->stub, index));
            ++values;
        }
        waiter = next;
    }
    return values;
}

// How many waiters the cycle through `start` has.
static int _cycle_length(lazy_wait_t* start, int left) {
    int length = 0;
    lazy_wait_t* waiter = start;
    do {
        ++length;
        waiter = _next_around(waiter);
    } while (waiter != NULL && waiter != start && length <= left);
    return length;
}

#ifndef YAFL_LAZY_DEADLOCK_PROBE
static void _describe(object_t* stub) {
    fun_t initialiser = ((lazy_thunk_t*)stub)->closure;
    for (size_t index = 0; index < _value_count; ++index) {
        if (_values[index].initialiser == (const void*)initialiser.f) {
            fprintf(stderr, "  %s (%s:%d)\n", _values[index].name, _values[index].file, (int)_values[index].line);
            return;
        }
    }
    fprintf(stderr, "  a lazy value whose initialiser is not known\n");
}
#endif

// Every unresolved waiter is blocked by another, so stepping from one as many
// times as there are of them lands on the cycle.
static void _report(int left) {
    lazy_wait_t* start = NULL;
    EACH_WAITER(waiter)
        if (waiter->unresolved && start == NULL)
            start = waiter;
    for (int step = 0; step < left && start != NULL; ++step)
        start = _next_around(start);
    if (start == NULL)
        return;
    int waiters = _cycle_length(start, left);
    int values = _round_the_cycle(start, waiters, NULL);
#ifdef YAFL_LAZY_DEADLOCK_PROBE
    // Test-only hook (tests/test_lazy_deadlock.c), compiled into that target
    // alone: told how many values the cycle has, instead of exiting.
    { extern void lazy_test_deadlock_probe(int); lazy_test_deadlock_probe(values); }
#else
    fprintf(stderr, values == 1
        ? "yafl: deadlock: computing this lazy value waits for the value itself:\n"
        : "yafl: deadlock: computing each of these lazy values waits for the next, and the last for the first:\n");
    _round_the_cycle(start, waiters, _describe);
    fflush(stderr);
    exit(1);
#endif
}


// ── The check ────────────────────────────────────────────────────────────────
// Called by a worker that has found nothing to run, just before it sleeps: the
// moment a program that has deadlocked has nothing left to do. A program with
// no parked waiter pays one load.
//
// That load is sequentially consistent, as are the reads of task states in the
// check: the last two workers to go idle may each have just made a link — one
// pushing the first waiter, the other suspending the frame that closes the
// cycle — and then read what the other wrote. With a weaker load both could
// read the old value (the store-buffering case), and neither check would find
// the cycle.
//
// No request is lost: a worker that finds the lock taken waits for it, and then
// runs a check of its own unless one has started since it asked. A check that
// started after a request also started after every link the requesting worker
// made.
//
// The walk reads heap objects with no safe point inside it, and none may be
// added. That is safe because everything it reads was reachable when read,
// through the `_waiting` root or through words read along the way, so it is in
// the current collection's snapshot or was allocated during it, and survives
// that collection; and no new collection can open without this thread's
// handshake at a safe point.

static _Atomic(uint32_t) _check_requests;
static uint32_t          _checks_started;   // under _check_lock

EXPORT void lazy_deadlock_check(void) {
    if (atomic_load(&_waiting) == NULL)
        return;
    uint32_t mine = atomic_fetch_add(&_check_requests, 1) + 1;
    pthread_mutex_lock(&_check_lock);
    if ((int32_t)(_checks_started - mine) < 0) {
        _checks_started = atomic_load(&_check_requests);
        _prune();
        int left = _settle();
        if (left > 0)
            _report(left);
    }
    pthread_mutex_unlock(&_check_lock);
}
