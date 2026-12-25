
#include "yafl.h"
#include "log.h"
#include <pthread.h>
#include <time.h>
#include <unistd.h>
#include <stdlib.h>

// The rule: a worker runs its newest task, and an idle worker steals the oldest
// of another's. Newest first keeps a worker inside one branch of a tree of
// forks, so few tasks wait; the oldest is the biggest piece left to give away.
//
// Each queue is a Chase-Lev deque: the tasks between `top` and `bottom`, which
// only ever count up, in a ring. Both are a machine word, which every target can
// CAS without a lock; they may wrap, so _waiting compares them. Only the owner
// moves `bottom`, and a CAS on `top` settles who gets the oldest, so no queue
// has a lock. A full ring is copied into one twice the size; the collector keeps
// the old one for as long as a thief is still reading it.
typedef struct ring {
    object_t         parent;
    int32_t          length;     // a power of two
    _Atomic(task_t*) slots[];
} ring_t;

typedef struct worker_queue {
    _Atomic(ring_t*) ring;
    task_t*          resumed;    // the owner's alone: a caller to resume before anything else
    _Atomic(size_t)  bottom;     // one past the newest
    _Alignas(CACHE_LINE_SIZE) _Atomic(size_t) top;   // the oldest
} __attribute__((aligned(CACHE_LINE_SIZE))) worker_queue_t;

#define RING_START 64   // it doubles as it fills

static vtable_t* const _ring_vtable = VTABLE_DECLARE(0){
    .object_size = offsetof(ring_t, slots[0]),
    .array_el_size = sizeof(task_t*),
    .array_el_pointer_locations = 1,
    .array_len_offset = offsetof(ring_t, length),
    .is_mutable = 1,
    .name = "ring",
    .implements_array = VTABLE_IMPLEMENTS(0),
};

// Upper bound on the worker pool. The static `array` declaration is just
// a placeholder for the GC's variable-length array allocation (object_size
// is taken from offsetof(.., array[0])); raising MAX_WORKERS only requires
// growing the placeholder size to match.
#define MAX_WORKERS 16

typedef struct worker_queues {
    object_t parent;
    int32_t  length;
    // Posted by the IO threads (_incoming_push). Changed under _idle_lock.
    _Atomic(task_t*) incoming_oldest;
    task_t*          incoming_newest;
    worker_queue_t array[MAX_WORKERS];
} worker_queues_t;


HIDDEN vtable_t* _worker_queues_vt = VTABLE_DECLARE(0){
    .object_size = offsetof(worker_queues_t, array[0]),
    .array_el_size = sizeof(worker_queue_t),
    .object_pointer_locations = maskof(worker_queues_t, .incoming_oldest)
                              | maskof(worker_queues_t, .incoming_newest),
    .array_el_pointer_locations = maskof(worker_queue_t, .ring) | maskof(worker_queue_t, .resumed),
    .functions_mask = 0,
    .array_len_offset = offsetof(worker_queues_t, length),
    .is_mutable = 1,
    .name = "worker_queues",
    .implements_array = VTABLE_IMPLEMENTS(0),
};


HIDDEN worker_queues_t* _queues;

// Owner's queue and thread index — set by each worker in its main-loop
// prologue.  Not GC-rooted because _my_queue aliases a slot inside the
// already-rooted _queues array.
static thread_local worker_queue_t* _my_queue    = NULL;
static thread_local int32_t         _my_thread_id = 0;


EXPORT void declare_roots_thread(void(*declare)(object_t**)) {
    declare((object_t**)&_queues);
}

static void declare_local_roots_thread(void* unused_ctx, void(*declare)(object_t**)) {
    (void)unused_ctx; (void)declare;
}

EXPORT int32_t thread_current_id(void) {
    return _my_thread_id;
}


static bool _accepting = true;   // set in _thread_init

// Whether [future] functions and lets fork: always, unless YAFL_TASK_BACKLOG=0
// has every one evaluate in place.
EXPORT bool thread_work_accepting(void) {
    return _accepting;
}

// Guards the incoming list and the idle workers' sleep.
static pthread_mutex_t  _idle_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t   _idle_cond = PTHREAD_COND_INITIALIZER;
static _Atomic(int32_t) _idle_count = 0;   // asleep, with no wake-up on its way
static int32_t          _wakes = 0;        // wake-ups sent, not yet taken

// Caller holds _idle_lock. A sleeper is woken once, however many posts it
// takes until it runs.
static void _wake_one(void) {
    if (atomic_load_explicit(&_idle_count, memory_order_relaxed) > 0) {
        atomic_fetch_sub(&_idle_count, 1);
        ++_wakes;
        pthread_cond_signal(&_idle_cond);
    }
}

// How many tasks lie between the two; negative while the owner is taking from
// an empty queue.
static intptr_t _waiting(size_t top, size_t bottom) {
    return (intptr_t)(bottom - top);
}

static _Atomic(task_t*)* _slot(ring_t* ring, size_t position) {
    return &ring->slots[position & ((size_t)ring->length - 1)];
}

// The old ring is left as it is, for the thieves that are reading it.
static NOINLINE ring_t* _ring_grow(worker_queue_t* queue, size_t top, size_t bottom) {
    ring_t* old  = atomic_load_explicit(&queue->ring, memory_order_relaxed);
    ring_t* ring = array_create(_ring_vtable, old->length * 2, false);
    for (size_t position = top; position != bottom; ++position)
        GC_STORE_PUBLISH_IN(ring, *_slot(ring, position), 1,
                            atomic_load_explicit(_slot(old, position), memory_order_relaxed));
    GC_STORE_PUBLISH_IN(_queues, queue->ring, 1, ring);
    // What was stolen during the copy is not to be kept alive by it. A thief
    // that wins later than this look at `top` finds the new ring, and clears
    // its slot there.
    size_t stolen = atomic_load(&queue->top);
    for (size_t position = top; position != stolen; ++position)
        GC_STORE_MUTABLE_IN(ring, *_slot(ring, position), 1, (task_t*)NULL);
    return ring;
}

// The owner adds its newest.
static void _queue_push(worker_queue_t* queue, task_t* task) {
    size_t  bottom = atomic_load_explicit(&queue->bottom, memory_order_relaxed);
    size_t  top    = atomic_load_explicit(&queue->top, memory_order_acquire);
    ring_t* ring   = atomic_load_explicit(&queue->ring, memory_order_relaxed);
    if (UNLIKELY(_waiting(top, bottom) >= ring->length))
        ring = _ring_grow(queue, top, bottom);
    GC_STORE_PUBLISH_IN(ring, *_slot(ring, bottom), 1, task);
    atomic_store_explicit(&queue->bottom, bottom + 1, memory_order_release);
    // An idle worker raises the count and then looks for work: this looks at
    // the count after showing the work, so one of the two sees the other.
    atomic_thread_fence(memory_order_seq_cst);
    if (atomic_load_explicit(&_idle_count, memory_order_relaxed) > 0) {
        pthread_mutex_lock(&_idle_lock);
        _wake_one();
        pthread_mutex_unlock(&_idle_lock);
    }
}

// The owner takes its newest.
static task_t* _queue_take(worker_queue_t* queue) {
    size_t  bottom = atomic_load_explicit(&queue->bottom, memory_order_relaxed) - 1;
    ring_t* ring   = atomic_load_explicit(&queue->ring, memory_order_relaxed);
    atomic_store_explicit(&queue->bottom, bottom, memory_order_relaxed);
    atomic_thread_fence(memory_order_seq_cst);
    size_t  top  = atomic_load_explicit(&queue->top, memory_order_relaxed);
    task_t* task = NULL;
    if (_waiting(top, bottom) >= 0) {
        // A cleared slot does not keep its task, and the task's result, alive.
        task = atomic_load_explicit(_slot(ring, bottom), memory_order_relaxed);
        if (_waiting(top, bottom) > 0) {
            GC_STORE_MUTABLE_IN(ring, *_slot(ring, bottom), 1, (task_t*)NULL);
            return task;
        }
        // The last one: a thief may be after it too.
        if (atomic_compare_exchange_strong(&queue->top, &top, top + 1))
            GC_STORE_MUTABLE_IN(ring, *_slot(ring, bottom), 1, (task_t*)NULL);
        else
            task = NULL;
    }
    atomic_store_explicit(&queue->bottom, bottom + 1, memory_order_relaxed);
    return task;
}

// An idle worker takes the oldest. NULL too when another took it first.
//
// There must be no safe point between reading `top` and the CAS. `top` may wrap
// on a 32-bit target, and the CAS would take the wrong task if it came all the
// way round meanwhile. It cannot: a thread short of a safe point holds up the
// next collection, and memory runs out long before 2^32 tasks have been queued.
static task_t* _queue_steal(worker_queue_t* queue) {
    size_t top = atomic_load_explicit(&queue->top, memory_order_acquire);
    atomic_thread_fence(memory_order_seq_cst);
    if (_waiting(top, atomic_load_explicit(&queue->bottom, memory_order_acquire)) <= 0)
        return NULL;
    // Read after `bottom`, so the ring is one that holds `top`.
    ring_t* ring = atomic_load_explicit(&queue->ring, memory_order_acquire);
    task_t* task = atomic_load_explicit(_slot(ring, top), memory_order_relaxed);
    if (!atomic_compare_exchange_strong(&queue->top, &top, top + 1))
        return NULL;
    // Clear the slot, unless the owner has used it again already. The ring is
    // read again: it may have grown (_ring_grow).
    object_t* expected = (object_t*)task;
    GC_CAS(*_slot(atomic_load(&queue->ring), top), &expected, NULL);
    return task;
}

// An IO thread's post. It must stay a linked list: an IO thread may not
// allocate, and a push to a ring may have to grow it. The link is in the task,
// which a worker allocated before the IO began (io.c), so this allocates
// nothing. Nor may anyone but its owner push to a worker's queue.
static void _incoming_push(task_t* task) {
    atomic_store_explicit(&task->next, (task_t*)NULL, memory_order_relaxed);
    pthread_mutex_lock(&_idle_lock);
    task_t* newest = _queues->incoming_newest;
    if (newest) GC_STORE_PUBLISH_IN(newest, newest->next, 1, task);
    else        GC_STORE_PUBLISH_IN(_queues, _queues->incoming_oldest, 1, task);
    GC_STORE_PUBLISH_IN(_queues, _queues->incoming_newest, 1, task);
    _wake_one();
    pthread_mutex_unlock(&_idle_lock);
}

static bool _incoming_waits(void) {
    return atomic_load_explicit(&_queues->incoming_oldest, memory_order_relaxed) != NULL;
}

static NOINLINE task_t* _incoming_take(void) {
    pthread_mutex_lock(&_idle_lock);
    task_t* task = atomic_load_explicit(&_queues->incoming_oldest, memory_order_relaxed);
    if (task) {
        GC_STORE_MUTABLE_IN(_queues, _queues->incoming_oldest, 1, atomic_load(&task->next));
        if (!_incoming_waits())
            GC_STORE_MUTABLE_IN(_queues, _queues->incoming_newest, 1, (task_t*)NULL);
        GC_STORE_MUTABLE_IN(task, task->next, 1, (task_t*)NULL);
    }
    pthread_mutex_unlock(&_idle_lock);
    return task;
}

// Incoming tasks go ahead of the queue: a worker that keeps forking would
// otherwise never reach them.
static task_t* _next_task(worker_queue_t* queue) {
    task_t* task = queue->resumed;
    if (task) {
        GC_STORE_MUTABLE_IN(_queues, queue->resumed, 1, (task_t*)NULL);
        return task;
    }
    if (_incoming_waits() && (task = _incoming_take()))
        return task;
    if ((task = _queue_take(queue)))
        return task;
    for (int32_t offset = 1; offset < _queues->length; ++offset)
        if ((task = _queue_steal(&_queues->array[(_my_thread_id + offset) % _queues->length])))
            return task;
    return NULL;
}

static bool _any_work(void) {
    for (int32_t index = 0; index < _queues->length; ++index)
        if (_waiting(atomic_load(&_queues->array[index].top), atomic_load(&_queues->array[index].bottom)) > 0)
            return true;
    return _incoming_waits();
}

// NOINLINE, so that the stack gc_io_begin records is deeper than the frame
// gc_declare_thread captured.
static NOINLINE void _wait_for_work(void) {
    gc_io_begin();
    pthread_mutex_lock(&_idle_lock);
    atomic_fetch_add(&_idle_count, 1);
    atomic_thread_fence(memory_order_seq_cst);
    if (_any_work()) {
        atomic_fetch_sub(&_idle_count, 1);
    } else {
        while (_wakes == 0)
            pthread_cond_wait(&_idle_cond, &_idle_lock);
        --_wakes;
    }
    pthread_mutex_unlock(&_idle_lock);
    gc_io_end();
}


// Set by thread_start when YAFL_DURATION is non-empty; gates the timing
// instrumentation so production runs don't print to stdout.
static bool _print_duration = false;
static struct timespec t_start;
static struct timespec t_end;
HIDDEN noreturn void __exit__(object_t* self, object_t* arg) {
    (void)self;   // ABI receiver, unused here
    yafl_log_shutdown();   // flush aggregated counters
    if (_print_duration) {
        clock_gettime(CLOCK_MONOTONIC, &t_end);
        double seconds = (t_end.tv_sec - t_start.tv_sec) + (t_end.tv_nsec - t_start.tv_nsec) / 1e9;
        printf("Duration: %.2f s\n", seconds);
    }

    // __entrypoint__ calls us either directly with main's integer result
    // (sync path) or via task_on_complete with main's task (async path).
    // Distinguish: tasks are untagged heap objects with TASK_OBJ_VTABLE.
    object_t* int_status = arg;
    if (arg != NULL && !((uintptr_t)arg & PTR_TAG_MASK)) {
        // Forwarding-aware vtable read (compaction may have relocated arg).
        vtable_t* vt = object_get_vtable(arg);
        if (vt == (vtable_t*)&TASK_OBJ_VTABLE) {
            int_status = ((task_obj_t*)arg)->result;
        }
    }

    int overflow;
    int32_t value = int32_from_integer_with_overflow(int_status, &overflow);
    exit(value);
    __builtin_unreachable();
}

static void _thread_init();
HIDDEN void _io_threadpool_init(void);   // forward decl from io_thread.c

static atomic_intptr_t _thread_countdown_to_gc_start;

static void(*__entrypoint__)(object_t*, fun_t);
static NOINLINE void _thread_work(void* param);
HIDDEN void* _thread_main_loop(void* param) {
    // The anchor bounds this thread's conservative stack scan, [sp, anchor],
    // so it must sit ABOVE every frame that holds a heap pointer. A local in
    // the anchor's own frame is not guaranteed that: the compiler may place it
    // below the anchor, outside the window (test_gc_min2 lost objects that
    // way). So this frame holds nothing but the anchor, and all the work —
    // the dispatch loop's locals included — runs in a callee.
    object_t* stack_anchor = NULL;
    gc_declare_thread((void*)declare_local_roots_thread, NULL, &stack_anchor);
    _thread_work(param);
    return NULL;
}

static NOINLINE void _thread_work(void* param) {
    if (param == (void*)0) {
        _thread_init();
    }

    intptr_t thread_id = (intptr_t)param;
    worker_queue_t* queue = &_queues->array[thread_id];
    _my_queue     = queue;
    _my_thread_id = (int32_t)thread_id;

    // Start the GC once every worker has registered its stack — but BEFORE
    // thread 0 runs the entry point. A fully-synchronous main() never returns
    // from __entrypoint__ (it runs to completion and exits there), so decrementing
    // after the entry-point call left the countdown stuck at 1 and the collector
    // never started — the heap then just filled until OOM.
    if (atomic_fetch_sub(&_thread_countdown_to_gc_start, 1) == 1) {
        gc_start();
    }

    if (thread_id == 0) {
        __entrypoint__(NULL, (fun_t){ .f=__exit__, .o=NULL });
    }

    for (;;) {
        // A worker that processes a long run of short, straight-line callbacks
        // (no loops of their own, so no backedge safe-points) would otherwise
        // never pass a safe-point: this dispatch loop is its only recurring
        // backedge, so it carries one. ([tail] functions do NOT come through
        // here per iteration — they lower to in-function loops; the queue is
        // involved only across suspensions.)
        GC_SAFE_POINT();

        task_t* task = _next_task(queue);
        if (task)
            _task_fire(task);   // clean-stack fire: spawned body or deferred continuation
        else
            _wait_for_work();
    }
}

// Decide how many workers to spawn. YAFL_THREADS overrides; otherwise use
// the OS-reported online CPU count. Clamped to [1, MAX_WORKERS].
static intptr_t _detect_thread_count(void) {
    const char* env = getenv("YAFL_THREADS");
    if (env && *env) {
        long n = strtol(env, NULL, 10);
        if (n >= 1) return n > MAX_WORKERS ? MAX_WORKERS : (intptr_t)n;
    }
    long n = sysconf(_SC_NPROCESSORS_ONLN);
    if (n < 1) n = 1;
    if (n > MAX_WORKERS) n = MAX_WORKERS;
    return (intptr_t)n;
}

static void _thread_init() {
    intptr_t thread_count = _detect_thread_count();
    _thread_countdown_to_gc_start = thread_count;

    const char* backlog = getenv("YAFL_TASK_BACKLOG");
    _accepting = backlog == NULL || strcmp(backlog, "0") != 0;

    object_gc_init();

    _queues = array_create(_worker_queues_vt, thread_count, false);

    for (intptr_t index = 0; index < thread_count; ++index)
        GC_STORE_PUBLISH_IN(_queues, _queues->array[index].ring, 1,
                            (ring_t*)array_create(_ring_vtable, RING_START, false));

    for (intptr_t index = 1; index < thread_count; ++index) {
        pthread_t thread;
        pthread_create(&thread, NULL, _thread_main_loop, (void*)index);
    }

    _io_threadpool_init();
}

EXPORT void thread_work_post(object_t* self) {
    if (_my_queue) _queue_push(_my_queue, (task_t*)self);
    else           _incoming_push((task_t*)self);
}

// The caller a finished task wakes is this worker's newest task, so it is the
// next to run: it goes past the queue.
EXPORT void thread_work_resume(object_t* self) {
    if (_my_queue && _my_queue->resumed == NULL)
        GC_STORE_PUBLISH_IN(_queues, _my_queue->resumed, 1, (task_t*)self);
    else
        thread_work_post(self);
}

EXPORT object_t* thread_dispatch(fun_t action) {
    object_t* task = task_create(NULL);
    task_on_complete(task, action);   // PENDING → CALLBACK
    thread_work_post(task);
    return NULL;
}

EXPORT void thread_start(void(*entrypoint)(object_t*, fun_t)) {
    yafl_log_init(_yafl_argv ? _yafl_argv[0] : NULL);
    gc_configure();   // single-threaded here: no worker exists yet
    const char* dur = getenv("YAFL_DURATION");
    _print_duration = (dur != NULL && *dur != '\0');
    if (_print_duration) clock_gettime(CLOCK_MONOTONIC, &t_start);
    __entrypoint__ = entrypoint;
    _thread_main_loop((void*)0);
}
