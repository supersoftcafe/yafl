
#define _GNU_SOURCE   // sched_getaffinity
#include "yafl.h"
#include "io_internal.h"
#include "log.h"
#include <pthread.h>
#include <sched.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>
#include <stdlib.h>

// ── Each worker's deque ──────────────────────────────────────────────────────
//
// A worker keeps the work it makes in a deque of its own. It pushes and takes
// at the bottom, so it runs its newest work first, while that is still in its
// cache; a worker with nothing to do steals from the top, the oldest work,
// which for a fork that halves its range is the largest. The owner takes no
// lock, and the others write to its lines only to steal, or when they have run
// out of work. So work that nobody steals costs two stores to push and one fence
// to take back. (Chase and Lev 2005; the orderings are those of Lê, Pop, Cohen
// and Zappa Nardelli 2013.)
//
// An entry is a continuation held by value. A fork needs no task object: it
// says nothing but "run this". An entry with no function is a completed task,
// whose own callback runs.
//
// THE COLLECTOR. A deque's entries are roots of the worker that owns it, read
// with its stack (declare_local_roots_thread). The owner's pushes and takes
// owe nothing, as a value only moves between two places read at one moment. A
// thief moves it to a stack that may have been read already, so it shades the
// value first.
typedef struct {
    _Atomic(object_t*) o;
    _Atomic(void*)     f;
} deque_entry_t;

// How much of a worker's stack [future] calls that run in place may fill before
// they fork regardless (thread_fork_wanted). Small beside the least default
// there is, macOS's 512 KB for a second thread.
#define DEEP_STACK_BYTES (64 * 1024)

// Which of its own work a worker starts next (WHOSE TURN IT IS, below).
#define MOST_TURNS_PER_PLAN 64
#define TINY_TURN_NS    200
#define LONG_TURN_NS    (100 * 1000)
#define OLDEST_AFTER_NS (10 * 1000 * 1000)
#define LONG_RUN_TURNS  16384   // to fill the default backlog takes about a tenth of it
#define MOST_TURNS_OFF  64

// How patient a thief is (THE THIEF'S PATIENCE, below).
#define WORTH_STEALING_NS 2000
#define LEAST_PATIENCE_NS 1000
#define MOST_PATIENCE_NS  32000

// When a thread that looks gives way (GIVING WAY, below).
#define LOOK_FIRST_NS     2000
#define SOON_NS           (100 * 1000)
#define ALONE_NS          700   // giving way takes no longer when nobody else is there

// When a worker that is to look for work is given up (WAKING, below).
#define AWAY_NS           (10 * 1000)
#define STUCK_NS          (50 * 1000)
#define LATE_NS           (300 * 1000)   // several times what it takes where a processor is free

enum {
    LEAST_DEQUE_ENTRIES = 8192,
    MOST_BACKLOG        = 65536   // for each worker; every deque has room for twice the pool's
};

typedef struct {
    _Atomic(intptr_t) top    __attribute__((aligned(CACHE_LINE_SIZE)));   // thieves' end
    _Atomic(intptr_t) bottom __attribute__((aligned(CACHE_LINE_SIZE)));   // owner's end
    // The owner's: on a line of its own, as idle workers keep reading the two above.
    object_t*         next __attribute__((aligned(CACHE_LINE_SIZE)));   // a completed task to fire next (thread_work_next)
    intptr_t          top_seen;     // `top` as last read: it only grows, so the deque is no fuller than this says
    intptr_t          room;         // how many entries it may hold (THE BACKLOG)
    intptr_t          count_at;     // ...until `bottom` gets here
    _Atomic(uint8_t)  note;         // what its owner is to know when it asks for room
    uint32_t          emptied_on;   // the last turn on which its owner took the last entry, or found none
    deque_entry_t*    entries;      // never changes, and thieves read it too
} deque_t;


// ── Each worker's inbox ──────────────────────────────────────────────────────
//
// Work from threads that are not workers, or that a full deque cannot take.
// Everyone takes the mutex, and it is where the worker sleeps.
typedef struct worker_queue {
    pthread_mutex_t lock;
    pthread_cond_t  cond;
    task_t*         head;     // oldest queued task; NULL when empty
    task_t*         tail;     // newest queued task; == head when one item
    bool            asleep;   // the owner is waiting on cond, or about to (also read without the lock)
    bool            woken;    // ...and somebody has told it to look for work
    int64_t         woken_at; // ...and when
} __attribute__((aligned(CACHE_LINE_SIZE))) worker_queue_t;

// Upper bound on the worker pool. The static `array` declaration is just
// a placeholder for the GC's variable-length array allocation (object_size
// is taken from offsetof(.., array[0])); raising MAX_WORKERS only requires
// growing the placeholder size to match.
#define MAX_WORKERS 16

typedef struct worker_queues {
    object_t parent;
    int32_t  length;
    worker_queue_t array[MAX_WORKERS];
} worker_queues_t;


HIDDEN vtable_t* _worker_queues_vt = VTABLE_DECLARE(0){
    .object_size = offsetof(worker_queues_t, array[0]),
    .array_el_size = sizeof(worker_queue_t),
    .object_pointer_locations = 0,
    .array_el_pointer_locations = maskof(worker_queue_t, .head) | maskof(worker_queue_t, .tail),
    .functions_mask = 0,
    .array_len_offset = offsetof(worker_queues_t, length),
    .is_mutable = 1,
    .name = "worker_queues",
    .implements_array = VTABLE_IMPLEMENTS(0),
};


HIDDEN worker_queues_t* _queues;

// How many entries a deque can hold is settled when the pool starts (_map_deques),
// as one worker may hold the whole pool's backlog. They are not kept in here, so that
// everybody can look at all the deques without touching a page for each.
static deque_t  _deques[MAX_WORKERS];
static intptr_t _deque_mask = 0;   // a deque's entries, a power of two, less one

static inline deque_t* _deque_of(int32_t worker) {
    return &_deques[worker];
}

// Owner's deque: set by each worker in its main-loop prologue, with the rest of
// what it keeps for itself (yafl_worker, task.c). NULL on a thread that is not
// a worker.
static thread_local deque_t* _my_deque     = NULL;
static thread_local bool     _searching_now = false;   // this worker is counted in _searching

// Idle workers (WAKING, below): `_sleepers` wait on their inboxes and `_searching` are
// looking for work, but `_away` of these have given way to others on their processors.
// Each push reads the first, and the rest only when there are sleepers.
static _Atomic(int32_t) _sleepers  __attribute__((aligned(CACHE_LINE_SIZE))) = 0;
static _Atomic(int32_t) _searching __attribute__((aligned(CACHE_LINE_SIZE))) = 0;
static _Atomic(int32_t) _away      = 0;
static _Atomic(bool)    _came_late = false;   // the last one to be woken had to wait for a processor
static int32_t          _processors = 1;
static _Atomic(int64_t) _looked_at __attribute__((aligned(CACHE_LINE_SIZE))) = 0;   // when a worker last did, or was last woken to

// How long an idle thread looks for work before it sleeps (YAFL_SEARCH_US): about
// what it costs to sleep and be woken, so looking in vain at most doubles the
// cost of resting.
HIDDEN int64_t thread_look_ns = 50 * 1000;


EXPORT void declare_roots_thread(void(*declare)(object_t**)) {
    declare((object_t**)&_queues);
}

// `context` is the thread's yafl_worker: this may run on its behalf.
static void declare_local_roots_thread(void* context, void(*declare)(object_t**)) {
    worker_t* worker = context;
    declare((object_t**)&worker->leaf.o);
    declare((object_t**)&worker->leaf_job);
    declare((object_t**)&worker->top);
    for (int32_t slots = 0; slots < FRAME_CLASSES; ++slots)
        for (int32_t index = 0; index < worker->kept[slots]; ++index)
            declare(&worker->frames[slots][index]);
    deque_t* deque = _deque_of(worker->id);
    intptr_t top    = atomic_load_explicit(&deque->top, memory_order_acquire);
    intptr_t bottom = atomic_load_explicit(&deque->bottom, memory_order_acquire);
    for (; top < bottom; ++top)
        declare((object_t**)&deque->entries[top & _deque_mask].o);
    declare(&deque->next);
}

EXPORT int32_t thread_current_id(void) {
    return yafl_worker.id;
}


// The owner's: does its deque hold `limit` entries or more? It reads `top`, on a
// line that thieves write, only when what it knows of it does not settle that.
static inline bool _fuller_than(deque_t* deque, intptr_t limit) {
    intptr_t bottom = atomic_load_explicit(&deque->bottom, memory_order_relaxed);
    if (LIKELY(bottom - deque->top_seen < limit))
        return false;
    // Acquire: a thief has read an entry before it moved `top` past it, so the
    // owner can use the place again (_push).
    deque->top_seen = atomic_load_explicit(&deque->top, memory_order_acquire);
    return bottom - deque->top_seen >= limit;
}


// ── THE BACKLOG ─────────────────────────────────────────────────────────────
//
// A [future] forks while the pool has fewer than YAFL_TASK_BACKLOG entries
// waiting for each of its workers, in whichever deques they are, and runs in
// place once it has as many. It asks at every call, so the answer must be cheap,
// and a count that all the workers write is not. So each worker now and then adds
// up what the others hold, and from then on checks only its own deque against the
// room they leave it, for so many pushes.
//
// What it knows is soon out of date. That costs a few forks more or fewer, as long
// as nobody goes short, and two rules see to that. A deque always has room for one
// entry, so a worker that forks at all has something to steal. And a worker that
// looks for work in vain has the others count again (_ask_for_work).
//
// A worker whose deque is full leaves itself a note of that, so a call that runs
// in place has one thing to read. Whoever takes an entry tears it off.
static intptr_t _backlog_limit = 0;   // the whole pool's; 0: every fork runs in place
static intptr_t _count_every   = 0;   // for how many pushes a count of the others is good

static inline intptr_t _entries_in(deque_t* deque) {
    intptr_t entries = atomic_load_explicit(&deque->bottom, memory_order_relaxed)
                     - atomic_load_explicit(&deque->top, memory_order_relaxed);
    return entries > 0 ? entries : 0;   // its owner may be about to find it empty (_take)
}

static void _count_room(deque_t* deque) {
    intptr_t room = _backlog_limit;
    for (int32_t index = 0; index < _queues->length; ++index)
        if (_deque_of(index) != deque)
            room -= _entries_in(_deque_of(index));
    deque->room     = room < 1 && _backlog_limit > 0 ? 1 : room;
    deque->count_at = atomic_load_explicit(&deque->bottom, memory_order_relaxed) + _count_every;
}

static inline bool _count_is_old(deque_t* deque) {
    return atomic_load_explicit(&deque->bottom, memory_order_relaxed) >= deque->count_at;
}

static NOINLINE bool _is_full(deque_t* deque) {
    if (_count_is_old(deque) || atomic_load_explicit(&deque->note, memory_order_relaxed) == WORKER_HUNGRY) {
        atomic_store_explicit(&deque->note, NOTHING_NOTED, memory_order_relaxed);
        _count_room(deque);
        if (!_fuller_than(deque, deque->room))
            return false;
    }
    atomic_store_explicit(&deque->note, DEQUE_FULL, memory_order_relaxed);
    return true;
}

static inline bool _has_room(deque_t* deque) {
    return atomic_load_explicit(&deque->note, memory_order_relaxed) != DEQUE_FULL
        && (LIKELY(!_count_is_old(deque) && !_fuller_than(deque, deque->room)) || !_is_full(deque));
}

static inline void _tear_off_note(deque_t* deque) {
    if (atomic_load_explicit(&deque->note, memory_order_relaxed) == DEQUE_FULL)
        atomic_store_explicit(&deque->note, NOTHING_NOTED, memory_order_relaxed);
}

// Is a [future] to fork? Advisory: a stale answer costs one fork or one step in
// place too many, and a recursion asks again at every level.
EXPORT bool thread_work_accepting(void) {
    deque_t* deque = _my_deque;
    return deque != NULL && _has_room(deque);
}


// ── WAKING ──────────────────────────────────────────────────────────────────
//
// A push wakes a sleeper only when nobody is searching already, and a searcher that
// finds work passes the wake on, so a burst of forks makes one system call rather
// than one each. One that is woken counts as searching from then on.
//
// But that one may have to wait for a processor, and one that has given way may not
// get its processor back for a whole time slice, which is milliseconds. If all relied
// on it, another processor could stand idle for as long, with work waiting. So one
// that is away does not count, unless it looked only a moment ago and so is likely to
// be back at once. And whoever relies on either WATCHES for it: it reads the clock
// after each of its turns, until somebody has looked for work (_plan_turns). If nobody
// does, and the turns are not tiny, it wakes another.
//
// Yet to wake more workers than there are processors for does harm. All of them get
// their turns, so more work is in the making and in memory, and none of it is done any
// sooner. It is CROWDED when as many workers have work as there are processors, and
// the last one to be woken had to wait for one. (Either alone says little. Workers may
// be blocked, and then others can well use the processors. And the kernel may have put
// the one that waited behind a busy worker, though another processor was free.) Then
// one that finds work does not pass the wake on, and one that watches does not wake
// another. A push still wakes a sleeper when nobody searches, and what comes from
// outside never waits for this.
static thread_local int64_t  _watches_since = 0;   // or 0: it relies on nobody
static thread_local uint32_t _planned_on    = 0;   // the turn on which it last read the clock (WHOSE TURN IT IS)
static thread_local uint32_t _next_plan     = 1;   // ...and the one on which it is to read it next

static void _watch(int64_t since) {
    if (_watches_since == 0)
        _next_plan = _planned_on;   // that is past, so it is the next one
    _watches_since = since;
}

static inline bool _nobody_searches(void) {
    return atomic_load_explicit(&_searching, memory_order_relaxed)
        <= atomic_load_explicit(&_away, memory_order_relaxed);
}

// The signal is given without the lock. The kernel may well hand this worker's
// processor to the one it wakes, and then all who look for a sleeper would wait for
// the lock until this worker has a processor again.
static NOINLINE void _wake_a_sleeper(void) {
    int64_t now    = thread_now();
    int32_t length = _queues->length;
    for (int32_t offset = 1; offset <= length; ++offset) {
        worker_queue_t* queue = &_queues->array[(yafl_worker.id + offset) % length];
        if (!__atomic_load_n(&queue->asleep, __ATOMIC_ACQUIRE))
            continue;
        pthread_mutex_lock(&queue->lock);
        bool wake = queue->asleep && !queue->woken;
        if (wake) {
            // Counted as searching from here, not from when it gets going, so
            // that the pushes meanwhile wake nobody else.
            queue->woken    = true;
            queue->woken_at = now;
            atomic_fetch_add(&_searching, 1);
            atomic_fetch_sub(&_sleepers, 1);
        }
        pthread_mutex_unlock(&queue->lock);
        if (wake) {
            atomic_store_explicit(&_looked_at, now, memory_order_relaxed);
            _watch(now);
            pthread_cond_signal(&queue->cond);
            return;
        }
    }
}

static NOINLINE void _wake_or_watch(void) {
    int64_t looked_at = atomic_load_explicit(&_looked_at, memory_order_relaxed);
    if (atomic_load_explicit(&_away, memory_order_relaxed) > 0 && thread_now() - looked_at < AWAY_NS)
        _watch(looked_at);
    else
        _wake_a_sleeper();
}

// After a push. It must not miss a worker that is just falling asleep: either
// the push sees the sleeper, or the sleeper's last look sees what was pushed
// (_sleep). That takes a full fence between the store and the load on each side.
static inline void _wake_if_needed(void) {
    atomic_thread_fence(memory_order_seq_cst);
    if (UNLIKELY(atomic_load_explicit(&_sleepers, memory_order_acquire) > 0) && _nobody_searches())
        _wake_or_watch();
}

static inline int32_t _workers_with_work(void) {
    return _queues->length - atomic_load_explicit(&_sleepers, memory_order_relaxed)
                           - atomic_load_explicit(&_searching, memory_order_relaxed);
}

static inline bool _is_crowded(void) {
    return atomic_load_explicit(&_came_late, memory_order_relaxed) && _workers_with_work() >= _processors;
}

// This worker has just read the clock. Is it to do so again after its next turn?
static bool _still_watches(int64_t now, bool has_work_for_others) {
    int64_t looked_at = atomic_load_explicit(&_looked_at, memory_order_relaxed);
    if (atomic_load_explicit(&_sleepers, memory_order_relaxed) == 0) {
        _watches_since = 0;
    } else if (has_work_for_others && now - looked_at > STUCK_NS && !_is_crowded()) {
        atomic_store_explicit(&_came_late, true, memory_order_relaxed);   // the last one has, by now
        _wake_a_sleeper();
    } else if (looked_at > _watches_since || now - _watches_since > STUCK_NS) {
        _watches_since = 0;
    }
    return _watches_since != 0;
}


// ── the deque's operations ──────────────────────────────────────────────────

// The owner's. False when the deque is full.
static inline bool _push(deque_t* deque, object_t* o, void* f) {
    if (UNLIKELY(_fuller_than(deque, _deque_mask + 1)))
        return false;
    intptr_t bottom = atomic_load_explicit(&deque->bottom, memory_order_relaxed);
    deque_entry_t* entry = &deque->entries[bottom & _deque_mask];
    atomic_store_explicit(&entry->o, o, memory_order_relaxed);
    atomic_store_explicit(&entry->f, f, memory_order_relaxed);
    atomic_store_explicit(&deque->bottom, bottom + 1, memory_order_release);
    _wake_if_needed();
    return true;
}

// The owner's, on its `turn`: the newest entry.
static inline bool _take(deque_t* deque, uint32_t turn, fun_t* work) {
    intptr_t bottom = atomic_load_explicit(&deque->bottom, memory_order_relaxed) - 1;
    // `top` only grows, so a stale one that says empty is right.
    if (bottom < atomic_load_explicit(&deque->top, memory_order_relaxed)) {
        deque->emptied_on = turn;
        return false;
    }
    atomic_store_explicit(&deque->bottom, bottom, memory_order_relaxed);
    atomic_thread_fence(memory_order_seq_cst);
    intptr_t top = atomic_load_explicit(&deque->top, memory_order_relaxed);
    bool taken = top <= bottom;
    if (taken) {
        deque_entry_t* entry = &deque->entries[bottom & _deque_mask];
        work->o = atomic_load_explicit(&entry->o, memory_order_relaxed);
        work->f = atomic_load_explicit(&entry->f, memory_order_relaxed);
        if (top < bottom) {
            _tear_off_note(deque);
            return true;
        }
        // The last entry: a thief may be after it too.
        taken = atomic_compare_exchange_strong_explicit(&deque->top, &top, top + 1,
                                                        memory_order_seq_cst, memory_order_relaxed);
    }
    atomic_store_explicit(&deque->bottom, bottom + 1, memory_order_relaxed);
    _tear_off_note(deque);
    deque->emptied_on = turn;
    return taken;
}

// Anyone's: the oldest entry.
static bool _steal(deque_t* deque, fun_t* work) {
    intptr_t top = atomic_load_explicit(&deque->top, memory_order_acquire);
    atomic_thread_fence(memory_order_seq_cst);
    if (top >= atomic_load_explicit(&deque->bottom, memory_order_acquire))
        return false;
    deque_entry_t* entry = &deque->entries[top & _deque_mask];
    work->o = atomic_load_explicit(&entry->o, memory_order_relaxed);
    work->f = atomic_load_explicit(&entry->f, memory_order_relaxed);
    GC_MARK_SEEN((object_t*)work->o);   // before the exchange, as gc_cas shades (object.c)
    if (!atomic_compare_exchange_strong_explicit(&deque->top, &top, top + 1,
                                                 memory_order_seq_cst, memory_order_relaxed))
        return false;
    _tear_off_note(deque);
    return true;
}


// ── the inbox's operations ──────────────────────────────────────────────────

// Store `next` into `task`'s queue link, under the queue's lock. The link is
// _Atomic, so a store macro's plain assignment would be sequentially
// consistent: a locked exchange, which the lock makes pointless.
static inline void _set_next(task_t* task, task_t* next) {
    GC_WRITE_BARRIER_IN(task, task->next, 1);
    atomic_store_explicit(&task->next, next, memory_order_relaxed);
}

static void _inbox_push(worker_queue_t* queue, task_t* task) {
    atomic_store_explicit(&task->next, (task_t*)NULL, memory_order_relaxed);
    pthread_mutex_lock(&queue->lock);
    // Both links publish: once linked, the queue may be this task's only
    // reference, and the tail it is linked behind may be one this cycle never
    // scans. A queue's head lives in the heap object `_queues`.
    // No fence between the link and the flag: a cycle opens only once this
    // thread has passed a safe point (THE OPENING HANDSHAKE, object.c), so if
    // the flag reads down here, the link is in place before any thread's scan.
    if (queue->tail)
        _set_next(queue->tail, task);
    else
        GC_STORE_IN(_queues, queue->head, 1, task);
    GC_MARK_SEEN((object_t*)task);
    queue->tail = task;
    bool asleep = queue->asleep;
    bool wake   = asleep && !queue->woken;
    if (wake) {
        queue->woken    = true;
        queue->woken_at = thread_now();
        atomic_fetch_add(&_searching, 1);
        atomic_fetch_sub(&_sleepers, 1);
    }
    pthread_mutex_unlock(&queue->lock);
    if (wake)
        pthread_cond_signal(&queue->cond);   // without the lock (_wake_a_sleeper)
    if (!asleep)
        _wake_if_needed();   // its owner is busy: another worker may take it
}

// The oldest entry, or NULL if empty. Non-blocking, and lock-free when empty.
static task_t* _inbox_pop(worker_queue_t* queue) {
    if (__atomic_load_n(&queue->head, __ATOMIC_RELAXED) == NULL)
        return NULL;
    pthread_mutex_lock(&queue->lock);
    task_t* task = queue->head;
    if (task) {
        // Both stores delete an edge the snapshot may still need, so both are
        // barriered: the head's to the popped task (afterwards held only by C
        // locals, while the queues may be scanned after this thread's stack),
        // and the task's to its successor (afterwards held only by the head,
        // if `task` is walked after the clear).
        GC_STORE_MUTABLE_IN(_queues, queue->head, 1, atomic_load_explicit(&task->next, memory_order_relaxed));
        if (queue->head == NULL) queue->tail = NULL;
        _set_next(task, NULL);
    }
    pthread_mutex_unlock(&queue->lock);
    return task;
}


// ── the IO done ─────────────────────────────────────────────────────────────

// Pushed by the IO threads, newest first, and taken whole by any worker. A job
// is a root until it has been finished (io_thread.c).
static _Atomic(io_job_t*) _jobs_done = NULL;

HIDDEN void thread_job_done(io_job_t* job) {
    io_job_t* newest = atomic_load_explicit(&_jobs_done, memory_order_relaxed);
    do
        job->next = newest;
    while (!atomic_compare_exchange_weak(&_jobs_done, &newest, job));
    _wake_if_needed();
}

static bool _take_from_inbox(worker_queue_t* queue, fun_t* work) {
    *work = (fun_t){ .o = _inbox_pop(queue), .f = NULL };   // clean-stack fire: a deferred continuation
    return work->o != NULL;
}

// The oldest job done, to finish now; the others go where idle workers can
// steal them.
static bool _take_job_done(deque_t* deque, fun_t* work) {
    if (atomic_load_explicit(&_jobs_done, memory_order_relaxed) == NULL)
        return false;
    io_job_t* job = atomic_exchange(&_jobs_done, NULL);
    if (job == NULL)
        return false;
    while (job->next != NULL) {
        io_job_t* older = job->next;
        if (!_push(deque, (object_t*)job, (void*)_io_finish))
            thread_job_done(job);
        job = older;
    }
    *work = (fun_t){ .o = job, .f = (void*)_io_finish };
    return true;
}

static bool _take_from_outside(deque_t* deque, worker_queue_t* queue, fun_t* work) {
    return _take_from_inbox(queue, work) || _take_job_done(deque, work);
}


// ── running dry ─────────────────────────────────────────────────────────────
//
// A worker with nothing to do LOOKS for work for a moment before it sleeps, less
// and less often, as every look takes a cache line from whoever is to write it.
//
// THE THIEF'S PATIENCE. To move work to another worker costs the two of them some
// ten cache misses, a microsecond or more in all: one or two for the entry, and
// the rest as the work's frame goes over and its result comes back. The owner
// may well run a small fork itself in less time than that. A fork does not say
// how large it is, but a thief learns. When what it stole last has kept it
// busy for long, it takes the next at once. When not, it leaves an entry alone
// until it has waited for a while, and each time that this proves wrong, for
// twice as long. So a program that forks nothing but crumbs keeps them, and one
// whose forks are worth it shares them at once.
//
// GIVING WAY. What a thread looks for may be waiting for this very processor, so
// after a moment it gives way to others there. If any were there, a worker among
// them has better things to do with the processor, so when somebody else is searching
// too, this one sleeps. And one of them may have a long time to compute. Then this
// thread is gone for a whole time slice, which is milliseconds.
//
// For forks that is worth it: it happens where there are more workers than
// processors, and there it costs more to be in the way. It is not where IO is
// awaited, as all IO would wait. But a thread that looks for IO can tell which of
// the two it has met. When it has looked in vain, and what it looked for came as
// soon as it slept, it was in the way: from then on it gives way. When it was gone
// for long, it stays put again, until being in the way has cost it as much.
static thread_local int64_t _patience_ns = LEAST_PATIENCE_NS;
static thread_local int64_t _stole_at    = 0;   // when, if what it stole is all it has done since
static thread_local enum { ALONE, SHARED, NOT_KNOWN } _processor;   // are others there? (when it last gave way)
static thread_local bool    _gives_way   = false;   // though it looks for IO
static thread_local int64_t _lost_ns     = 0;       // when it was gone for long, less what staying has cost since

HIDDEN int64_t thread_now(void) {
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return now.tv_sec * 1000000000ll + now.tv_nsec;
}

HIDDEN int64_t thread_look(int64_t began, bool for_io, _Atomic(int32_t)* away) {
    int64_t now  = thread_now();
    int64_t wait = (now - began) / 8;
    int64_t next = now + (wait < 100 ? 100 : wait < 8000 ? wait : 8000);
    do {
        if (for_io ? !_gives_way : now - began < LOOK_FIRST_NS) {
            cpu_relax();
            now = thread_now();
            continue;
        }
        int64_t left = now;
        // Not where it is alone, as `away` is on a cache line that others read.
        bool counted = away != NULL && _processor != ALONE;
        if (counted)
            atomic_fetch_add(away, 1);
        sched_yield();
        if (counted)
            atomic_fetch_sub(away, 1);
        now        = thread_now();
        _processor = now - left > ALONE_NS ? SHARED : ALONE;
        if (now - left > SOON_NS) {
            _gives_way = false;
            _lost_ns   = now - left;
        }
    } while (now < next);
    return now;
}

HIDDEN void thread_slept(int64_t from, int64_t to) {
    if (to - from < SOON_NS) {
        _lost_ns  -= thread_look_ns;
        _gives_way = _lost_ns <= 0;
    }
}

static bool _any_from_outside(void) {
    if (atomic_load_explicit(&_jobs_done, memory_order_relaxed) != NULL)
        return true;
    for (int32_t index = 0; index < _queues->length; ++index)
        if (__atomic_load_n(&_queues->array[index].head, __ATOMIC_RELAXED) != NULL)
            return true;
    return false;
}

static bool _any_in_deques(void) {
    for (int32_t index = 0; index < _queues->length; ++index)
        if (_entries_in(_deque_of(index)) > 0)
            return true;
    return false;
}

// What a thief has seen at the top of each deque, and since when. `top` moves
// whenever the entry there goes.
typedef struct {
    intptr_t top[MAX_WORKERS];
    int64_t  since[MAX_WORKERS];
} seen_t;

// The worker to take work from, or -1: from its inbox, or a thief's patience is
// up. Its own index stands for IO that is done.
static int32_t _worth_taking(seen_t* seen, int64_t now) {
    int32_t self = yafl_worker.id, length = _queues->length;
    if (atomic_load_explicit(&_jobs_done, memory_order_relaxed) != NULL
            || __atomic_load_n(&_queues->array[self].head, __ATOMIC_RELAXED) != NULL)
        return self;
    for (int32_t offset = 1; offset < length; ++offset) {
        int32_t victim = (self + offset) % length;
        if (__atomic_load_n(&_queues->array[victim].head, __ATOMIC_RELAXED) != NULL)
            return victim;
        deque_t* deque = _deque_of(victim);
        intptr_t top = atomic_load_explicit(&deque->top, memory_order_relaxed);
        if (atomic_load_explicit(&deque->bottom, memory_order_relaxed) <= top) {
            seen->since[victim] = 0;
            continue;
        }
        if (seen->since[victim] == 0 || seen->top[victim] != top) {
            seen->top[victim]   = top;
            seen->since[victim] = now;
        }
        if (now - seen->since[victim] >= _patience_ns)
            return victim;
    }
    return -1;
}

// Wait until there may be work. True when there already is.
static bool _sleep(worker_queue_t* queue) {
    pthread_mutex_lock(&queue->lock);
    __atomic_store_n(&queue->asleep, true, __ATOMIC_RELEASE);
    pthread_mutex_unlock(&queue->lock);
    atomic_fetch_add(&_sleepers, 1);
    // While others look, they see to it that no work is missed; the last one has
    // to look once more.
    atomic_fetch_sub(&_searching, 1);
    atomic_thread_fence(memory_order_seq_cst);   // pairs with _wake_if_needed's
    bool found = _nobody_searches() && (_any_from_outside() || _any_in_deques());
    pthread_mutex_lock(&queue->lock);
    while (!found && !queue->woken && queue->head == NULL)
        pthread_cond_wait(&queue->cond, &queue->lock);
    // Whoever wakes a sleeper moves it from one count to the other.
    if (queue->woken) {
        atomic_store_explicit(&_came_late, thread_now() - queue->woken_at > LATE_NS, memory_order_relaxed);
    } else {
        atomic_fetch_add(&_searching, 1);
        atomic_fetch_sub(&_sleepers, 1);
    }
    queue->woken = false;
    __atomic_store_n(&queue->asleep, false, __ATOMIC_RELEASE);
    pthread_mutex_unlock(&queue->lock);
    return found;
}

// A new worker does not look: it may have to wait for the kernel to find it a
// processor, behind a worker that is busy (GIVING WAY). Woken, it has one.
static thread_local bool _placed = false;

// The others may be running work in place that they would fork if they counted
// again.
static void _ask_for_work(void) {
    for (int32_t index = 0; index < _queues->length; ++index)
        if (index != yafl_worker.id)
            atomic_store_explicit(&_deque_of(index)->note, WORKER_HUNGRY, memory_order_relaxed);
}

// Look, and sleep, until there is work worth taking, and answer whose
// (_worth_taking). Wrapped in a NOINLINE'd helper so that
// gc_update_stack_and_registers (called from gc_io_begin) captures a stack
// address deeper than gc_declare_thread's captured address — the GC relies on
// stack_lower < stack_upper and using a separate function here guarantees the
// extra frame.
static thread_local int64_t _rested_ns = 0;   // in all, since this worker last planned its turns

// May this worker look on, or should it sleep? No more than half of them look at
// once: the rest would only get in the way of those with work. One always may if there
// is IO to wait for.
static inline bool _may_look(bool for_io) {
    int32_t searching = atomic_load_explicit(&_searching, memory_order_relaxed);
    if (searching == 1)
        return for_io || _queues->length > 1;
    return 2 * searching <= _queues->length && _processor != SHARED;
}

static int32_t __attribute__((noinline)) _rest(worker_queue_t* queue) {
    gc_io_begin();
    if (!_searching_now) {
        _searching_now = true;
        atomic_fetch_add(&_searching, 1);
    }
    _processor    = NOT_KNOWN;
    seen_t  seen  = { .since = { 0 } };
    int64_t now   = thread_now(), rested_at = now;
    int64_t began = now, until = now + thread_look_ns;
    if (_stole_at != 0) {
        _patience_ns = now - _stole_at >= WORTH_STEALING_NS ? 0
                     : _patience_ns < LEAST_PATIENCE_NS     ? LEAST_PATIENCE_NS
                     : _patience_ns < MOST_PATIENCE_NS      ? 2 * _patience_ns : _patience_ns;
        _stole_at = 0;
    }
    int32_t victim;
    for (bool asked = false; (victim = _worth_taking(&seen, now)) < 0; asked = true) {
        if (!asked)
            _ask_for_work();
        bool for_io = atomic_load_explicit(&io_jobs_in_flight, memory_order_relaxed) > 0;
        if (_placed && now < until && _may_look(for_io)) {
            now = thread_look(began, for_io, &_away);
            atomic_store_explicit(&_looked_at, now, memory_order_relaxed);
            continue;
        }
        int64_t slept_at = now;
        bool    found    = _sleep(queue);   // work that it has seen, but left, is there yet
        now = thread_now();
        if (!found) {
            if (for_io && slept_at >= until)
                thread_slept(slept_at, now);
            began = now;
        }
        _placed = true;
        until   = now + thread_look_ns;
    }
    if (victim != yafl_worker.id)
        _stole_at = now;
    _rested_ns += now - rested_at;
    _count_room(_my_deque);
    gc_io_end();
    return victim;
}

// Is the [future] function that is starting to fork its body? (future_yield, which
// has answered already where the deque is known to be full.) Past the backlog
// limit it is not, unless the stack is deep: a recursion that has filled the deque
// would otherwise go on down the C stack until that overflowed. Forked, it
// suspends its callers and goes on from a clean stack.
HIDDEN bool thread_fork_wanted(void) {
    deque_t* deque = _my_deque;
    return _has_room(deque)
        || (_backlog_limit > 0 && !_fuller_than(deque, _deque_mask + 1)
            && (char*)__builtin_frame_address(0) <= yafl_worker.deep);
}

// This worker has work again. If it was the last one searching, the pushes it
// kept quiet meanwhile may have left more: wake the next (WAKING).
static inline void _found_work(void) {
    if (_searching_now) {
        _searching_now = false;
        atomic_fetch_sub(&_searching, 1);
        atomic_thread_fence(memory_order_seq_cst);   // pairs with _wake_if_needed's
        if (_nobody_searches() && (_any_from_outside()
                || (!_is_crowded() && _any_in_deques())))
            _wake_if_needed();
    }
}

// ── WHOSE TURN IT IS ────────────────────────────────────────────────────────
//
// A worker starts its newest work first. A fork that halves its range then
// finishes one half before it opens the other, and little is in the making at a
// time, most of it still in the cache. Three things ask for the oldest instead.
//
// Where turns are long, what is still in the cache is no gain to speak of. There the
// oldest goes first throughout: it is the largest, so what it forks is enough to go
// round for longest. As a turn that does nothing but fork is tiny even there, one long
// turn counts for twice as long as it took.
//
// Work must not wait for ever, however much new work keeps coming. So when the oldest
// has not gone first for a while, it does. Not sooner: opened by its owner, the
// largest piece of work there is, a half of all of it perhaps, is lost to a thief that
// is on its way.
//
// For both the worker reads the clock. That takes as long as a tiny turn, so it does
// so less and less often, up to a limit, but always often enough for the length that
// turns have just been.
//
// And where the forks are tiny and there is no end of them, it pays to have the
// backlog full, as the calls then run in place (THE BACKLOG). Newest first never
// fills it, however many forks there are. The oldest, which are the largest, soon
// do. But a small recursion is over before that has paid. So a worker opens its
// oldest only once it has had tiny turns for a good while without ever running out,
// and for as long as they go on to fork. (The backlog is the pool's: the fewer the
// workers with work, the more of it falls to each, and the longer that while.) One
// that does not was a leaf, with likely more behind it, so then the newest goes
// first again for a time, and for twice as long at each such leaf.
//
// What comes from outside, IO that is done above all, has waited longer than
// most of what is here, and the sooner it goes on, the sooner it asks for more
// IO. It gets every other turn.
static thread_local bool     _tiny_turns   = false;
static thread_local uint32_t _long_run     = LONG_RUN_TURNS;
static thread_local bool     _long_turns   = false;
static thread_local int64_t  _long_until   = 0;   // when the last long turn no longer counts
static thread_local int64_t  _planned_at   = 0;   // when it last read the clock
static thread_local int64_t  _oldest_at    = 0;   // when the oldest last went first, or may have come
static thread_local uint32_t _opened_on    = 0;   // the turn on which it last opened its oldest
static thread_local uint32_t _turns_off    = 0;   // ...and for how many turns from then the oldest stand back, if it was a leaf

// How many more turns, at most, until the clock is to be read again?
static uint32_t _turns_to_plan(uint32_t turns, int64_t each) {
    if (each >= LONG_TURN_NS)
        return 1;
    uint32_t more = 2 * turns < MOST_TURNS_PER_PLAN ? 2 * turns : MOST_TURNS_PER_PLAN;
    return each * more <= LONG_TURN_NS ? more : (uint32_t)(LONG_TURN_NS / each);
}

// Read the clock: has the oldest waited too long?
static NOINLINE bool _plan_turns(deque_t* deque, uint32_t turn) {
    int64_t  now   = thread_now();
    uint32_t turns = turn - _planned_on;
    int64_t  each  = (now - _planned_at - _rested_ns) / turns;
    _tiny_turns    = each < TINY_TURN_NS;
    int32_t busy   = _workers_with_work();
    _long_run      = LONG_RUN_TURNS * (uint32_t)_queues->length / (uint32_t)(busy > 0 ? busy : 1);
    // Nothing there has waited since before the deque was last empty.
    bool young     = turn - deque->emptied_on <= turns;
    bool overdue   = !young && now - _oldest_at > OLDEST_AFTER_NS;
    if (each >= LONG_TURN_NS)
        _long_until = now + 2 * each;
    _long_turns    = now < _long_until;
    if (young || overdue || _long_turns)
        _oldest_at = now;

    bool watches   = _still_watches(now, !_tiny_turns && _fuller_than(deque, 1));
    _next_plan     = turn + (watches ? 1 : _turns_to_plan(turns, each));
    _planned_on    = turn;
    _planned_at    = now;
    _rested_ns     = 0;
    return overdue;
}

// Turns are told apart by their ages, not by which came first: less than a minute of
// tiny turns and `turn` starts again from 0.
static inline bool _oldest_first(deque_t* deque, uint32_t turn) {
    bool overdue = UNLIKELY((int32_t)(turn - _next_plan) >= 0) && _plan_turns(deque, turn);
    bool filling = UNLIKELY(turn - deque->emptied_on >= _long_run)
        && _tiny_turns && turn - _opened_on > _turns_off;
    return (overdue || _long_turns || filling) && _fuller_than(deque, 1);
}

static inline void _run(fun_t work) {
    if (work.f)
        ((object_t*(*)(object_t*, object_t*))work.f)(work.o, task_yielded());
    else
        _task_fire(work.o);
}

// Run this worker's own oldest work, and learn whether that was any use: whether
// it has gone on to fork.
static inline void _open(deque_t* deque, uint32_t turn, fun_t work) {
    intptr_t bottom = atomic_load_explicit(&deque->bottom, memory_order_relaxed);
    _run(work);
    bool forked = atomic_load_explicit(&deque->bottom, memory_order_relaxed) > bottom;
    _opened_on  = turn;
    _turns_off  = forked ? 0 : _turns_off == 0 ? 4 : _turns_off < MOST_TURNS_OFF ? 2 * _turns_off : _turns_off;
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
        if (vt == (vtable_t*)&TASK_OBJ_VTABLE || vt->implements_array[0] == (vtable_t*)&TASK_OBJ_VTABLE)
            int_status = ((task_obj_t*)arg)->result;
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
    yafl_worker.id = (int32_t)(intptr_t)param;
    gc_declare_thread((void*)declare_local_roots_thread, &yafl_worker, &stack_anchor);
    _thread_work(param);
    return NULL;
}

static NOINLINE void _thread_work(void* param) {
    if (param == (void*)0) {
        _thread_init();
    }

    intptr_t thread_id = (intptr_t)param;
    worker_queue_t* queue = &_queues->array[thread_id];
    deque_t* deque = _deque_of((int32_t)thread_id);
    _count_room(deque);
    _my_deque     = deque;
    yafl_worker_note = &deque->note;
    yafl_worker.deep = (char*)__builtin_frame_address(0) - DEEP_STACK_BYTES;

    // Start the GC once every worker has registered its stack — but BEFORE
    // thread 0 runs the entry point. A fully-synchronous main() never returns
    // from __entrypoint__ (it runs to completion and exits there), so decrementing
    // after the entry-point call left the countdown stuck at 1 and the collector
    // never started — the heap then just filled until OOM.
    if (atomic_fetch_sub(&_thread_countdown_to_gc_start, 1) == 1) {
        gc_start();
    }

    if (thread_id == 0) {
        _placed = true;
        __entrypoint__(NULL, (fun_t){ .f=__exit__, .o=NULL });
    }

    _planned_at = thread_now();
    for (uint32_t turn = 1;; ++turn) {
        // A worker that processes a long run of short, straight-line callbacks
        // (no loops of their own, so no backedge safe-points) would otherwise
        // never pass a safe-point: this dispatch loop is its only recurring
        // backedge, so it carries one. ([tail] functions do NOT come through
        // here per iteration — they lower to in-function loops; the queue is
        // involved only across suspensions.)
        GC_SAFE_POINT();

        // Every other turn.
        bool outside = turn % 2 != 0
            && (atomic_load_explicit(&_jobs_done, memory_order_relaxed) != NULL
                || __atomic_load_n(&queue->head, __ATOMIC_RELAXED) != NULL);
        bool oldest  = !outside && _oldest_first(deque, turn);

        object_t* next = deque->next;
        void* leaf = yafl_worker.leaf.f;
        if (leaf != NULL) {
            // The chain has suspended, and this worker is free to run the fork
            // it awaits. (Nobody idle loses by that: it is the only work here,
            // or there is older for them to steal.)
            if (next == NULL && !outside && !oldest) {
                // Its two halves are read one by one, as they were written just
                // now (task_yielded): one load of both would have to wait until
                // the stores are through.
                object_t* object = yafl_worker.leaf.o;
                yafl_worker.leaf = (fun_t){ NULL, NULL };
                task_chain_visible();
                _run((fun_t){ .f = leaf, .o = object });
                continue;
            }
            task_announce();
        } else if (yafl_worker.leaf_job != NULL) {
            task_announce();
        }
        if (next != NULL) {
            deque->next = NULL;
            if (!outside && !oldest) {
                _task_fire(next);
                continue;
            }
            thread_work_post(next);
        }
        fun_t work;
        if (outside) {
            if (!_take_from_outside(deque, queue, &work))
                continue;
        } else if (oldest) {
            if (_steal(deque, &work)) {
                _found_work();
                _open(deque, turn, work);
            }
            continue;
        } else if (!_take(deque, turn, &work) && !_take_from_outside(deque, queue, &work)) {
            int32_t whose = _rest(queue);
            if (whose == thread_id
                    || (!_take_from_inbox(&_queues->array[whose], &work) && !_steal(_deque_of(whose), &work)))
                continue;
        }
        _found_work();
        _run(work);
    }
}

// Those this process may run on.
static int32_t _count_processors(void) {
#ifdef __linux__
    cpu_set_t allowed;
    if (sched_getaffinity(0, sizeof allowed, &allowed) == 0)
        return CPU_COUNT(&allowed);
#endif
    long online = sysconf(_SC_NPROCESSORS_ONLN);
    return online < 1 ? 1 : (int32_t)online;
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

// Each deque can hold twice the pool's backlog: work that is not a fork goes there
// too, and does not ask for room.
static void _map_deques(intptr_t thread_count) {
    intptr_t entries = LEAST_DEQUE_ENTRIES;
    while (entries < 2 * _backlog_limit)
        entries *= 2;
    _deque_mask = entries - 1;
    // Only as much of it is ever in memory as is used.
    size_t size        = (size_t)(thread_count * entries) * sizeof(deque_entry_t);
    deque_entry_t* all = mmap(NULL, size, PROT_READ | PROT_WRITE, MAP_ANONYMOUS | MAP_PRIVATE, -1, 0);
    if (all == MAP_FAILED)
        abort_on_out_of_memory();
    for (intptr_t worker = 0; worker < thread_count; ++worker)
        _deques[worker].entries = all + worker * entries;
}

static void _thread_init() {
    intptr_t thread_count = _detect_thread_count();
    _processors           = _count_processors();
    _thread_countdown_to_gc_start = thread_count;

    // Backpressure threshold: YAFL_TASK_BACKLOG (default 1024) queued tasks
    // for each worker, in all the deques together. At this, [future]s are asked
    // to evaluate in place instead of forking; 0 means always. The default is
    // high so that a powerMap, which makes a task of every element, posts them
    // rather than running most of them in place.
    {
        intptr_t per_worker = 1024;
        const char* env = getenv("YAFL_TASK_BACKLOG");
        if (env && *env) {
            char* end;
            long n = strtol(env, &end, 10);
            if (*end == '\0' && n >= 0) per_worker = n < MOST_BACKLOG ? n : MOST_BACKLOG;
        }
        _backlog_limit = per_worker * thread_count;
        _count_every   = per_worker < 4 ? 1 : per_worker / 4;
        if ((env = getenv("YAFL_SEARCH_US")) && *env)
            thread_look_ns = strtoll(env, NULL, 10) * 1000;
    }
    _map_deques(thread_count);

    object_gc_init();

    _queues = array_create(_worker_queues_vt, thread_count, false);

    for (intptr_t index = 0; index < thread_count; ++index) {
        worker_queue_t* queue = &_queues->array[index];
        pthread_mutex_init(&queue->lock, NULL);
        pthread_cond_init(&queue->cond, NULL);
        queue->head = NULL;
        queue->tail = NULL;
        queue->asleep = queue->woken = false;
    }

    for (intptr_t index = 1; index < thread_count; ++index) {
        pthread_t thread;
        pthread_create(&thread, NULL, _thread_main_loop, (void*)index);
    }

    _io_threadpool_init();
}

// Work whose callback is ready to run: this worker's next, or, from a thread
// that is not a worker, its creator's.
EXPORT void thread_work_post(object_t* self) {
    if (_my_deque == NULL || !_push(_my_deque, self, NULL))
        _inbox_push(&_queues->array[((task_t*)self)->thread_id], (task_t*)self);
}

// A completed task whose callback this worker runs as soon as the function that
// completed it returns, which it is about to. Nothing can come between, so the
// task does not go through the deque.
HIDDEN void thread_work_next(object_t* self) {
    deque_t* deque = _my_deque;
    if (deque != NULL && deque->next == NULL)
        deque->next = self;
    else
        thread_work_post(self);
}

// Work for any worker. Idle ones steal, so this worker's own deque is the
// place for it.
EXPORT object_t* thread_work_post_parallel(object_t* self) {
    thread_work_post(self);
    return NULL;
}

// A [future] function's body, for any worker. The caller asked for room in the
// deque (thread_fork_wanted, thread_work_accepting), but other work may have
// taken that since: then it goes the way of any other callback.
HIDDEN void thread_fork(fun_t body) {
    if (UNLIKELY(!_push(_my_deque, body.o, body.f)))
        thread_dispatch(body);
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
