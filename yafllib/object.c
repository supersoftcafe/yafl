
#define OBJECT_HEADER_EXCLUSIONS

#include "yafl.h"
#include "gc_internal.h"
#include "prof.h"
#include "heapprof.h"
#include "tempdir.h"
#include <ctype.h>
#include <setjmp.h>
#include <stdio.h>
#include <string.h>
#include <time.h>
#include <sys/ioctl.h>
#include <unistd.h>


// Occupancy at or below which a survivor page is evacuated. Pages fuller than
// this are left alone: evacuating them copies nearly a page's worth of objects
// to win back nearly nothing. RUNTIME-TUNABLE (YAFL_GC_COMPACT_PERCENT, 0
// disables compaction entirely) because the band it does NOT cover is where
// the resident heap sits — a self-compile censuses ~44% of its in-use bytes as
// live, i.e. most pages sit above this threshold and keep their dead slots
// forever, and old-generation pages are offered to the evacuator only by a
// major, whose prune takes them in (their copies land on pages born old: see
// gc_old_copy_alloc).
#define COMPACT_THRESHOLD_PERCENT   33
#define REPROCESS_PAGE_COUNT        16

// ═══ COLLECTOR PROTOCOL — the one-page map ═══════════════════════════════════
//
// STAGES  (enum gc_stage, gc_internal.h; `stage` is the atomic word):
//
//   IDLE -> START -> STARTING -> SCAN_ROOTS -> MARK_SWEEP -> PRUNE -> IDLE ...
//
//   There are NO dedicated GC threads: every allocating worker drives the
//   machine through gc_fsa(), paced by its own allocation (see pacing below).
//   START, STARTING and SCAN_ROOTS are EXCLUSIVE — one executor at a time
//   under fsa_lock (STARTING's acknowledgements take no lock: THE OPENING
//   HANDSHAKE). MARK_SWEEP and PRUNE are PARALLEL — every caller becomes an
//   executor, takes no lock, and claims work page-by-page.
//
// OWNERSHIP  Page claims are the unit of parallelism: an executor pops a page
//   from pages_to_scan / pages_to_prune (under gc_pool_lock) and then owns it
//   — a claimed page is UNLINKED and invisible to the lists, and only its
//   owner writes `seen`. Two things reach in from outside: other executors'
//   marks, through atomic_seen, which the owner merges; and their back-edge
//   drains, which claim an object's scan by setting its `scanned` bit (the
//   owner's page pass claims with fetch-or, so a race scans an object twice,
//   never not at all). Concurrent requeues aimed at a claimed page park in
//   page->scanner.requeue_pending, consumed by the owner.
//
// LOCKS
//   fsa_lock      exclusive stages + all stage TRANSITIONS (CAS bool), and
//                 thread registration (gc_declare_thread), so a new thread
//                 knows which cycle its first root scan falls in.
//   gc_pool_lock  page-list surgery ONLY (O(1) sections; every splice on
//                 pages_to_scan/white/prune/old during parallel stages goes
//                 under it — no exceptions, that rule has been paid for
//                 twice). The hand-off stack of first-marked pages is
//                 lock-free to push and taken whole under this lock (THE
//                 HAND-OFF).
//   gc_in_fsa     thread-local re-entrancy guard: collector work that
//                 allocates (compaction refill) must not nest an executor.
//
// TRANSITIONS quiesce on gc_pages_in_flight == 0 — pages claimed but not yet
//   returned — NEVER on the executor count, which churns per paced step and
//   would starve the transition under sustained allocation. The last
//   executor whose step found no work re-verifies under fsa_lock and moves
//   the stage (gc_fsa_try_transition).
//
// PACING  Collection rate is proportional to allocation rate EXACTLY:
//   allocations advance gc_alloc_clock (pages); executors CAS-claim bounded
//   slices of the unclaimed backlog (gc_pace_credit). Aggregate claims can
//   never exceed aggregate allocation. How soon a cycle opens and how fast it
//   runs follow THE HEAP GOAL, set by what is live and not by the heap's
//   ceiling (see pacing below). The reserve gate in gc_page_alloc is the
//   backstop: a nearly-full heap stalls allocators into driving cycles
//   synchronously, and compaction's evacuation targets come from a reserve
//   ordinary allocation may not consume.
//
// MODULES  gc_stats.c (counters + [GC]/[GC TIME] reporting), gc_debug.c
//   (poison dangle check, YAFL_GC_HUNT census), mmap.c (page provider +
//   madvise scavenger), gc_internal.h (shared state + the pointer-window
//   walker). The allocation fast path is inline in yafl.h (generated code).
// ═════════════════════════════════════════════════════════════════════════════

// --- GC pacing --------------------------------------------------------------
//
// THE HEAP GOAL is the pages in use the collector is content with: a quarter
// more than the last cycle left live, up to twice that for a program whose
// collections are costly (gc_goal_percent_for), at least GC_HEAP_GOAL_FLOOR,
// never more than half the ceiling (YAFL_HEAP_SIZE). Up to the goal it does the
// least work it can. Past it, it does more, and more again as the heap nears
// twice the goal. The goal was half the ceiling and nothing else, so memory in
// use grew with YAFL_HEAP_SIZE whether or not that gained any speed (#242).
//
// Between cycles the collector DWELLS: the next cycle opens only once
// GC_PACE_IDLE_PAGES pages have been allocated since the last one ended, or
// sooner if the heap is past its goal (gc_dwell_for). A cycle traces what is
// live, so cycles run back to back trace the same survivors over and over (a
// long-lived chain grown by small steps: 10k cycles, two thirds of the CPU in
// the collector), while the young garbage a dwell lets pile up costs nothing
// to free. It does cost memory, and for longer than its own cycle: a page born
// in one cycle is first marked in the next, evacuated if sparse at that
// cycle's prune, and freed two prunes later, once nothing names its
// forwarders. What a heap holds beyond its live data is up to three cycles'
// allocation, not one.
//
// While a cycle runs, the rate of collection is linked directly to the rate of
// allocation, and the pacing is stated in PAGES, and nothing else: per page
// allocated,
//
//     scan  GC_PACE_SCAN_PAGES  (r) pages, and
//     prune GC_PACE_PRUNE_PAGES  (p) pages — INDEPENDENT of r: a lower scan
//     ratio stretches sweep completion and so grows the garbage backlog per
//     completed sweep, which is exactly when prune must NOT slow with it.
//
// r and p are the ratios while the heap is within its goal. Past it, BOTH
// double each time the room up to twice the goal halves (gc_pace_rate_for), so
// the collector as a whole works harder the further the heap outgrows its
// goal, and eases off again as usage falls. A heap that outgrows it with live
// data is not held back for long: the next cycle counts that data, and the
// goal moves up.
//
// The progress guarantee is STRUCTURAL: a cycle over S pages is scanned
// within S/r allocations — the world is scanned before the young set can grow
// by 1/r — and pruned within a further S/(16r); a fuller heap only shortens
// that. No emergency mode; the ratios
// outrun allocation by construction, and every gc_fsa call costs a similar,
// predictable quantum (a couple of page scans, or a few dozen page prunes —
// roughly the same wall time each; [GC LAT] under YAFL_GC_STATS shows the
// distribution). The relocation-reserve gate in gc_page_alloc remains the
// backstop for a genuinely full heap.
//
// Safe points do NO collection work of their own; they only repay catch-up
// debt recorded when an allocation-driven step failed to win fsa_lock
// (lag_counter + GC_SAFE_POINT_CATCH_UP, one bounded step per safe point).
//
// The dwell's allocation owes no collection work, so the cycle that follows
// it starts with its books squared (no catch-up burst for pages it never had
// to scan).
//
// YAFL_GC_STEP_PAGES overrides the scan ratio; YAFL_GC_PRUNE_PAGES overrides
// the prune ratio independently (default 64 = the old 16x-of-4 coupling's
// effective value): larger = more GC work per allocation = tighter heap,
// higher GC share of CPU. YAFL_GC_IDLE_PAGES overrides the dwell (0: none).
// YAFL_GC_HEAP_GOAL sets one percentage of the live pages for the goal,
// whatever collecting costs (over 100; 0: the goal is half the ceiling),
// YAFL_GC_HEAP_GOAL_FLOOR its floor, in pages.
#define GC_PACE_SCAN_PAGES  6     // pages scanned per page allocated, while the
                                  // heap is within its goal — THE knob; past
                                  // it the rate scales up (gc_scan_rate below).
                                  // Peak heap ≈ live x (r+1)/(r-1): r=2 is 3x
                                  // live (measured), r=6 is 1.4x. Higher than
                                  // with no dwell (4): a cycle that starts
                                  // later must finish sooner. Measured with
                                  // the dwell: 6 beat 8 and 4 on the
                                  // self-compile and the benchmark set.
#define GC_PACE_IDLE_PAGES  4096  // pages allocated between cycles (64 MiB),
                                  // while the heap is within its goal:
                                  // smaller dwells left a growing chain at
                                  // 3-4x the CPU of 1024; on the 6G
                                  // self-compile 4096 costs 6% less CPU than
                                  // 1024 for 10% more peak RSS (#134)
#define GC_PACE_PRUNE_PAGES 64    // pages pruned per page allocated, while the
                                  // heap is within its goal (prune is
                                  // cheap per page); deliberately NOT derived
                                  // from the scan ratio — see pacing comment
#define GC_PACE_CREDIT_MAX  16    // max allocation-pages consumed per gc_fsa
                                  // call; a backlog (multi-page allocation,
                                  // credit accrued across the roots phase)
                                  // drains over a few calls instead of
                                  // spiking one
#define GC_PACE_LAG_MAX     4096  // cap on a thread's accumulated catch-up debt
static unsigned gc_step_base  = GC_PACE_SCAN_PAGES;
static unsigned gc_prune_base = GC_PACE_PRUNE_PAGES;
static uint64_t gc_idle_pages = GC_PACE_IDLE_PAGES;
static _Atomic(uint64_t) gc_idle_since = 0;   // the clock when the last cycle ended
static unsigned gc_heap_goal_least, gc_heap_goal_most;   // defined with the heap goal (GC_HEAP_GOAL_PERCENT)
static size_t   gc_heap_goal_floor;                      // defined with the heap goal (GC_HEAP_GOAL_FLOOR)

static unsigned gc_compact_percent = COMPACT_THRESHOLD_PERCENT;
// The per-cycle COMPACTION BUDGET: pages a cycle may allocate as evacuation
// targets, set at cycle start to this percentage of the heap's free pages
// (YAFL_GC_COMPACT_FREE_PERCENT). Once the cycle's evacuations have allocated
// that many, compaction stops for the rest of the cycle and prune only
// prunes. Evacuation targets bypass the reserve gate, and with the pacing
// rates scaled up near a full heap a cycle's evacuations arrive faster than
// the allocation that funds them: unbounded, they ate the free runs that
// multi-page allocations need, and the heap fragmented into OOM sooner
// (PR #135). Tied to the free pages, the budget barely binds while the heap
// is roomy and binds hard as it fills.
#define GC_COMPACT_FREE_PERCENT_DEFAULT 25
static unsigned gc_compact_free_percent = GC_COMPACT_FREE_PERCENT_DEFAULT;
_Atomic(size_t) gc_sparse_compactions = 0;   // pages moved only for being in a sparse block (#134)
static _Atomic(size_t) gc_cycle_compact_pages = 0;   // evacuation-target pages this cycle
static size_t          gc_cycle_compact_limit = SIZE_MAX;
static _Atomic(size_t) gc_cycle_compact_skipped = 0; // candidates passed over at the limit

// Scavenger call-site knobs (the scavenger itself lives in mmap.c, with its
// own age/hysteresis tuning). The retain floor only smooths intra-cycle
// allocation — the free-age gate is what protects the churn's pages — so a
// small floor suffices and keeps small programs small. The budget bounds the
// madvise work done per cycle.
#define GC_SCAVENGE_RETAIN_FLOOR  256   // pages (4 MiB) of warm slack always kept
#define GC_SCAVENGE_BUDGET        1024  // max pages returned per cycle


// --- Debug toggles (all off by default) --------------------------------------
//
// YAFL_GC_POISON: memset reclaimed objects to 0x42 at prune time, and verify
// during marking that no live object's pointer field references a poisoned
// one (aborting with the offending edge). Turns a latent use-after-free into
// a deterministic, clearly-reported failure. Costs a memset per reclaimed
// object plus a field walk per scanned object — debugging only.
//
// YAFL_GC_STATS: GC diagnostics to stderr — a sampled progress line every 512
// page allocations plus a [GC TIME] summary at exit.
//
// YAFL_GC_HUNT (with YAFL_GC_STATS): exit-time heap census and retention
// hunt — see the heap-hunt comment further down.
//
// YAFL_GC_TRACE: a short history per heap page — allocated, pruned,
// evacuated, freed, with the slots each concerned — that
// gc_trace_explain prints for an address (gc_debug.c). Poison mode's DANGLE
// report and test_gc_mesh's corruption report call it.
EXPORT bool gc_debug_manual_mode = false;
bool gc_poison_enabled = false;
bool gc_stats_enabled  = false;
// YAFL_GC_GEN=0 disables the generational machinery (default ON). Gated at a
// single point — page promotion — so with it off no page ever becomes old and
// the skip paths, cards and major trigger are all inert.
static bool gc_gen_enabled    = true;
static size_t gc_promote_floor;   // defined with the generations (GC_PROMOTE_FLOOR_DEFAULT)
static unsigned gc_major_growth;  // defined with the generations (GC_MAJOR_GROWTH_PERCENT)
static void gc_read_config(void) {
    const char *e;
    if ((e = getenv("YAFL_GC_STEP_PAGES")) != NULL) {
        int base = atoi(e);
        if (base > 0) gc_step_base = (unsigned)base;
    }
    if ((e = getenv("YAFL_GC_PRUNE_PAGES")) != NULL) {
        int base = atoi(e);
        if (base > 0) gc_prune_base = (unsigned)base;
    }
    if ((e = getenv("YAFL_GC_IDLE_PAGES")) != NULL && atol(e) >= 0)
        gc_idle_pages = (uint64_t)atol(e);
    // 0 means something for these two, so an empty setting must not read as it.
    if ((e = getenv("YAFL_GC_HEAP_GOAL")) != NULL && isdigit((unsigned char)*e)
            && (atoi(e) == 0 || atoi(e) > 100))
        gc_heap_goal_least = gc_heap_goal_most = (unsigned)atoi(e);
    if ((e = getenv("YAFL_GC_HEAP_GOAL_FLOOR")) != NULL && isdigit((unsigned char)*e))
        gc_heap_goal_floor = (size_t)atol(e);
    if ((e = getenv("YAFL_GC_MAJOR_GROWTH")) != NULL && atoi(e) > 100)
        gc_major_growth = (unsigned)atoi(e);
    // 0 disables compaction; values above 100 are clamped (the evacuation set
    // can never exceed a page's slots).
    if ((e = getenv("YAFL_GC_COMPACT_PERCENT")) != NULL) {
        int pct = atoi(e);
        if (pct >= 0) gc_compact_percent = (unsigned)(pct > 100 ? 100 : pct);
    }
    if ((e = getenv("YAFL_GC_COMPACT_FREE_PERCENT")) != NULL) {
        int pct = atoi(e);
        if (pct >= 0) gc_compact_free_percent = (unsigned)(pct > 100 ? 100 : pct);
    }
    if ((e = getenv("YAFL_GC_PROMOTE_FLOOR")) != NULL && atol(e) > 0)
        gc_promote_floor = (size_t)atol(e);
    gc_poison_enabled = (e = getenv("YAFL_GC_POISON")) && e[0] && e[0] != '0';
    gc_trace_init();
    gc_stats_enabled  = getenv("YAFL_GC_STATS") != NULL;
    gc_gen_enabled    = !((e = getenv("YAFL_GC_GEN")) && e[0] == '0');
}


#ifndef NDEBUG
#define NOINLINE_DEBUG NOINLINE
#else
#define NOINLINE_DEBUG
#endif


EXPORT volatile bool gc_write_barrier_requested = false;



EXPORT void abort_on_vtable_lookup() {
    log_error_and_exit("Aborting due to vtable lookup issue", stderr);
}

EXPORT void abort_on_too_large_object() {
    log_error_and_exit("Aborting due to unsupported object size failure", stderr);
}

EXPORT void abort_on_heap_allocation_on_non_worker_thread() {
    log_error_and_exit("Aborting due to attempted allocation on uninitialised thread", stderr);
}

EXPORT void abort_on_array_bounds() {
    log_error_and_exit("Aborting due to array index out of bounds", stderr);
}




// The heap geometry (mask_bits_t, bitmap_t, slot_t, page_head_t, gc_page_t,
// SLOTS_PER_PAGE, MAX_OBJECT_SIZE, PAGE_MAGIC_NUMBER) lives in yafl.h — the
// allocation fast path is inlined into generated code and needs it there.
// These asserts cross-check the arithmetic stays true to GC_PAGE_SIZE.
static_assert(sizeof(gc_page_t) == GC_PAGE_SIZE, "Page size doesn't add up");
static_assert(sizeof(slot_t) == GC_SLOT_SIZE, "Slot size doesn't add up");

// list_element_t: gc_internal.h



static __attribute__((unused)) unsigned bitmap_count(const bitmap_t *bitmap) {
    unsigned count = 0;
    for (unsigned index = 0; index < sizeof(bitmap_t)/sizeof(mask_bits_t); ++index)
        count += __builtin_popcountll(bitmap->a[index]);
    return count;
}

// bitmap_fetch_set / atomic_bitmap_fetch_set live in yafl.h (the inline
// allocation fast path uses them).

static void bitmap_reset_all(bitmap_t *bitmap) {
    memset(bitmap, 0, sizeof(bitmap_t));
}

static bool bitmap_test(const bitmap_t *bitmap, unsigned bit) {
    return (bitmap->a[bit / GC_MASK_SIZE] & (((mask_bits_t)1) << (bit % GC_MASK_SIZE))) != 0;
}

static bool bitmap_test_all(const bitmap_t *bitmap) {
    mask_bits_t result = 0;
    for (unsigned index = 0; index < sizeof(bitmap_t)/sizeof(mask_bits_t); ++index)
        result |= bitmap->a[index];
    return result != 0;
}

// PEEK BEFORE THE LOCKED EXCHANGE (all three merges below). `atomic_seen` is
// empty for the overwhelming majority of merges — the mutator marks only what
// it actually overwrites — yet an unconditional exchange pays a locked RMW and
// a store-buffer drain (~20-40 cycles) on all 8 words regardless. A page pop
// runs two or three of these merges and prune runs a fourth, so at 27.16M pops
// that is ~0.5-0.7 BILLION locked operations per self-compile, nearly all of
// them exchanging zero for zero. mark_object already takes exactly this
// relaxed-read-first route for the same reason (see its comment below:
// "measured at 58% of mark_object's cycles at T=12"); these four sites were
// simply never given it.
//
// SAFETY: the skip never CLEARS a word, so a bit can only be DELAYED to the
// next merge, never lost — and every path that skips here is followed by
// another merge that will find it (the fixpoint loop, the end-of-page
// re-merge, and finally prune's residue merge, which is what already covers
// the documented barrier-off window). The relaxed load racing a mutator's
// fetch_or is well-defined on an _Atomic object, and reading a stale zero is
// indistinguishable from the exchange having linearised one instant earlier —
// the mutator-vs-scanner window around `processed_by_epoch` keeps the shape it
// has today.
static bool bitmap_or_test_reset_all(bitmap_t * __restrict target, bitmap_t * __restrict source) {
    mask_bits_t result = 0;
    for (unsigned index = 0; index < sizeof(bitmap_t)/sizeof(mask_bits_t); ++index) {
        _Atomic(mask_bits_t) *src_ptr = (_Atomic(mask_bits_t)*)&source->a[index];
        if (atomic_load_explicit(src_ptr, memory_order_relaxed) != 0)
            target->a[index] |= atomic_exchange(src_ptr, 0);
        result |= target->a[index];
    }
    return result != 0;
}

// Like the two above, but reports whether the merge added bits the TARGET did
// not already have. This is the only condition safe to LOOP on: target bits
// are monotonic within an epoch (bounded by the page's 512 slots), so a
// merge-and-rescan fixpoint terminates unconditionally — where testing the
// target (always non-empty once anything merged) spins forever, and testing
// the source spins for as long as mutator barriers keep re-marking objects
// that are already live.
static bool bitmap_or_test_new_reset_all(bitmap_t * __restrict target, bitmap_t * __restrict source) {
    mask_bits_t result = 0;
    for (unsigned index = 0; index < sizeof(bitmap_t)/sizeof(mask_bits_t); ++index) {
        _Atomic(mask_bits_t) *src_ptr = (_Atomic(mask_bits_t)*)&source->a[index];
        if (atomic_load_explicit(src_ptr, memory_order_relaxed) == 0)
            continue;                       // contributes no bits: result and target both unchanged
        mask_bits_t bits = atomic_exchange(src_ptr, 0);
        result |= bits & ~target->a[index];
        target->a[index] |= bits;
    }
    return result != 0;
}

// Like bitmap_or_test_reset_all, but reports whether the SOURCE contributed any
// bits (i.e. new marks arrived), NOT whether the merged target is non-empty.
// Used by the post-scan drain to re-queue a page only when fresh marks actually
// landed during the scan — otherwise every non-empty page would be re-queued
// forever and the mark-sweep cycle could never drain.
static bool bitmap_or_test_source_reset_all(bitmap_t * __restrict target, bitmap_t * __restrict source) {
    mask_bits_t result = 0;
    for (unsigned index = 0; index < sizeof(bitmap_t)/sizeof(mask_bits_t); ++index) {
        _Atomic(mask_bits_t) *src_ptr = (_Atomic(mask_bits_t)*)&source->a[index];
        if (atomic_load_explicit(src_ptr, memory_order_relaxed) == 0)
            continue;                       // source contributed nothing for this word
        mask_bits_t bits = atomic_exchange(src_ptr, 0);
        target->a[index] |= bits;
        result |= bits;
    }
    return result != 0;
}

static void list_unlink(list_element_t *node) {
    node->next->prev = node->prev;
    node->prev->next = node->next;
    // An unlinked node's own links are nulled: "not on any list" is now an
    // observable state — a page claimed by an executor — that concurrent
    // requeue requests must detect (see page_needs_scan) rather than splice
    // through stale pointers.
    node->next = NULL;
    node->prev = NULL;
}

static list_element_t *list_pop(list_element_t *root) {
    list_element_t *head = root->next;
    if (head == root) return NULL;
    list_unlink(head);
    return head;
}


static void list_link(list_element_t *root, list_element_t *node) {
    node->next = root;
    node->prev = root->prev;
    root->prev->next = node;
    root->prev = node;
}

static void list_move(list_element_t *target, list_element_t *source) {
    if (source->next != source) {
        source->next->prev = target->prev;
        target->prev->next = source->next;
        source->prev->next = target;
        target->prev = source->prev;
        source->prev = source;
        source->next = source;
    }
}

static bool list_empty(list_element_t *root) {
    return root == root->next;
}


static bool gc_fsa();


// gc_stage / thread_state enums: gc_internal.h



// The per-thread ALLOCATION state (safe_point_request + bump regions) is the
// public `gc_alloc_tl` thread-local from yafl.h — the inline fast path in
// generated code reads and writes it directly. The rest of the thread record
// stays private here; `alloc` points at the owning thread's gc_alloc_tl so
// the collector's remote accesses (root-scan region reset, safe-point
// requests) reach it through the `threads` chain.
EXPORT thread_local gc_alloc_tl_t gc_alloc_tl;

thread_local struct gc_thread_info gc_thread_info;   // type: gc_internal.h

_Atomic(struct gc_thread_info*) threads = NULL;
_Atomic(enum gc_stage) stage = GC_STAGE_NOT_STARTED;
static alignas(CACHE_LINE_SIZE) atomic_bool fsa_lock;   // the exclusive stages (gc_fsa_impl)

// ── Parallel-executor state (P1) ────────────────────────────────────────────
// MARK_SWEEP and PRUNE admit ANY number of workers stepping concurrently:
// each claims whole pages (page ownership serialises the per-page work), so
// contention is per page, never per object. Stage TRANSITIONS stay exclusive:
// the last executor out takes fsa_lock, re-verifies completion, and moves the
// stage. Cache-line alignment keeps each hot shared word off the others'
// lines (and off the read-mostly globals around them).
static alignas(CACHE_LINE_SIZE) _Atomic(int)  gc_stage_executors = 0;
// Pages currently CLAIMED by executors (popped, being processed). This — not
// the executor count — is the transition quiescence gate: executors enter and
// exit constantly under sustained allocation (every paced step), so waiting
// for executors==0 starves the transition indefinitely; waiting for zero
// in-flight PAGES only waits for real work to finish.
static alignas(CACHE_LINE_SIZE) _Atomic(int)  gc_pages_in_flight = 0;
alignas(CACHE_LINE_SIZE) _Atomic(bool) gc_pool_lock_word = false;

// gc_pool_lock/unlock: gc_internal.h
uint32_t                     epoch = 0; // Must never be 0, except now

// Bumped each time gc_fsa_prune drains pages_to_prune to empty (i.e., a full
// GC cycle has completed). Diagnostic only.
_Atomic(uint64_t)            gc_cycle_count = 0;

static _Atomic(gc_page_t*) reprocess_page_list[REPROCESS_PAGE_COUNT];
static atomic_size_t       reprocess_page_head;
static atomic_size_t       reprocess_page_tail;
// Mutator barriers between setting a mark bit and (maybe) pushing its page on
// the ring: atomic_gc_object_mark_as_seen. See gc_fsa_mark_sweep_tail.
static _Atomic(int)        gc_ring_writers;   // unlisted threads' ring_writing (rare)
static atomic_bool         reprocess_overflow_flag;

// Mark worklist: a GROWABLE LIFO stack of the objects a claim marks on the
// page it owns, and on pages already scanned this cycle (back-edges). Such
// objects are scanned DIRECTLY instead of re-queueing and re-diffing their
// whole page. It is drained to EMPTY after every pass over the claimed page
// (gc_fsa_mark_sweep$drain): each scan can push more, so the drain eats the
// top of the stack while pushing back to it until nothing remains; back-edges
// past the claim's budget leave it as page requeues.
//
// LIFO, not FIFO: depth-first keeps allocation-ordered chains streaming under
// the hardware prefetcher (a FIFO worklist measured ~30% slower). Chunked so
// it grows without bound; each chunk is a single page from the runtime's own
// page allocator (NOT libc malloc — the runtime manages memory through
// memory_pages_alloc throughout), holding undefined contents we overwrite
// before reading. Emptied chunks return to a freelist, so steady state —
// where each page's back-closure fits one chunk — never allocates; the reset
// path trims the freelist so a one-off closure spike is not retained for the
// program's life. PER-WORKER (thread_local): each stepping worker drains its
// own stack to empty before its step ends, so no entries ever cross threads —
// the precondition for concurrent mark executors. A worker's freelist keeps at
// most MARK_FREELIST_KEEP pages cached (bounded by worker count); the
// mutator-side barrier keeps its own reprocess ring.
enum { MARK_CHUNK_CAP = (GC_PAGE_SIZE - 2 * sizeof(void*)) / sizeof(object_t*) };
enum { MARK_FREELIST_KEEP = 4 };        // chunks cached across cycles, per worker
typedef struct mark_chunk {
    struct mark_chunk *prev;            // chunk below this one on the stack
    size_t             count;           // entries in use
    object_t          *slots[MARK_CHUNK_CAP];
} mark_chunk_t;
static thread_local mark_chunk_t *mark_top  = NULL;  // top chunk, NULL when the stack is empty
static thread_local mark_chunk_t *mark_free = NULL;  // recycled-chunk freelist (linked via ->prev)
static thread_local size_t        mark_free_count = 0;
thread_local size_t               mark_worklist_count = 0;  // diagnostic depth (this worker; for [GC] stats)

static void mark_worklist_push(object_t *o) {
    if (mark_top == NULL || mark_top->count == MARK_CHUNK_CAP) {
        mark_chunk_t *c = mark_free;
        if (c) {
            mark_free = c->prev;
            mark_free_count--;
        } else {
            c = memory_pages_alloc(1);   // one page; aborts on true OOM
        }
        c->prev = mark_top;
        c->count = 0;
        mark_top = c;
    }
    mark_top->slots[mark_top->count++] = o;
    mark_worklist_count++;
}

static object_t *mark_worklist_pop(void) {
    if (mark_top == NULL) return NULL;
    object_t *o = mark_top->slots[--mark_top->count];
    mark_worklist_count--;
    if (mark_top->count == 0) {          // recycle the emptied chunk
        mark_chunk_t *empty = mark_top;
        mark_top = empty->prev;
        empty->prev = mark_free;
        mark_free = empty;
        mark_free_count++;
    }
    return o;
}

// Splice any remaining chunks onto the freelist, then trim it to a small cap.
// The stack is already empty at every step boundary (drained per page), so the
// splice loop normally does nothing — it keeps the cycle-reset path total — and
// the trim returns a one-off spike's pages to the allocator instead of holding
// them forever.
static void mark_worklist_reset(void) {
    while (mark_top != NULL) {
        mark_chunk_t *c = mark_top;
        mark_top = c->prev;
        c->prev = mark_free;
        mark_free = c;
        mark_free_count++;
    }
    while (mark_free_count > MARK_FREELIST_KEEP) {
        mark_chunk_t *c = mark_free;
        mark_free = c->prev;
        mark_free_count--;
        memory_pages_free(c, 1);
    }
    mark_worklist_count = 0;
}


/**
 * Add separate bitmap for atomic marking during early root marking phase.
 * Wipe that bitmap when doing mark-sweep, ready for next iteration.
 */

// Each list head on its own cache line: they are touched under gc_pool_lock
// from every executor, and two adjacent 16-byte heads on one line measurably
// false-share (perf c2c: 5.8% of HITM traffic at T=12).
alignas(CACHE_LINE_SIZE) list_element_t pages_to_scan  = {&pages_to_scan, &pages_to_scan};
alignas(CACHE_LINE_SIZE) static list_element_t pages_white = {&pages_white, &pages_white};
alignas(CACHE_LINE_SIZE) list_element_t pages_to_prune = {&pages_to_prune, &pages_to_prune};

// --- Marking by pages ---------------------------------------------------------
//
// The scan list holds only pages with marks waiting. A page joins it at its
// first mark; a page never marked (WHITE) waits on pages_white and goes
// straight to prune. A mark on a page already scanned this cycle is a
// BACK-EDGE: the claim that found it scans it on the spot, within a budget
// (gc_fsa_mark_sweep$drain), and past the budget the page goes back on the
// list with a page owed. So no executor follows a long chain through pages
// already scanned while the others allocate: a prepended list runs backwards
// in memory, and claimed oldest first, every link of it was a back-edge (#134:
// one executor's unbounded drain was the 6G self-compile's peak RSS).
//
// THE HAND-OFF is lossless. Each page carries a stamp (cycle_stamp) that
// places it in the current GC cycle c:
//   QUEUED(c)  handed over this cycle: on the scan list or about to be;
//   BORN(c)    born this cycle, after its thread's root scan: OUTSIDE it,
//              implicitly live, and a mark on it does nothing at all;
//   any other  WHITE: in the cycle, not yet marked (or old: every mark
//              source checks `old` first).
// No stamp is written to make a page white. A page is stamped once, at birth,
// with BORN of its thread's last root-scan cycle: outside the cycle it was
// born in if born after that scan, white in the next one, when its thread's
// scan takes it in; white in the current one if born before. A survivor's
// QUEUED of an earlier cycle reads white in the next. So the cycle's lists
// form with no walk over its pages: every page is white the moment the cycle
// opens, and its first mark — from the roots, a card, a black allocation, a
// scanner or a mutator's barrier, at any stage of the cycle — moves the stamp
// to QUEUED(c) with one compare-and-swap. Only that winner hands the page
// over, by pushing it onto `handoff_pending`, a lock-free stack threaded
// through the page's pending_next. Push-only plus take-all, so no ABA; one
// push per page per cycle, so no bound to overflow. Executors take the whole stack
// under the pool lock and move its pages from pages_white to pages_to_scan,
// from the end of the root scan on (by then every page pushed is on a list
// of the cycle). The stamps count GC CYCLES, not epochs: an overflow re-scan
// bumps the epoch mid-mark, and a white page must stay white across it.
//
// OPENING AND CLOSING. No mutator's mark lands outside the cycle's marking.
// A barrier reads gc_write_barrier_requested inline and marks out of line, so
// one that read the flag up just before marking closed could otherwise mark
// after it: push its page here or on the ring after the last take, where the
// page would read white next cycle and be pushed again while still on the
// stack (test_gc_late_handoff); or set its bit after the page was pruned,
// where the bit would outlive the cycle and, read as "marked already", keep
// the next cycle from ever handing the page over — the object kept, its
// children freed (test_gc_late_mark). So a barrier counts itself
// (ring_writing) and only then reads gc_handoff_open, marking nothing if it
// is down; and the mark tail lowers it, then waits for every barrier inside
// its window to leave, before the stage moves on. Either the barrier sees the
// flag down or the tail sees the barrier (seq_cst, both sides). Under SATB a
// mark made with marking complete is redundant, so a barrier that read the
// flag up just before it went down only repeats a mark; any page it handed
// over is dropped as the stack closes.
//
// A barrier held up for longer — preempted between its filter and its count
// — can find the NEXT cycle open. It has passed no safe point, so its mark
// lands before its own thread's root scan, where that scan and the insertion
// half cover whatever it shades: redundant again, but it must be sound. So
// nothing the filter read is acted on: inside the window every decision is
// made afresh, the page's generation first. The prune in between may have
// promoted the page, and an old page handed over joins a minor's scan list,
// where every mark of its objects is skipped as implicitly live: its prune
// keeps the one object the barrier marked and frees the rest under it
// (test_gc_late_old_mark). And a cycle opens only at the end of its START, so
// a mark that sees it open sees all of it — a major's cleared `old` flags and
// white stamps among them (the open flag is seq_cst on both sides).
//
// Everything the opening writes — the cycle number, the open flag, the epoch,
// a major's cleared `old` flags — is published by a release fence before
// gc_write_barrier_requested goes up, and a barrier that read the flag up
// takes an acquire fence before it reads any of them, its filter included
// (atomic_gc_object_mark_as_seen). The flag is a plain volatile read inline
// in generated code, so on a weakly ordered machine this pair is what orders
// a mark after the opening; x86 orders it anyway. Stamps wrap after 2^31
// cycles: a major, the only cycle that looks at old pages, restamps each one
// white as it takes it in.

// THE OPENING HANDSHAKE. A store's barrier reads gc_write_barrier_requested
// and its store follows, with no safe point in between: the store macros
// (yafl.h) evaluate the value first, so nothing between the read and the
// store can allocate. A thread can read the flag down, the cycle open, and
// only then the store land, overwriting a value it never shaded. Were any
// thread scanned before that store, a value it loaded from the slot after its
// scan would be seen by nothing: not its stack (scanned before the load), not
// the slot (overwritten), not the barrier (it read the flag down)
// (test_gc_start_handshake). So no scan begins until every thread has
// acknowledged the open cycle: START raises the flag, and STARTING waits.
//
//   * A thread acknowledges at its own safe point (gc_fsa_impl), with or
//     without fsa_lock, by recording the cycle in acked_cycle. Its stage load
//     is an acquire of the release that published STARTING after the flag
//     went up, so every barrier it runs from then on reads the flag up.
//   * A thread that is SUSPENDED is in a safe place by definition: the
//     collector acknowledges for it (gc_fsa_starting). Its resume is a
//     seq_cst CAS on the state the collector read, after the flag went up,
//     so its barriers read the flag up too.
//   * A thread registering mid-cycle has run no barrier: it starts
//     acknowledged (gc_declare_thread).
//
// GC_SAFE_POINT_SCAN_ROOTS, set at START, brings each running thread to
// gc_fsa, where it acknowledges, and later to its root scan. From the end of
// STARTING every overwrite shades what it overwrites: the snapshot is taken
// there. The declared roots (static objects' slots, the scheduler queues) are
// read after every stack, at the end of SCAN_ROOTS. A value a thread stores
// into one before its own scan, and then drops, is read there, or shaded by
// the store that overwrites it first. So a root slot owes a marker nothing a
// heap field does not, and a store into a static object or a root slot needs
// nothing after it.

// Cycles OPENED, bumped at START; gc_cycle_count counts cycles completed, at
// the end of prune. Between cycles they are equal; during one, this is one
// more.
static _Atomic(uint32_t) gc_handoff_cycle = 0;
#define GC_STAMP_QUEUED(c) ((uint32_t)(c) * 2)
#define GC_STAMP_BORN(c)   ((uint32_t)(c) * 2 + 1)
static atomic_bool gc_handoff_open = false;   // cycle open, first marks hand over
// The page this executor has claimed and is scanning. A mark on it is the
// owner's: set in `seen` directly and scanned depth-first before the page is
// let go, rather than one whole-page pass per link of an in-page chain.
static thread_local struct gc_page *gc_owned_page = NULL;
// Back-edges a claim scans itself, per page claimed. Past it the page goes
// back on the list. On the 6G self-compile 1024, 4096 and 16384 cost the same
// CPU; peak RSS 1.39, 1.47 and 1.54 GB.
#define GC_BACKEDGE_BUDGET 4096
static _Atomic(struct gc_page*) handoff_pending = NULL;   // first-marked pages, not yet taken

// Born since its thread's root scan: outside this cycle (see THE HAND-OFF).
static inline bool gc_handoff_outside(gc_page_t *page) {
    return atomic_load_explicit(&page->head.cycle_stamp, memory_order_relaxed)
        == GC_STAMP_BORN(atomic_load_explicit(&gc_handoff_cycle, memory_order_relaxed));
}

// The first marker of a white page hands it over (see THE HAND-OFF). True
// when this caller won.
static inline bool gc_handoff_first_mark(gc_page_t *page) {
    uint32_t queued = GC_STAMP_QUEUED(atomic_load_explicit(&gc_handoff_cycle, memory_order_relaxed));
    // Read first: every mark after a page's first finds it queued, and a
    // failed compare-and-swap still takes the line exclusive.
    uint32_t stamp = atomic_load_explicit(&page->head.cycle_stamp, memory_order_relaxed);
    if (stamp == queued || stamp == queued + 1)   // queued already, or outside
        return false;
    // White moves only to queued within a cycle: a failure is another winner.
    if (!atomic_compare_exchange_strong_explicit(&page->head.cycle_stamp, &stamp, queued,
                                                 memory_order_acq_rel, memory_order_relaxed))
        return false;
    gc_page_t *top = atomic_load_explicit(&handoff_pending, memory_order_relaxed);
    do { page->head.pending_next = top; }
    while (!atomic_compare_exchange_weak_explicit(&handoff_pending, &top, page,
                                                  memory_order_release, memory_order_relaxed));
    return true;
}

// Move every handed-over page from the white list to the scan list. Under the
// pool lock: the move is atomic to the transition tail.
static void gc_handoff_take_locked(void) {
    gc_page_t *p = atomic_exchange_explicit(&handoff_pending, NULL, memory_order_acquire);
    while (p != NULL) {
        gc_page_t *next = p->head.pending_next;
        list_unlink((list_element_t*)&p->head.list);
        list_link(&pages_to_scan, (list_element_t*)&p->head.list);
        p = next;
    }
}

// Form this cycle's lists at the end of the root scan, when every page of
// the cycle is on pages_to_scan: all of them white, then those the roots,
// cards and black allocations handed over already.
static void gc_handoff_form_lists(void) {
    gc_pool_lock();
    list_move(&pages_white, &pages_to_scan);
    gc_handoff_take_locked();
    gc_pool_unlock();
}

// Open the cycle for the hand-off, at the end of its START: after everything
// a mark of it reads is written, before any mark of it can be made (see
// OPENING AND CLOSING).
static void gc_handoff_open_cycle(void) {
    atomic_store_explicit(&handoff_pending, NULL, memory_order_relaxed);
    atomic_fetch_add_explicit(&gc_handoff_cycle, 1, memory_order_relaxed);
    atomic_store_explicit(&gc_handoff_open, true, memory_order_seq_cst);
}

// A black allocation's mark (yafl.h, object_alloc_fast_raw): between the
// cycle opening and its thread's root scan, which the window bit the inline
// path read says. Its page is white, so the mark hands it over like any other.
// The acquire fence pairs with the opening's (see OPENING AND CLOSING): the
// bit was raised after the cycle opened, and this reads what the opening wrote.
EXPORT void gc_alloc_black(gc_page_t *page, unsigned slot) {
    atomic_thread_fence(memory_order_acquire);
    atomic_bitmap_fetch_set(&page->head.scanner.atomic_seen, slot);
    gc_handoff_first_mark(page);
}


// --- Generations (immutability-based) ----------------------------------------
//
// OLD STAYS OLD. An immutable single page moves to the old generation once
// it has stayed stable (no deaths at any prune) across the promotion VOLUME of
// allocation, and never leaves it. Old pages leave the scan/prune rotation,
// and every mark source skips them: a minor cycle traces only young pages,
// the (small) mutable set, and the CARDED old objects.
//
// THE INVARIANT: an old object points only at old objects (or within its own
// page), unless its CARD bit is set (page_head.cards). An immutable object's
// referents are allocated before it, so most promote first; the exceptions
// are referents that never promote (mutable objects, compacted copies) and
// late writes (write-once slots filled under a late pin). Promotion cards
// every object that still points at something young; a late pin into an old
// object cards it (object_pin_note_old). A minor traces every carded object's
// fields as roots, at the end of SCAN_ROOTS (gc_collect_cards), and clears a
// card once everything its object holds is old. Old pages with cards sit on
// `carded_pages`, the rest on `old_pages`, so a minor walks only the former.
//
// Old garbage is reclaimed by MAJOR cycles, which take both lists into the
// rotation for an ordinary full trace and return every surviving page to
// old at its prune; a major is triggered when the old generation has grown
// by a quarter since the last one (GC_MAJOR_GROWTH_PERCENT; with a floor, so
// small programs never bother). A sparse
// old page compacts there into a page BORN OLD (gc_old_copy_alloc): its
// referrers are old, and no minor rewrites them past the forwarders, so the
// copies must not be young and the vacated page stays old until the next
// major has rewritten them. Compacted young pages never promote: their
// forwarders point at young copies.
//
// A cycle-count criterion for promotion is meaningless across cycle-length
// regimes: with short cycles it promoted mid-life churn wholesale (yspell
// accreted ~190 MiB of garbage on old pages), so promotion is by volume.
#define GC_MAJOR_FLOOR   256   // pages: no majors until the old gen reaches this
// A major runs once the old generation has grown to this percentage of its
// size after the last major (YAFL_GC_MAJOR_GROWTH overrides). Old garbage is
// freed only by a major, so this is the generation's whole trade of CPU for
// memory. The -O3 self-compile on the pi (2 rounds each, user CPU / peak RSS):
// 200% 584 s / 1.82-1.85 GB, 150% 590 s / 1.54-1.70 GB, 125% 609 s /
// 1.39-1.51 GB, the last back at the peak the runtime had before cards (674
// s / 1.35-1.63 GB). The benchmark set did not notice the setting.
#define GC_MAJOR_GROWTH_PERCENT 125
static unsigned gc_major_growth = GC_MAJOR_GROWTH_PERCENT;
alignas(CACHE_LINE_SIZE) list_element_t old_pages    = {&old_pages, &old_pages};
alignas(CACHE_LINE_SIZE) list_element_t carded_pages = {&carded_pages, &carded_pages};
_Atomic(uint64_t) gc_alloc_clock = 0; // cumulative pages ever allocated
// PROMOTION VOLUME: pages of allocation a page must stay stable across to
// promote. Steered by MISTAKES, not guessed from the young generation's size
// (8x young survivors fed back on itself when cycles were long: a big young
// generation raised the volume, which kept pages young longer, which grew the
// young generation — 110k pages on the self-compile). A mistake is an old page
// on which a major's trace finds deaths: it was promoted while still
// churning. Too many
// mistakes per promotion doubles the volume; almost none halves it, down to a
// conservative constant floor (YAFL_GC_PROMOTE_FLOOR).
#define GC_PROMOTE_FLOOR_DEFAULT 4096   // pages (64 MiB of allocation)
static size_t gc_promote_floor  = GC_PROMOTE_FLOOR_DEFAULT;
static size_t gc_promote_volume = 0;
static _Atomic(uint64_t) gc_promote_window_promoted = 0, gc_promote_window_mistakes = 0,
                         gc_promote_mistakes_total = 0;
static inline void gc_promote_mistake(void) {
    atomic_fetch_add_explicit(&gc_promote_window_mistakes, 1, memory_order_relaxed);
    atomic_fetch_add_explicit(&gc_promote_mistakes_total, 1, memory_order_relaxed);
}
_Atomic(size_t) gc_old_page_count    = 0;   // old pages, carded or not
_Atomic(size_t) gc_carded_page_count = 0;   // diagnostic: old pages on carded_pages
static size_t gc_old_baseline   = 0;     // old-gen size right after the last major
static bool   gc_major_cycle    = false; // current cycle includes the old generation
static _Atomic(bool) gc_major_request = false; // the next cycle is a major: a test's
                                                // request, or the reserve gate's


// --- Continuous collection ---------------------------------------------------
//
// Cycles follow one another with only the dwell between them (see the pacing
// comment at the top of the file), a short one once the heap is past its goal
// and none at twice the goal: then the FSA chains PRUNE -> IDLE -> START on
// the very next allocation-driven step. The throttle is the
// pages-per-allocation ratio; near full, the reserve gate in gc_page_alloc
// stalls allocators and drives cycles synchronously.
// One companion mechanism in gc_page_alloc covers the only true
// deadlock: the relocation reserve (ordinary allocation may not consume the
// last pages — compaction needs them as evacuation targets, else a
// nearly-full heap wedges: pages cannot be freed because freeing them needs
// pages).
//
// "Survivors" counts pages that came through PRUNE alive; the byte-honest
// young-slot count feeds the generational promotion volume below (pages
// allocated during the cycle are birth-protected, never enter the prune
// list, and so are deliberately excluded from both).
extern size_t memory_total_pages(void);
extern size_t memory_count(void);
static _Atomic(size_t) gc_cycle_survivors  = 0;   // pages surviving PRUNE this cycle
static _Atomic(size_t) gc_cycle_survivor_slots = 0; // live SLOTS on young survivors (byte-honest)
static _Atomic(size_t) gc_cycle_young_kept = 0;     // young pages kept this cycle (gc_page_is_kept)

// Pacing is stated in PAGES, and nothing else: per page allocated, the
// collector scans GC_PACE_SCAN_PAGES pages and prunes GC_PACE_PRUNE_PAGES
// pages. The progress guarantee is structural, not feedback-driven — with a
// scan ratio of 2, a cycle over S pages completes within S/2 allocations
// (the world is scanned before the young set grows 50%), and pruning lands
// within a further ~3%. Every gc_fsa call costs a similar, predictable
// quantum.
//
// The budget is drawn from the allocation CLOCK, so the books balance
// exactly: a multi-page allocation deposits its full page count, a call
// that loses fsa_lock leaves its delta for the next holder, and stages that
// do no page work (START, SCAN_ROOTS) let credit accrue. Consumption is
// capped per call so an accrued backlog drains over a few calls instead of
// spiking one, and floored at 1 so a call always progresses (manual-mode
// stepped tests allocate nothing). The floor can over-deliver work; it
// never runs the accounting ahead of the clock.
// The pacing CLAIM POOL: allocations advance gc_alloc_clock; every stepping
// executor atomically claims a bounded slice of the un-claimed backlog. The
// aggregate claimed work can never exceed the aggregate allocation, so the
// "collection rate is proportional to allocation rate" invariant holds
// EXACTLY under any number of concurrent executors — and now scales with
// them. The floor of 1 keeps every step productive (its aggregate excess is
// one page per step, the same property the serial pacing had).
static alignas(CACHE_LINE_SIZE) _Atomic(uint64_t) gc_pace_claimed = 0;

// THE HEAP GOAL (see the pacing comment at the top of the file): `percent` of
// the `live` pages, at least `floor`, at most half the `ceiling`; half the
// ceiling when `percent` is 0. Pure, for test_gc_heap_goal.
//
// `live` counts PAGES, not live bytes: a page is held whole whatever lives on
// it, so a goal set from bytes could be one that no collecting reaches.
#define GC_HEAP_GOAL_FLOOR   32768   // pages: 512 MiB, half the default ceiling,
                                     // so there the goal is what it always was.
                                     // Half of that took the language server's
                                     // peak below to 508 for 31% more marking,
                                     // most of it spent while the heap was
                                     // still small
static size_t          gc_heap_goal_floor = GC_HEAP_GOAL_FLOOR;
static _Atomic(size_t) gc_live_pages = 0;   // what the last cycle kept
EXPORT size_t gc_heap_goal_for(size_t live, size_t floor, size_t ceiling, unsigned percent) {
    size_t half = ceiling / 2;
    if (percent == 0)
        return half;
    size_t goal = live * percent / 100;
    if (goal < floor) goal = floor;
    return goal < half ? goal : half;
}

// The goal's PERCENTAGE follows what collecting costs: 100, and one more for
// each object traced per page allocated, from `least` to `most`. A tight goal
// buys memory with tracing, so it suits a program that traces little for what it
// allocates and not one that traces a lot. Tracing 100 objects takes about as
// long as a program takes over the page it allocates meanwhile. Pure, for
// test_gc_heap_goal.
//
// The language server on bootstrap/ traces some 30 objects a page: at 4g its
// peak is 784 MiB in use with no goal, 673 at 150% and 575 at 125%, for 4% and
// 6% more marking. A Dict of two million entries, replaced at random, traces
// 200: held to 125% at 4g it marked 56% more than with no goal, and took a
// third more CPU (#242).
#define GC_HEAP_GOAL_PERCENT        125
#define GC_HEAP_GOAL_PERCENT_COSTLY 200
static unsigned gc_heap_goal_least = GC_HEAP_GOAL_PERCENT;
static unsigned gc_heap_goal_most  = GC_HEAP_GOAL_PERCENT_COSTLY;
static _Atomic(unsigned) gc_heap_goal_percent = GC_HEAP_GOAL_PERCENT;   // what the last cycle set
static _Atomic(uint64_t) gc_cycle_traced = 0;                           // objects traced this cycle
EXPORT unsigned gc_goal_percent_for(uint64_t traced, uint64_t allocated,
                                    unsigned least, unsigned most) {
    uint64_t each    = allocated != 0 ? traced / allocated : 0;
    unsigned percent = each < most ? 100 + (unsigned)each : most;
    if (percent > most) percent = most;
    return percent > least ? percent : least;
}
static inline size_t gc_heap_goal(void) {
    return gc_heap_goal_for(atomic_load_explicit(&gc_live_pages, memory_order_relaxed),
                            gc_heap_goal_floor, memory_total_pages(),
                            atomic_load_explicit(&gc_heap_goal_percent, memory_order_relaxed));
}

// End of a cycle: set the percentage from the last sixteen or so, weighted
// towards the latest. Long enough to take in a major, which costs many times
// what a minor does and is what most of a costly program's tracing goes on.
// Runs in the exclusive prune tail, so the totals need no lock.
static void gc_goal_note_cycle(void) {
    static uint64_t traced = 0, allocated = 0, clock = 0;
    uint64_t now = atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed);
    traced    = traced - traced / 16 + atomic_exchange_explicit(&gc_cycle_traced, 0, memory_order_relaxed);
    allocated = allocated - allocated / 16 + (now - clock);
    clock     = now;
    atomic_store_explicit(&gc_heap_goal_percent,
                          gc_goal_percent_for(traced, allocated, gc_heap_goal_least, gc_heap_goal_most),
                          memory_order_relaxed);
}

// The LARGEST RUN of late: the pages of the largest multi-page object allocated
// in the last 8 to 16 heapfuls of allocation. A large array needs that many free
// pages together and never moves, so a tight heap must not let garbage lie
// between arrays that are large against what is free (gc_dwell_for). It is
// forgotten in the end, or one big file read at the start would count for good.
#define GC_RUN_MEMORY 8   // heapfuls
static _Atomic(size_t) gc_largest_run = 0;          // in this window
static _Atomic(size_t) gc_largest_run_before = 0;   // in the one before
static inline void gc_note_run(size_t pages) {
    size_t largest = atomic_load_explicit(&gc_largest_run, memory_order_relaxed);
    while (pages > largest
           && !atomic_compare_exchange_weak_explicit(&gc_largest_run, &largest, pages,
                                                     memory_order_relaxed, memory_order_relaxed)) {}
}
static inline size_t gc_recent_run(void) {
    size_t now    = atomic_load_explicit(&gc_largest_run, memory_order_relaxed);
    size_t before = atomic_load_explicit(&gc_largest_run_before, memory_order_relaxed);
    return now > before ? now : before;
}
static void gc_run_note_cycle(void) {   // the exclusive prune tail, as above
    static uint64_t opened = 0;
    uint64_t now = atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed);
    if (now - opened < GC_RUN_MEMORY * (uint64_t)memory_total_pages())
        return;
    opened = now;
    atomic_store_explicit(&gc_largest_run_before,
                          atomic_exchange_explicit(&gc_largest_run, 0, memory_order_relaxed),
                          memory_order_relaxed);
}

// The DWELL: pages to allocate between cycles. `longest` while the heap is
// within its goal. Past it a quarter of that, or an eighth of the room up to
// twice the goal if that is less: down to none there. It does not stop at the
// goal: a program whose live data alone was past that point ran cycles back to
// back for good. The -O3 self-compile at 2g took 5900 cycles that way, against
// 2350 at 6g; with a dwell past the goal it takes 3340, and 28 to 31% less CPU
// (#242).
//
// A TIGHT heap, one whose ceiling sets the goal, has no dwell past it when the
// largest `run` of late is over 1/GC_RUN_ROOM of the free pages. The garbage of
// a dwell takes up free runs, and spreads the single pages into the runs' end
// of the map for good, so arrays of that size ran out of memory more often:
// with half of a 128m heap live, most of it arrays of up to 4 MiB, 28 of 30 runs
// of a test program for 8 with no dwell. The self-compile at 2g and the language
// server at 512m allocate few large arrays, and dwell as if they had none. Pure,
// for test_gc_heap_goal.
#define GC_RUN_ROOM 128
EXPORT uint64_t gc_dwell_for(size_t used, size_t goal, size_t ceiling, size_t run, uint64_t longest) {
    if (used < goal)
        return longest;
    size_t free = used < ceiling ? ceiling - used : 0;
    if (goal == ceiling / 2 && run * GC_RUN_ROOM > free)
        return 0;
    uint64_t room = used < 2 * goal ? 2 * goal - used : 0;
    return room / 8 < longest / 4 ? room / 8 : longest / 4;
}
static inline uint64_t gc_dwell(void) {
    return gc_dwell_for(memory_count(), gc_heap_goal(), memory_total_pages(), gc_recent_run(),
                        gc_idle_pages);
}

// The PACING RATES: pages scanned (gc_step_base) and pages pruned
// (gc_prune_base) per page allocated, in a heap of `used` pages out of
// `total`: twice the heap goal, so half of it is the goal. Each is its base
// while the heap is at most half full; past that, both double each time the
// free pages halve — base x (half the heap / free pages): 2x with a quarter
// free, 4x with an eighth — so the collector as a whole works harder the
// further the heap outgrows its goal, and eases off again as usage falls.
// Continuous, not stepped, and capped at GC_PACE_MULT_MAX x base (a heap with
// almost nothing free must not turn one gc_fsa call into an unbounded quantum;
// the reserve gate in gc_page_alloc is the backstop there). A full or
// over-full heap takes the cap before the division; an empty or one-page
// heap, the base. Pure, for test_gc_pace_rate.
#define GC_PACE_MULT_MAX 64
EXPORT unsigned gc_pace_rate_for(size_t used, size_t total, unsigned base) {
    size_t half = total / 2;
    size_t free = used < total ? total - used : 0;
    if (free >= half)
        return base;
    if (free * GC_PACE_MULT_MAX <= half)
        return base * GC_PACE_MULT_MAX;
    return (unsigned)(((uint64_t)base * half + free - 1) / free);   // rounded up
}
static inline unsigned gc_scan_rate(void) {
    return gc_pace_rate_for(memory_count(), 2 * gc_heap_goal(), gc_step_base);
}
static inline unsigned gc_prune_rate(void) {
    return gc_pace_rate_for(memory_count(), 2 * gc_heap_goal(), gc_prune_base);
}

// The SCAN CLOCK: cumulative pages of marking owed, each allocation depositing
// its page count times the rate in force when it was made. The mark stage's
// target. A product of the allocation clock and the CURRENT rate would rescale
// the whole history every time the rate moved; the deposit charges each page at
// its own rate, so the books stay exact as the rate rises and falls.
static alignas(CACHE_LINE_SIZE) _Atomic(uint64_t) gc_scan_clock = 0;

// MARK-stage progress in REAL pages scanned (a multi-page object's pop
// advances this by its whole span). The mark loop runs while
// pages_scanned < gc_scan_clock — so a 20-page object's scan
// pre-pays the obligation of the next ~10 allocations, whose fsa calls
// then do no mark work at all. Monotonic, like the clock; the books are
// cumulative. (Prune keeps the claim pool: its per-pop cost does not
// scale with object span.)
static alignas(CACHE_LINE_SIZE) _Atomic(uint64_t) gc_pages_scanned = 0;
static unsigned gc_pace_credit(void) {
    uint64_t now = atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed);
    uint64_t claimed = atomic_load_explicit(&gc_pace_claimed, memory_order_relaxed);
    for (;;) {
        uint64_t backlog = now > claimed ? now - claimed : 0;
        unsigned take = backlog > GC_PACE_CREDIT_MAX ? GC_PACE_CREDIT_MAX : (unsigned)backlog;
        if (take == 0)
            return 1;
        if (atomic_compare_exchange_weak_explicit(&gc_pace_claimed, &claimed, claimed + take,
                                                  memory_order_relaxed, memory_order_relaxed))
            return take;
    }
}


// GC stats counters + [GC]/[GC TIME] reporting: gc_internal.h + gc_stats.c
// Heap hunt (YAFL_GC_HUNT): gc_debug.c



// Live slot count for a single page, from the objects/seen bitmaps alone
// (object extent = start bit to next start bit), never vtables. Used by the
// stats survey AND by the dwell threshold, which wants live BYTES: a page
// granularity count over-states the live set wherever live and dead objects
// interleave on the same pages (e.g. a kept list interleaved with a dropped
// intermediate runs every page at ~50%).
static unsigned gc_page_live_slots(gc_page_t *page) {
    unsigned live_slots = 0, prev_slot = 0;
    bool prev_live = false;
    for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
        mask_bits_t starts = page->head.objects.a[index];
        // One word load instead of a bitmap_test memory access per object:
        // a start is live iff its bit is also set in seen.
        mask_bits_t lives  = starts & page->head.scanner.seen.a[index];
        unsigned    offset = index * GC_MASK_SIZE;
        while (starts) {
            unsigned bit  = (unsigned)__builtin_ctzll(starts);
            starts &= starts - 1;
            unsigned slot = offset + bit;
            if (prev_live) live_slots += slot - prev_slot;
            prev_slot = slot;
            prev_live = (lives >> bit) & 1;
        }
    }
    if (prev_live) live_slots += SLOTS_PER_PAGE - prev_slot;
    return live_slots;
}

static void gc_occupancy_account(gc_page_t *page) {
    if (page->head.pages > 1) {
        gc_occ_large += page->head.pages;
        return;
    }
    unsigned live_slots = gc_page_live_slots(page);

    // OCCUPANCY HISTOGRAM (cumulative over the run, not per cycle — one late
    // cycle is not representative). Every page reaching prune is a young-rotation
    // survivor, i.e. exactly the population a hole-reusing allocator could draw
    // from: `old` pages never come here, and reusing one would be unsound anyway
    // (mark_object early-returns on old, so a young object placed there would
    // never be traced). The question this answers: if the allocator could bump
    // into the holes of a partially-filled page instead of demanding a wholly
    // free one, how much space is actually on offer, and at what cost?
    //
    //   dead   — slots the page is holding that nothing lives in. The prize.
    //   promo  — pages already at least halfway to graduating. Reuse resets
    //            `stable_since`, so every one of these is a graduation
    //            forfeited: the page stays in the rotation and is re-scanned
    //            every cycle thereafter. This is the cost side, and it is why
    //            reuse must not be applied to the dense end of the histogram.
    //
    // Sparse pages (< 25%) are already handled by evacuation, which retires the
    // page outright — strictly better than refilling it — so the interesting
    // band is the middle: too full to evacuate cheaply, too empty to ignore.
    {
        unsigned b = (unsigned)((size_t)live_slots * 10u / SLOTS_PER_PAGE);
        if (b > 9) b = 9;
        gc_occ_hist_pages[b] += 1;
        gc_occ_hist_dead[b]  += SLOTS_PER_PAGE - live_slots;
        uint64_t clock = atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed);
        if (gc_promote_volume != 0
                && page->head.stable_since != UINT64_MAX
                && clock - page->head.stable_since >= gc_promote_volume / 2)
            gc_occ_hist_promo[b] += 1;
    }

    int cls = page->head.mutable ? 1 : 0;
    gc_occ_pages[cls] += 1;
    gc_occ_live[cls]  += live_slots;
    if (live_slots * 4 < SLOTS_PER_PAGE) {
        gc_occ_sparse[cls]      += 1;
        gc_occ_sparse_free[cls] += SLOTS_PER_PAGE - live_slots;
        if (cls == 0) {
            if      (page->head.compacted)     gc_occ_sparse_fwd += 1;
            else if (page->head.scanner.pinned) gc_occ_sparse_pin += 1;
            else                                gc_occ_sparse_oth += 1;
        }
    }
}

static NOINLINE_DEBUG gc_page_t* gc_page_alloc(unsigned page_count) {
    gc_stats_tick();
    if (!gc_debug_manual_mode) {
        // The collection rate is linked directly to the allocation rate:
        // one gc_fsa step per page allocated, its work drawn from the
        // allocation-clock credit (see the pacing comment at the top). Safe
        // points do no work of their own — a missed fsa_lock is recorded as
        // catch-up debt and repaid one step per safe point, so contended
        // steps are deferred rather than lost.
        if (!gc_fsa()) {
            gc_thread_info.lag_counter += 1;
            if (gc_thread_info.lag_counter > GC_PACE_LAG_MAX)
                gc_thread_info.lag_counter = GC_PACE_LAG_MAX;
            atomic_fetch_or(&gc_alloc_tl.safe_point_request, GC_SAFE_POINT_CATCH_UP);
        }

        // Relocation reserve: ordinary allocation may not consume the last
        // pages of the heap. Compaction frees sparse pages by evacuating their
        // survivors into NEW pages; with no headroom it cannot run and a
        // nearly-full heap deadlocks — pages cannot be freed because freeing
        // them needs pages — then aborts, even with most of the heap
        // reclaimable. When an ordinary allocation would dip into the reserve,
        // BLOCK: drive the collector synchronously until the heap recovers.
        // This is the structural pacing's full-heap regime — the fixed
        // scan/prune ratios never accelerate, so a nearly-full heap is handled
        // by stalling the allocator, not by collecting faster. Give up only
        // when collection stops helping: two complete cycles without the used
        // count reaching a new low, and then a major, mean the heap is
        // genuinely full of live data, so proceed and let the allocator's own
        // OOM abort stand. The major is asked for because old garbage is freed
        // by nothing else, and old data that died without the old generation
        // growing never triggers one (test_gc_old_garbage). Relocation
        // allocations bypass the gate (that is the reserve's purpose). The
        // iteration bound keeps a stuck FSA (e.g. a root scan waiting on a
        // wedged thread, cycles never completing) an OOM rather than a hang.
        // `stalled` opens each cycle at once: the dwell counts pages allocated,
        // and none are while this waits (test_gc_stalled_dwell).
        if (!gc_thread_info.in_relocation && stage != GC_STAGE_NOT_STARTED) {
            size_t total   = memory_total_pages();
            // Ordinary allocation stalls FOUR reserves above the relocation
            // reserve itself: the gap absorbs allocator races past this
            // check (several threads can pass it before any of them claims
            // pages) and keeps compaction's own allocations — which bypass
            // the gate — out of competition with the mutators. The margin
            // need not cover the in-cycle overshoot: stalled mutators stop
            // the overshoot, the driven cycle completes, prune frees, and
            // the stall ends.
            size_t reserve = 4 * (total / 64 > 64 ? total / 64 : 64);
            size_t   lowest       = memory_count();
            uint64_t lowest_cycle = atomic_load(&gc_cycle_count);
            bool     major_asked  = false;
            gc_thread_info.stalled = true;
            for (size_t spin = 0;
                 memory_count() + page_count > total - reserve && spin < (1u << 22);
                 spin++) {
                gc_fsa();
                size_t   used  = memory_count();
                uint64_t cycle = atomic_load(&gc_cycle_count);
                if (used < lowest) {
                    lowest       = used;   // collection is making headway —
                    lowest_cycle = cycle;  // keep driving
                } else if (cycle >= lowest_cycle + 2) {
                    if (major_asked)
                        break;
                    major_asked = true;
                    atomic_store_explicit(&gc_major_request, true, memory_order_relaxed);
                    lowest_cycle = cycle + 1;   // the cycle under way, then the major
                }
            }
            gc_thread_info.stalled = false;
        }
    }

    if (page_count > 1)
        gc_note_run(page_count);
    atomic_fetch_add_explicit(&gc_alloc_clock, page_count, memory_order_relaxed);
    if (gc_thread_info.in_relocation)   // an evacuation target: the compaction budget's count
        atomic_fetch_add_explicit(&gc_cycle_compact_pages, page_count, memory_order_relaxed);
    atomic_fetch_add_explicit(&gc_scan_clock, (uint64_t)page_count * gc_scan_rate(),
                              memory_order_relaxed);

    // memory_pages_alloc hands back pages with UNDEFINED contents (see
    // claimed_run): the header must be zeroed here, and object slots are
    // zeroed individually at allocation in object_alloc_fast. The release fence
    // orders the header zeroing before the tag store — the conservative
    // scanner probes arbitrary candidate pages by tag, and must never see
    // the magic number ahead of zeroed bitmaps. (gc_page_free clears the tag
    // before releasing the pages, so stale magic cannot pre-date this store.)
    gc_page_t *page = memory_pages_alloc(page_count);
    memset(&page->head, 0, sizeof(page_head_t));
    page->head.pages = page_count;
    page->head.relocation = gc_thread_info.in_relocation;
    // Outside the cycle of its thread's last root scan, white in
    // the next (see THE HAND-OFF). Its thread's scan never runs between this
    // and the page joining new_pages: the thread is here, not held.
    atomic_store_explicit(&page->head.cycle_stamp,
                          GC_STAMP_BORN(gc_thread_info.scanned_cycle), memory_order_relaxed);
    page->head.stable_since = UINT64_MAX;   // "never pruned": the first prune
                                            // starts the stability clock
    atomic_thread_fence(memory_order_release);
    page->head.tag = PAGE_MAGIC_NUMBER;
    GC_TRACE_PAGE(page, GCT_ALLOC, NULL, page_count);

    LOG(TRACE, "gc_page_alloc(%d) = 0x%lx", page_count, (uintptr_t)page);

    return page;
}

static NOINLINE_DEBUG void gc_page_free(gc_page_t* page) {
    GC_STAT_BUMP(gc_stat_pages_freed);
    // DIAGNOSTIC: how long did an evacuated-from page outlive its evacuation?
    // It should die almost immediately — it holds only forwarding stubs, and
    // once every referrer has been snapped to the target nothing marks them.
    // Age is therefore a direct census of references the collector could NOT
    // rewrite (mutable slots are skipped by fixup on purpose; old-generation
    // referrers wait for a re-scan). Log2 buckets of cycles survived.
    if (UNLIKELY(gc_stats_enabled) && page->head.compacted) {
        uint32_t now = (uint32_t)atomic_load_explicit(&gc_cycle_count, memory_order_relaxed);
        uint32_t age = now > page->head.compacted_cycle ? now - page->head.compacted_cycle : 0;
        unsigned b = 0;
        while (age > 0 && b < GC_FWD_AGE_BUCKETS - 1) { age >>= 1; ++b; }
        gc_fwd_age[b] += 1;
        gc_fwd_freed  += 1;
    }
    assert(page->head.tag == PAGE_MAGIC_NUMBER);
    GC_TRACE_PAGE(page, GCT_FREE, &page->head.objects, 0);
    LOG(TRACE, "gc_page_free(%d) = 0x%lx", page->head.pages, (uintptr_t)page);

    // Straight back to mmap. A stale conservative stack slot that still
    // resolves into this page is handled by the scanner's own checks (FREE
    // marker, zeroed tag during re-initialisation, zeroed objects bitmap on
    // reuse) — see gc_object_is_on_heap_slow.
    page->head.tag = 0;
    memory_pages_free(page, page->head.pages);
}


static void object_get_page_and_slot(object_t* ptr, gc_page_t** page_out, ptrdiff_t* slot_out) {
    *page_out = (gc_page_t*)((intptr_t)ptr & ~(sizeof(gc_page_t)-1));
    *slot_out = (slot_t*)ptr - (*page_out)->slots;
    assert( (*page_out)->head.tag == PAGE_MAGIC_NUMBER );
    assert( (*slot_out) >= 0 && (*slot_out) < SLOTS_PER_PAGE );
}


static void default_roots_declaration_func(void(*declare)(object_t**)) { (void)declare; }
static roots_declaration_func_t declare_roots_yafl = default_roots_declaration_func;
EXPORT roots_declaration_func_t add_roots_declaration_func(roots_declaration_func_t f) {
    roots_declaration_func_t previous = declare_roots_yafl;
    declare_roots_yafl = f;
    return previous;
}

// The allocation FAST PATH (object_alloc_fast / object_new / zero_object_slots)
// lives in yafl.h and inlines into generated code. This is its slow half:
// multi-page objects, and bump-region refill — where the GC pacing clock ticks
// (gc_page_alloc). Refill then re-runs the fast path, which now succeeds (a
// fresh page's slot region is exactly MAX_OBJECT_SIZE). RAW: no zeroing here —
// object_alloc_fast zeroes at its call site (where the C compiler can elide),
// and array_create's pointer-free path zeroes the header slots alone.
static inline void gc_grey_flush(struct gc_thread_info *t);   // the hybrid barrier (below)

EXPORT void *object_alloc_slow_raw(size_t size, bool is_mutable) {
    size_t actual_size = (size + sizeof(slot_t) - 1) / sizeof(slot_t) * sizeof(slot_t);

    if (actual_size > MAX_OBJECT_SIZE) {
        // Object exceeds a single page's slot region: allocate a dedicated
        // multi-page run and treat the whole slot region as one object. Only
        // bit 0 of the head page's `objects` bitmap is set; subsequent
        // physical pages have no header of their own.
        size_t page_count = (sizeof(page_head_t) + actual_size + GC_PAGE_SIZE - 1) / GC_PAGE_SIZE;
        gc_page_t* page = gc_page_alloc(page_count);
        page->head.mutable = is_mutable;
        page->head.objects.a[0] = 1;
        list_link(&gc_thread_info.new_pages, (list_element_t*)&page->head.list);
        // Snapshot-smear guard — see object_alloc_fast_raw for the rationale.
        if (UNLIKELY(gc_alloc_tl.safe_point_request & GC_SAFE_POINT_SCAN_ROOTS))
            gc_alloc_black(page, 0);
        // Never sample relocation allocations: compaction targets are
        // GC-internal copies of objects that were already sampled at birth
        // (the forward hook re-keys the original record onto the copy) — a
        // sample here would double-count AND pollute the stack table with
        // a (GC)-suffixed variant of every mutator stack.
        if (UNLIKELY(yafl_heapprof_sample_enabled) && !gc_thread_info.in_relocation)
            yafl_heapprof_sample_alloc(page->slots, actual_size,
                                       page_count * (size_t)GC_PAGE_SIZE);
        return page->slots;
    }

    gc_page_t* new_page = gc_page_alloc(1);
    new_page->head.mutable = is_mutable;

    bump_pointers_t *bp = is_mutable
        ? &gc_alloc_tl.region_mutable
        : &gc_alloc_tl.region_immutable;
    bp->base = (char*)(new_page->slots);
    bp->bump = (char*)(new_page->slots + SLOTS_PER_PAGE);

    list_link(&gc_thread_info.new_pages, (list_element_t*)&new_page->head.list);

    void *object = object_alloc_fast_raw(size, is_mutable);
    // Relocation gate: see the multi-page arm above.
    if (UNLIKELY(yafl_heapprof_sample_enabled) && !gc_thread_info.in_relocation)
        yafl_heapprof_sample_alloc(object, actual_size, GC_PAGE_SIZE);
    return object;
}

EXPORT void* object_create(vtable_t *vtable) {
    assert(vtable->array_el_size == 0);
    // Every field is zero on return from object_new (the fast path zeroes the
    // object's slots). That NULL state is load-bearing — the generated code
    // writes each pointer field through the GC write barrier, which marks the
    // field's PRIOR value, and a partially-initialised object may be scanned;
    // NULL is safe, garbage is not.
    object_t *object = (object_t*)object_new(vtable, false);
    LOG(ULTRA, "ALLOC(0x%lx) -> %s", (uintptr_t)object, vtable->name);
    return object;
}

EXPORT void* array_create(vtable_t *vtable, int32_t length, bool pinned) {
    assert(length >= 0);
    assert(vtable->array_el_size != 0);
    size_t total = vtable->object_size + (size_t)vtable->array_el_size * (size_t)length;
    object_t *object;
    if (vtable->array_el_pointer_locations == 0) {
        // Pointer-free payload (byte/int/float arrays — file buffers, string
        // storage): every GC element scan gates on the element mask, so the
        // payload's zero state is load-bearing for NOTHING. Skip the fill —
        // the dominant memset for large IO buffers that are overwritten
        // immediately — and zero only the HEADER's slots (vtable, length and
        // any scalar fields; rounding into the first payload bytes is
        // harmless). The caller's contract is write-before-read on elements,
        // which YAFL_GC_POISON makes loud if ever violated.
        object = (object_t*)object_alloc_fast_raw(total, vtable->is_mutable);
        size_t header = ((size_t)vtable->object_size + sizeof(slot_t) - 1)
                        / sizeof(slot_t) * sizeof(slot_t);
        zero_object_slots(object, header);
    } else {
        // Pointer-bearing elements: the whole object must be zero — it may be
        // scanned before every element is written (the fill loop can suspend),
        // and NULL is safe where garbage is not.
        object = (object_t*)object_alloc_fast(total, vtable->is_mutable);
    }
    object->vtable = (vtable_t*)((uintptr_t)vtable_tag(vtable) | (pinned ? VTABLE_PIN_BIT : 0));
    *((int32_t*)(((char*)object)+(vtable->array_len_offset))) = length;
    LOG(ULTRA, "ALLOC(0x%lx) -> %s", (uintptr_t)object, vtable->name);
    return object;
}






EXPORT size_t object_get_size(object_t* ptr) {
    size_t size;
    vtable_t* vt = object_get_vtable(ptr);
    if (vt->array_len_offset) {
        uint32_t len = *(uint32_t*)&((char*)ptr)[vt->array_len_offset];
        size = vt->object_size + vt->array_el_size*len;
    } else {
        size = vt->object_size;
    }
    size_t actual_size = (size + sizeof(slot_t) - 1) / sizeof(slot_t) * sizeof(slot_t);
    return actual_size;
}

// The bytes an object's storage spans: its size, or — for an array whose
// capacity field (array_cap_offset) holds more than its length — the storage
// up to that capacity, which a late element write may fill. object_get_size
// stays the length's: the collector traces and copies only that much.
EXPORT size_t object_get_extent(object_t* ptr) {
    vtable_t* vt = object_get_vtable(ptr);
    if (vt->array_cap_offset) {
        uint32_t len = *(uint32_t*)&((char*)ptr)[vt->array_len_offset];
        uint32_t cap = *(uint32_t*)&((char*)ptr)[vt->array_cap_offset];
        if (cap > len) {
            size_t size = vt->object_size + vt->array_el_size * cap;
            return (size + sizeof(slot_t) - 1) / sizeof(slot_t) * sizeof(slot_t);
        }
    }
    return object_get_size(ptr);
}

// ── late pinning ─────────────────────────────────────────────────────────────
// Taking the pin on an object that is already published, so that a write-once
// field can be filled in without the object being exiled from relocation and
// promotion for the rest of its life. The bit is a MUTEX with exactly one
// owner: a peer writer, or the compactor claiming the object to evacuate it.
// object_pin (yafl.h) is the fast path and says what a late write owes; this
// is its slow half.

// Raised at a root scan that finds the thread's `old_writes` up, so the end of
// SCAN_ROOTS knows whether the walk of `old_pages` for newly flagged pages is
// worth doing at all. Without it every cycle would pay a list traversal of
// the whole old generation (12k+ pages on a self-compile) to discover nothing.
static _Atomic(bool) gc_cards_requested = false;

// A won late pin on a STAMPED object (object_pin_owed, yafl.h): card it, and
// flag its page and this thread for the next root scan. Under the pin and
// before the store, so the collector's clear-and-recheck (gc_card_object)
// either sees the pin or sees the store. Also compaction's, for the copy of a
// carded old object. The card, then the flag, both seq_cst: against the
// collector's clear of the flag and its fence (gc_page_take_carded_flag),
// either the collector reads this card or this flag lands after its clear.
EXPORT void object_pin_note_old(object_t* o) {
    gc_page_t *page = (gc_page_t*)((uintptr_t)o & ~(uintptr_t)(GC_PAGE_SIZE - 1));
    atomic_bitmap_fetch_set(&page->head.cards, (unsigned)((slot_t*)o - page->slots));
    atomic_store_explicit(&page->head.carded, true, memory_order_seq_cst);
    gc_alloc_tl.old_writes = true;
}

// The collector's half: clear a page's `carded` flag BEFORE reading its
// cards, with a full fence between. A store then a load of another location
// may otherwise pass each other (x86 and aarch64 both allow it): the read
// misses a card a late pin has just set, and the clear, landing late,
// overwrites the flag that pin raised — the page goes to `old_pages` with a
// card no walk will find.
static inline void gc_page_take_carded_flag(gc_page_t *page) {
    atomic_store_explicit(&page->head.carded, false, memory_order_relaxed);
    atomic_thread_fence(memory_order_seq_cst);
}
static inline bool gc_page_any_card(gc_page_t *page) {
    for (unsigned i = 0; i < sizeof(bitmap_t) / sizeof(mask_bits_t); ++i)
        if (atomic_load_explicit((_Atomic(mask_bits_t)*)&page->head.cards.a[i], memory_order_relaxed))
            return true;
    return false;
}

// object_resolve with every vtable-word load an ACQUIRE, so each load is
// ordered after the one before it (see object_same_moved).
static object_t* object_resolve_acquire(object_t* o) {
    for (;;) {
        vtable_t* vt = (vtable_t*)__atomic_load_n((uintptr_t*)&o->vtable, __ATOMIC_ACQUIRE);
        if (LIKELY(!vtable_is_forward(vt)))
            return o;
        o = (object_t*)vt;
    }
}

// object_same's slow half (yafl.h): at least one side was seen forwarding.
// Resolve both to their current copies. Either may move again while the other
// is resolved, so `a` is resolved a second time AFTER `b`: if it is still
// unforwarded then and differs from the current `b`, they are distinct (a copy
// newer than `a` would already have forwarded it). If `a` moved, go round
// with its new copy. The caller's fence orders the loads that obtained `a`
// and `b` before these.
EXPORT bool object_same_moved(object_t* a, object_t* b) {
    a = object_resolve_acquire(a);
    for (;;) {
        b = object_resolve_acquire(b);
        if (a == b)
            return true;
        object_t* again = object_resolve_acquire(a);
        if (again == a)
            return false;
        a = again;
    }
}

// object_pin_set's slow half (yafl.h): a moved object, a held pin, or an OLD
// stamp. The resolving pin waits, follows the move, and cards a stamped
// object (object_pin_owed); the store into the object actually pinned then
// owes what any store does.
EXPORT object_t* object_pin_set_slow(object_t* o, size_t offset, object_t* v) {
    object_t *held = object_pin_resolve(o);
    object_t **slot = (object_t**)((char*)held + offset);
    object_t *old = *slot;
    if (old == NULL)
        GC_STORE_IN(held, *slot, 1, v);
    object_unpin(held);
    return old;
}

// The empty slot of a won fast path, while this thread's root scan is pending:
// the store owes the insertion half (_gc_write_barrier_in2), which the store
// macro's call pays.
EXPORT object_t* object_pin_set_pending(object_t* o, size_t offset, object_t* v, uintptr_t won) {
    object_t **slot = (object_t**)((char*)o + offset);
    GC_STORE_IN(o, *slot, 1, v);
    __atomic_store_n((uintptr_t*)&o->vtable, won, __ATOMIC_RELEASE);
    return NULL;
}

EXPORT object_t* object_pin_resolve(object_t* o) {
    for (;;) {
        // Resolve relocation FIRST and afresh on every attempt: the write must
        // land on the copy the rest of the world will read, and the chain can
        // grow while we are waiting.
        o = object_resolve(o);
        if (object_try_pin(o)) {
            // Held now, so the word changes only by a stamp, which the pin
            // has just made futile: whatever it reads, the owed work is right.
            object_pin_owed(o, __atomic_load_n((uintptr_t*)&o->vtable, __ATOMIC_RELAXED));
            return o;
        }
        // Every possible holder releases after a bounded, allocation-free
        // section, so spinning is right and back-off would only add latency.
        cpu_relax();
    }
}

// Exported out-of-line alias of the inline accessor (yafl.h) for any caller
// that takes its address or links against the symbol.
#undef object_get_vtable
EXPORT vtable_t *object_get_vtable(object_t *object) {
    return object_get_vtable_inline(object);
}
#define object_get_vtable object_get_vtable_inline

EXPORT fun_t object_lookup_vtable(object_t *object, intptr_t id) {
    vtable_t* vtable = object_get_vtable(object);
    intptr_t index = id & vtable->functions_mask;   // byte offset into lookup[]
    vtable_entry_t* entry = (vtable_entry_t*)((char*)vtable->lookup + index);
    // Signed arithmetic is important here: blank entries hold id -1, so a miss
    // walks on until it reaches the abort handler the vtable plants — a safety
    // feature that costs us nothing. Probe from `index` until the ids match.
    while ((entry->i ^ id) > 0) entry++;
    return (fun_t){.f=entry->f, .o=object};
}



static bool gc_change_thread_state(struct gc_thread_info *thread_info, enum thread_state expected, enum thread_state desired) {
  return atomic_compare_exchange_strong(&thread_info->thread_state, &expected, desired);
}

static NOINLINE void gc_update_stack_address_and_registers() {
    // The scan starts at the stack pointer, so the callee-saved registers this
    // function's own prologue spilled are inside it: the asm below runs after
    // the compiler may already have reused one of them (clang borrows rbx for
    // the thread-local base on x86), whose slot then holds that, and the
    // caller's value survives only in the spill.
    void *sp;
    ARCH_READ_SP(sp);
    gc_thread_info.stack_lower_ptr = (object_t**)sp;
    setjmp(gc_thread_info.saved_registers);
    // setjmp pointer-mangles rbp (see gc_internal.h): dump the callee-saved
    // set raw so an object referenced only from a register still pins.
    ARCH_SAVE_CALLEE_REGS(gc_thread_info.saved_callee_regs);
}

// Start of potentially thread pausing IO
EXPORT void gc_io_begin() {
    LOG(TRACE, "io_begin");

    // Don't call object_gc_safe_point(), because things then get recursive

    assert(gc_thread_info.thread_state == THREAD_STATE_RUNNING);

    gc_update_stack_address_and_registers();
    atomic_store(&gc_thread_info.thread_state, THREAD_STATE_SUSPENDED);
}

// End of potentially thread pausing IO
EXPORT void gc_io_end() {
    LOG(TRACE, "io_end");

    do {
        // Load the state ONCE per spin. Comparing the atomic field twice
        // (as `state == A || state == B` does) races the scanner's
        // SUSPENDED_SCAN -> SUSPENDED restore: the first load can see
        // SUSPENDED_SCAN and the second SUSPENDED, failing both arms of a
        // perfectly legal transition.
        enum thread_state st = atomic_load(&gc_thread_info.thread_state);
        assert(st == THREAD_STATE_SUSPENDED || st == THREAD_STATE_SUSPENDED_SCAN);
        (void)st;
    } while (!gc_change_thread_state(&gc_thread_info, THREAD_STATE_SUSPENDED, THREAD_STATE_RUNNING));
}

// Any thread that can do allocation must call this early on. `stack_anchor`
// must point at a local in the CALLING frame (or shallower): it becomes the
// fixed end of this thread's conservative stack-scan window, so it must sit
// above every frame the thread will ever run managed work in. Capturing a
// local inside THIS function is wrong — this frame dies on return, the very
// next call from the caller reuses the region, and the top slice of that
// callee's frame then lies OUTSIDE the window (observed: a pinned local
// 8 bytes above it, never scanned — found by test_gc_fwd_chain).
EXPORT void gc_declare_thread(thread_roots_declaration_func_t thread_roots_declaration_func, void*thread_roots_context, object_t** stack_anchor) {
    yafl_stack_guard_init();   // turn a stack overflow on this thread into a clean error
    yafl_prof_thread_init();   // no-op unless the program ran yafl_prof_init (--profile)
    yafl_heapprof_thread_init();   // no-op unless YAFL_HEAPPROF is set
#ifdef STACK_GROWS_DOWN
    gc_thread_info.stack_upper_ptr = stack_anchor;
#else
    gc_thread_info.stack_lower_ptr = stack_anchor;
#endif

    gc_thread_info.thread_roots_declaration_func = thread_roots_declaration_func;
    gc_thread_info.thread_roots_context = thread_roots_context;

    gc_thread_info.next = threads;
    gc_thread_info.thread_state = THREAD_STATE_RUNNING;
    // Wire the collector's remote view of this thread's allocation state (the
    // public gc_alloc_tl thread-local the inline fast path uses).
    gc_thread_info.alloc = &gc_alloc_tl;

    gc_thread_info.new_pages.next = &gc_thread_info.new_pages;
    gc_thread_info.new_pages.prev = &gc_thread_info.new_pages;

    // Listed under fsa_lock, which every move into and out of the root scan
    // holds: so the cycle this thread's first scan falls in is known here,
    // and its pages are stamped for it (see THE HAND-OFF). Opening or
    // mid-scan, this cycle's, still to scan it — and until then the thread
    // allocates black and shades what it stores, like every thread the cycle
    // opened on (GC_SAFE_POINT_SCAN_ROOTS); otherwise the next one's.
    for (bool expected = false;
         !atomic_compare_exchange_weak(&fsa_lock, &expected, true);
         expected = false)
        cpu_relax();
    // It has run no barrier, so it starts out acknowledging the cycle open
    // now, if any (THE OPENING HANDSHAKE).
    uint32_t cycle = atomic_load_explicit(&gc_handoff_cycle, memory_order_relaxed);
    atomic_store_explicit(&gc_thread_info.acked_cycle, cycle, memory_order_relaxed);
    enum gc_stage st = atomic_load_explicit(&stage, memory_order_relaxed);
    if (st == GC_STAGE_STARTING || st == GC_STAGE_SCAN_ROOTS) {
        gc_thread_info.scanned_cycle = cycle - 1;
        atomic_fetch_or(&gc_alloc_tl.safe_point_request, GC_SAFE_POINT_SCAN_ROOTS);
    } else {
        gc_thread_info.scanned_cycle = cycle;
    }
    while (!atomic_compare_exchange_weak(&threads, &gc_thread_info.next, &gc_thread_info));
    gc_thread_info.listed = true;
    atomic_store(&fsa_lock, false);
}

// Compaction's targets for an OLD page's objects, in a major (the only time an
// old page is pruned): pages BORN OLD. The objects' referrers are old, and no
// minor traces them until the next major rewrites them past the forwarders;
// a young copy would be reclaimed under them in the meantime. Each executor
// bumps through a page of its own, taken onto `old_pages` as it starts, and
// starts a fresh one every cycle, so a later major never bumps into a page it
// has in its rotation. The vacated page, all forwarders, stays old too: old
// referrers reach the copies through it until that next major.
static thread_local char    *gc_old_copy_bump, *gc_old_copy_base;
static thread_local uint64_t gc_old_copy_cycle;
static void *gc_old_copy_alloc(size_t size) {
    size_t actual = (size + sizeof(slot_t) - 1) / sizeof(slot_t) * sizeof(slot_t);
    uint64_t cycle = atomic_load_explicit(&gc_cycle_count, memory_order_relaxed);
    if (gc_old_copy_bump == NULL || gc_old_copy_cycle != cycle
            || (size_t)(gc_old_copy_bump - gc_old_copy_base) < actual) {
        gc_page_t *page = gc_page_alloc(1);
        page->head.old = true;
        gc_pool_lock();
        list_link(&old_pages, (list_element_t*)&page->head.list);
        gc_pool_unlock();
        atomic_fetch_add_explicit(&gc_old_page_count, 1, memory_order_relaxed);
        gc_old_copy_base  = (char*)page->slots;
        gc_old_copy_bump  = (char*)(page->slots + SLOTS_PER_PAGE);
        gc_old_copy_cycle = cycle;
    }
    gc_old_copy_bump -= actual;
    void *object = gc_old_copy_bump;
    gc_page_t *page = (gc_page_t*)((uintptr_t)object & ~(uintptr_t)(GC_PAGE_SIZE - 1));
    bitmap_fetch_set(&page->head.objects, (unsigned)((slot_t*)object - page->slots));
    return object;
}

// A target the claim did not use: an old page is not pruned until the next
// major, so an orphan would sit there, uninitialised but counted an object,
// for a conservative word or the validator to read. The target was this
// executor's last allocation, so its bump simply moves back.
static void gc_old_copy_unalloc(void *object, size_t size) {
    size_t actual = (size + sizeof(slot_t) - 1) / sizeof(slot_t) * sizeof(slot_t);
    gc_page_t *page = (gc_page_t*)((uintptr_t)object & ~(uintptr_t)(GC_PAGE_SIZE - 1));
    unsigned slot = (unsigned)((slot_t*)object - page->slots);
    page->head.objects.a[slot / GC_MASK_SIZE] &= ~((mask_bits_t)1 << (slot % GC_MASK_SIZE));
    assert((char*)object == gc_old_copy_bump);
    gc_old_copy_bump += actual;
}

static NOINLINE_DEBUG void gc_compact_page(gc_page_t *page) {
    // Runtime threshold (YAFL_GC_COMPACT_PERCENT); 0 disables compaction.
    const unsigned pct = gc_compact_percent;
    if (pct == 0)
        return;

    // The cycle's compaction budget is spent: prune only. Checked once, before
    // the page is started — a page is evacuated whole or not at all, so its
    // own target allocations may carry the count past the limit.
    if (atomic_load_explicit(&gc_cycle_compact_pages, memory_order_relaxed) >= gc_cycle_compact_limit) {
        atomic_fetch_add_explicit(&gc_cycle_compact_skipped, 1, memory_order_relaxed);
        return;
    }
    // A page in a nearly-free block is emptied whatever its occupancy: moving
    // it out opens a window a multi-page run can use (#134; mmap.c, the busy
    // and sparse blocks). Not a page compaction itself filled: see
    // page_head.relocation.
    const bool in_sparse_block = !page->head.relocation && memory_page_in_sparse_block(page);
    const unsigned slots_threshold = in_sparse_block
        ? SLOTS_PER_PAGE
        : SLOTS_PER_PAGE * pct / 100;

    // Previously compacted. If we do it again we'll be making redundent copies.
    if (page->head.compacted)
        return;

    // Don't compact pages reachable from a conservative (stack/register) root:
    // those references can't be rewritten to follow the forwarding pointer, so
    // the original must stay put. `pinned` is set during root scanning and reset
    // when the page is pruned, so it reflects this cycle's conservative roots.
    if (page->head.scanner.pinned)
        return;

    // Don't compact these types of pages.
    if (page->head.mutable || page->head.pages > 1)
        return;

    // Don't compact pages with too many objects. This test is faster than counting up
    // the total size of all of the objects.
    if (bitmap_count(&page->head.objects) > slots_threshold)
        return;

    unsigned total = 0;
    unsigned object_count = 0;
    // Sized to the worst case rather than to the threshold: the bound is now a
    // runtime value, and a page can hold at most SLOTS_PER_PAGE objects. ~2KB
    // of stack; the bitmap_count gate above still caps what is actually filled.
    struct { uint16_t o; uint16_t s; } objects[SLOTS_PER_PAGE];

    // Find size and offset of each object
    // If we hit the upper size threshold, abort the operation
    for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
        mask_bits_t bits = page->head.objects.a[index];
        unsigned offset = index * GC_MASK_SIZE;
        while (bits) {
            unsigned slot = __builtin_ctzll(bits) + offset;
            bits &= bits-1;

            // PINNED objects stay at their address: a runtime primitive is
            // mid-mutation on a raw pointer (see yafl.h object_pin). Leave it
            // out of the evacuation set; the page simply keeps serving it.
            object_t *candidate = (object_t*)&page->slots[slot];
            if (vtable_is_pinned(candidate->vtable)) {
                continue;
            }
            size_t size = object_get_size(candidate);
            objects[object_count].o = slot;
            objects[object_count].s = size;
            object_count += 1;

            total += size;
            if (total > slots_threshold*sizeof(slot_t))
                return; // Too big for compaction, this time
        }
    }

    // Copy each object to newly allocated space. Flag the thread so these
    // target allocations may use the relocation reserve — they are the one
    // class of allocation that must succeed near full, because each evacuated
    // page returns more pages than the evacuation consumed.
    if (in_sparse_block && total > SLOTS_PER_PAGE * pct / 100 * sizeof(slot_t))
        atomic_fetch_add_explicit(&gc_sparse_compactions, 1, memory_order_relaxed);
    page->head.compacted = true;
    page->head.compacted_cycle = (uint32_t)atomic_load_explicit(&gc_cycle_count, memory_order_relaxed);
    bool was_in_relocation = gc_thread_info.in_relocation;
    gc_thread_info.in_relocation = true;
    bitmap_t moved = {0};
    for (unsigned index = 0; index < object_count; ++index) {
        object_t *object = (object_t*)&page->slots[objects[index].o];
        size_t      size = objects[index].s;

        // Target FIRST, claim second. The pin bit is a mutex shared with late
        // writers (yafl.h object_try_pin), so the window between claiming and
        // publishing the forward word is time a writer may spend spinning —
        // it must contain no allocation. A target that goes unused because
        // the claim lost is ordinary garbage, collected next cycle; that only
        // happens under genuine contention, which is rare.
        object_t *target = page->head.was_old ? (object_t*)gc_old_copy_alloc(size)
                                              : (object_t*)object_alloc_fast(size, false);

        // Claim: CAS the vtable word to pinned. Fails if a mutator holds the
        // pin (mid-write — leave the object where it is, exactly as the
        // pre-scan's pinned check does) or if the word already forwards.
        if (!object_try_pin(object)) {
            if (page->head.was_old) gc_old_copy_unalloc(target, size);
            continue;
        }
        // An array built in place (array_cap_offset set) grows its `length`
        // under this same pin, so the size read before the claim may be
        // stale: copying it would drop the bytes appended since. Re-read under
        // the pin; on a change, leave the object where it is (the unused
        // target is ordinary garbage). Nothing else can change size.
        vtable_t *cvt = vtable_untag(object->vtable);
        if (UNLIKELY(cvt->array_cap_offset) && object_get_size(object) != size) {
            object_unpin(object);
            if (page->head.was_old) gc_old_copy_unalloc(target, size);
            continue;
        }

        // Drop the PIN: the vtable TAG must survive onto the copy, or the
        // copy's own header would read as a forwarding pointer. An old
        // object's copy is old too (gc_old_copy_alloc), so it keeps the OLD
        // stamp and its card; a young object's copy has none. (A stamp on a
        // young object — a refused promotion's — would only cost its late
        // pins a needless card.)
        vtable_t *vt = page->head.was_old
            ? (vtable_t*)((uintptr_t)vtable_tag(cvt) | VTABLE_OLD_BIT)
            : vtable_tag(cvt);
        memcpy(target, object, size);
        // The memcpy copied the CLAIMED word, pin bit and all. Clear it on the
        // copy before anyone can reach it — the target is still private here,
        // so a plain store is enough.
        target->vtable = vt;
        if (page->head.was_old && bitmap_test(&page->head.cards, objects[index].o)) {
            // The copy takes the card, and the stub KEEPS it: old referrers
            // reach the stub until the next major rewrites them, and a reader
            // through one reads the stub's own body. A minor never scans an
            // old page, so only the card's trace keeps that body's young
            // referents alive and rewrites it when they move
            // (test_gc_old_stub_card). The copy is carded as a late pin
            // would card it, and the next minor's root scans find its page.
            object_pin_note_old(target);
        }
        // An array built in place owned only `length` elements' worth of the
        // copy: its spare capacity stayed behind, so say so on the copy.
        if (UNLIKELY(cvt->array_cap_offset))
            *(uint32_t*)((char*)target + cvt->array_cap_offset) =
                *(uint32_t*)((char*)target + cvt->array_len_offset);
        // Publish the forwarding pointer, releasing the copy's contents: a
        // reader that follows this word must see a fully written object. The
        // store also drops the pin (a heap address has bit 0 clear), handing
        // the object over to the lazy-fixup protocol.
        __atomic_store_n((uintptr_t*)&object->vtable, (uintptr_t)target,
                         __ATOMIC_RELEASE);
        moved.a[objects[index].o / GC_MASK_SIZE] |= (mask_bits_t)1 << (objects[index].o % GC_MASK_SIZE);
        if (UNLIKELY(yafl_heapprof_sample_enabled))
            yafl_heapprof_sample_forwarded(object, target);
    }
    gc_thread_info.in_relocation = was_in_relocation;
    GC_TRACE_PAGE(page, GCT_EVACUATE, &moved, 0);
}








bool gc_object_is_on_heap_slow(object_t *object) {
    uintptr_t asint = (uintptr_t)object;
    gc_page_t *page = (gc_page_t*)(asint &~ (GC_PAGE_SIZE-1));
    return object != NULL                     // Must have a non-zero value
        && (asint & (GC_SLOT_SIZE-1)) == 0    // Pointer aligns with slot boundaries
        && memory_pages_is_alloc_head(object)  // Pointer lands on a real page on managed heap
        // Page header carries the live magic tag. A conservative candidate can
        // be a stale stack slot pointing into a page that is being drained
        // (tag already zeroed, marker not yet FREE) or re-initialised (marker
        // HEAD, tag not yet written) by a concurrent gc_page_alloc — such a
        // page holds no live objects, so rejecting it is always correct.
        && page->head.tag == PAGE_MAGIC_NUMBER
        && (asint & (GC_PAGE_SIZE-1)) >= offsetof(gc_page_t, slots)             // Does NOT point into the page header
        && bitmap_test(&page->head.objects, ((slot_t*)object) - page->slots);   // Is a real and exists object in this page
}

static bool gc_object_is_on_heap_fast(object_t *object) {
    // One unsigned compare covers NULL (wraps to huge), static objects
    // (outside the mmap region) and wild values — WITHOUT touching the
    // candidate object's memory. This range check is also what lets the
    // vtable word be an ordinary pointer: heap-vs-static needs no tag bit.
    return ((intptr_t)object & PTR_TAG_MASK) == 0          // No packed data: rejects PTR_TAG_INTEGER (0x2) and PTR_TAG_STRING (0x4); callers pass gc_ref(word), so a TASK-tagged word arrives untagged
        && (size_t)((char*)object - _memory_heap_base) < _memory_heap_bytes;
}


// A word of a conservatively scanned range, read at ANY byte offset. An
// optimising C compiler may keep a pointer at an address that is not a
// multiple of the word size: clang's SROA gives an aggregate slice its own
// stack slot aligned only as far as the slice's start offset allows, so a
// slice that starts in padding and carries a pointer field holds it at, say,
// 4 mod 8, with no aligned copy anywhere (test_gc_misaligned_root). The stack
// scan therefore tries every byte offset. memcpy is the defined unaligned
// load; it compiles to one move.
static inline object_t *gc_stack_word_at(const char *p) {
    object_t *w;
    memcpy(&w, p, sizeof w);
    return w;
}

// The object stores' out-of-line half (yafl.h, "The parts").
EXPORT void gc_store_before(object_t **slot, ptr_mask_t mask) {
    if (UNLIKELY(gc_write_barrier_requested)) _gc_write_barrier_in2(slot, mask);
    GC_PUBLISH_FENCE();
}
// The atomic stores (yafl.h, "The atomic stores"). Before each attempt: the
// overwrite's barrier and the shade of `expected`.
EXPORT bool gc_cas(_Atomic(object_t*) *slot, object_t **expected, object_t *desired) {
    gc_store_before((object_t**)slot, 1);
    if (UNLIKELY(gc_write_barrier_requested)) _gc_mark_as_seen2(*expected);
    return atomic_compare_exchange_strong(slot, expected, desired);
}
EXPORT object_t *gc_exchange(_Atomic(object_t*) *slot, object_t *desired) {
    object_t *old = atomic_load(slot);
    while (!gc_cas(slot, &old, desired)) {}
    return old;
}

static void atomic_gc_object_mark_as_seen$counted(gc_page_t *page, ptrdiff_t slot);
static void atomic_gc_object_mark_as_seen$push(gc_page_t *page, ptrdiff_t slot);
// A mutator's mark is two steps: set the object's atomic_seen bit, then, if
// its page was already processed this epoch, push the page on the reprocess
// ring so the object gets scanned. A marker that meets the object between
// the two sees the bit and leaves the object to that push (mark_object's
// pre-filter: "the setter made the worklist decision"). Were the mark stage
// to retire in between, the push would land after it and be dropped: the
// object kept by prune's residue merge but never scanned, its children freed
// under it. So the mutator is counted across both steps, and the tail retires
// only with no writer in the window and the ring empty (test_gc_writer_window).
// Exact: a marker that saw the bit read it after the increment, and before
// the retire.
//
// The count is per thread (ring_writing), on the thread's own line, so marks
// on different threads share nothing; the tail reads each over the `threads`
// chain. A thread not yet on the chain counts in gc_ring_writers instead.
// Reading the counts one after another misses nothing one shared count
// would see. The case that matters is a marker that saw a writer's bit and
// finished its page: that finish goes through the pool lock, and the tail
// takes the lock before it loads the chain and every count, so the chain
// (count up -> bit -> marker's unlock -> tail's lock -> its reads) orders the
// writer's count, and the writer's own push onto the chain, before the
// tail's reads, whatever their order. A writer whose count rises only after
// the tail read it has a bit no marker has seen yet: the late entry
// gc_fsa_mark_sweep_tail describes, harmless under SATB.
//
// Only a mark that may set the bit is counted. The FILTER skips an old page,
// or a bit already set (the bit's setter, counted, made the decision), so
// marking can retire under a busy mutator, each object entering the window
// about once a cycle. The filter only ever skips: what it read may belong to
// an earlier cycle, so the window decides afresh ($push).
static NOINLINE_DEBUG void atomic_gc_object_mark_as_seen(object_t *object) {
    // The flag that led here was read up: see what the cycle's opening wrote
    // before acting on any of it (THE HAND-OFF, OPENING AND CLOSING).
    atomic_thread_fence(memory_order_acquire);
    gc_page_t* page; ptrdiff_t slot;
    object_get_page_and_slot(object, &page, &slot);
    assert(bitmap_test(&page->head.objects, slot));
    if (page->head.old) return;   // old generation: implicitly live in minor cycles
    if (bitmap_test(&page->head.scanner.seen, slot)) return;
    mask_bits_t bit = ((mask_bits_t)1) << (slot % GC_MASK_SIZE);
    if (atomic_load_explicit((_Atomic(mask_bits_t)*)&page->head.scanner.atomic_seen.a[slot / GC_MASK_SIZE],
                             memory_order_relaxed) & bit) return;
    atomic_gc_object_mark_as_seen$counted(page, slot);
}

// The barrier past its filter: counted, then decided inside the window.
static void atomic_gc_object_mark_as_seen$counted(gc_page_t *page, ptrdiff_t slot) {
    struct gc_thread_info *t = &gc_thread_info;
    if (LIKELY(t->listed)) {
        // Only this thread writes it: the increment is a load and a store.
        // seq_cst: the count is up before the bit can be seen.
        uint32_t n = atomic_load_explicit(&t->ring_writing, memory_order_relaxed);
        atomic_store_explicit(&t->ring_writing, n + 1, memory_order_seq_cst);
        atomic_gc_object_mark_as_seen$push(page, slot);
        atomic_store_explicit(&t->ring_writing, n, memory_order_seq_cst);
    } else {
        atomic_fetch_add_explicit(&gc_ring_writers, 1, memory_order_seq_cst);
        atomic_gc_object_mark_as_seen$push(page, slot);
        atomic_fetch_sub_explicit(&gc_ring_writers, 1, memory_order_seq_cst);
    }
}

// Hand a processed page to the collector through the reprocess ring (a
// mutator cannot take the pool lock). On overflow the push is dropped and the
// flag raised; the mark tail then re-scans every processed page.
static void gc_fsa_mark_sweep$ring_push(gc_page_t *page) {
#ifdef YAFL_GC_WRITER_PROBE
    // Test-only hook (tests/test_gc_writer_window.c): the bit is set and
    // the page not yet pushed, where another executor may run the tail.
    { extern void gc_test_writer_probe(void); gc_test_writer_probe(); }
#endif

    for (size_t scan_index = 0; scan_index < sizeof(reprocess_page_list) / sizeof(gc_page_t*); ++scan_index)
        if (reprocess_page_list[scan_index] == page)
            return;

    size_t tail = reprocess_page_tail;
    do {if (tail - reprocess_page_head >= sizeof(reprocess_page_list) / sizeof(gc_page_t*)) {
            atomic_store(&reprocess_overflow_flag, true);
            return;
        }
    } while (!atomic_compare_exchange_strong(&reprocess_page_tail, &tail, tail+1));
    // Fill the slot only once it is EMPTY. The capacity check above counts
    // head, and head moves when a pump CLAIMS an index, before it takes
    // the slot: so index tail - 16, one lap back on this same slot, may be
    // claimed and still untaken here. A plain store overwrote that entry —
    // its pump took this one in its place, every later take on the slot
    // ran a lap ahead, and the cycle's last pump claimed an index whose
    // entry was already gone and spun on the empty slot for good, in
    // flight, so marking never retired (issue #132,
    // test_gc_ring_lap_window). Waiting is safe: a full slot here can only
    // be a claimed entry whose pump is already on its way to take it, and
    // that pump waits on nothing of ours.
    _Atomic(gc_page_t*) *slot = &reprocess_page_list[tail % REPROCESS_PAGE_COUNT];
    for (gc_page_t *empty = NULL;
         !atomic_compare_exchange_weak(slot, &empty, page);
         empty = NULL)
        cpu_relax();
}

static void atomic_gc_object_mark_as_seen$push(gc_page_t *page, ptrdiff_t slot) {
    // Inside the writer's window: with marking closed, nothing; open, every
    // decision afresh, since the filter may have read an earlier cycle (THE
    // HAND-OFF, OPENING AND CLOSING). An old page is left alone: handed over,
    // it would join a minor's scan list, where nothing marks its objects. So
    // is a page born this cycle: a mark there would outlive the cycle,
    // unscanned. A white page is handed over losslessly (first mark); a
    // processed one takes the ring, whose overflow re-scan covers exactly the
    // processed pages.
    if (!atomic_load_explicit(&gc_handoff_open, memory_order_seq_cst))
        return;
    if (page->head.old || gc_handoff_outside(page))
        return;
    if (atomic_bitmap_fetch_set(&page->head.scanner.atomic_seen, slot))
        return;
    if (gc_handoff_first_mark(page))
        return;
    if (page->head.processed_by_epoch == epoch)
        gc_fsa_mark_sweep$ring_push(page);
}

static NOINLINE_DEBUG void atomic_gc_object_seen_by_field(object_t **field_ptr) {
    _Atomic(object_t*)* slot = (_Atomic(object_t*)*)field_ptr;
    object_t *object = gc_ref(atomic_load_explicit(slot, memory_order_relaxed));
    while (gc_object_is_on_heap_fast(object)) {
        atomic_gc_object_mark_as_seen(object);
        if (LIKELY(!vtable_is_forward(object->vtable))) break;
        // Snap the slot past the forwarder only if it still holds it. Roots
        // and fields are written by mutators while this runs (the snapshot,
        // and every thread's barriers and publishes, come through here), and
        // a plain store would put the forwarder's copy back over a value just
        // stored. A failed CAS means the slot moved on; its new value is the
        // writer's to publish.
        object_t* stale = object;
        object = (object_t*)object->vtable;
        atomic_compare_exchange_strong(slot, &stale, object);
    }
}






#ifdef YAFL_GC_VALIDATE_OLD
// Diagnostic walk (test builds): see the call site in gc_fsa_start.
static void gc_validate_old_edge(gc_page_t *page, object_t *object,
                                 object_t *child) {
    child = gc_ref(child);
    if (!gc_object_is_on_heap_fast(child)) return;
    gc_page_t *cp = (gc_page_t*)((uintptr_t)child &~ (uintptr_t)(GC_PAGE_SIZE-1));
    // Liveness first: the child's slot bit must be set in its page's object
    // bitmap. A page-flag check alone can be laundered — a dangling pointer
    // into a freed-and-recycled page reads whatever flags the new tenant
    // has. (Forwarded children excluse: the slot bit moves with the copy.)
    unsigned slot = (unsigned)(((uintptr_t)child - (uintptr_t)cp->slots) / GC_SLOT_SIZE);
    bool live = (uintptr_t)child >= (uintptr_t)cp->slots
             && bitmap_test(&cp->head.objects, slot);
    if (live && (cp == page || cp->head.old)) return;
    if (live && vtable_is_forward(child->vtable)) return;
    if (!live) fprintf(stderr, "[VALIDATE_OLD] DEAD TARGET (slot bit clear)\n");
    fprintf(stderr, "[VALIDATE_OLD] cycle=%llu old page %p obj %p -> child %p "
            "on page %p (old=%d compacted=%d mutable=%d) "
            "child vtable word=%p forward=%d\n",
            (unsigned long long)atomic_load(&gc_cycle_count),
            (void*)page, (void*)object, (void*)child, (void*)cp,
            cp->head.old, cp->head.compacted, cp->head.mutable,
            (void*)child->vtable, (int)vtable_is_forward(child->vtable));
    fflush(stderr);
    abort();
}

static void gc_validate_old_list(list_element_t *list) {
    for (list_element_t *node = list->next; node != list; node = node->next) {
        gc_page_t *page = (gc_page_t*)node;
        for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
            mask_bits_t bits = page->head.objects.a[index];
            unsigned  offset = index * GC_MASK_SIZE;
            while (bits) {
                unsigned slot = __builtin_ctzll(bits) + offset;
                bits &= bits-1;
                object_t *object = (object_t*)&page->slots[slot];
                // A forwarder (a compacted old page waits, old, for the next
                // major to rewrite its referrers) is checked at its copy.
                if (vtable_is_forward(object->vtable))
                    continue;
                // Every object on an old page carries the stamp: a late pin
                // that finds none owes no report (object_pin, yafl.h).
                if (!((uintptr_t)object->vtable & VTABLE_OLD_BIT)) {
                    fprintf(stderr, "[VALIDATE_OLD] cycle=%llu old page %p obj %p "
                            "has no OLD stamp (vtable word=%p)\n",
                            (unsigned long long)atomic_load(&gc_cycle_count),
                            (void*)page, (void*)object, (void*)object->vtable);
                    fflush(stderr);
                    abort();
                }
                // A carded object may point at young ones (that is what the
                // card says); a pinned one is mid-write, its card set first.
                if (bitmap_test(&page->head.cards, slot) || vtable_is_pinned(object->vtable))
                    continue;
                vtable_t *vt = vtable_untag(object->vtable);
                GC_FOR_EACH_PTR_WINDOW(vt, object, m, slots)
                while (m) {
                    unsigned i = __builtin_ctzll(m); m &= m-1;
                    gc_validate_old_edge(page, object, slots[i]);
                }
                if (vt->array_el_pointer_locations) {
                    uint32_t len = *(uint32_t*)&((char*)object)[vt->array_len_offset];
                    char*  array = ((char*)object) + vt->object_size;
                    for (; len-- > 0; array += vt->array_el_size) {
                        ptr_mask_t am = vt->array_el_pointer_locations;
                        while (am) {
                            unsigned i = __builtin_ctzll(am); am &= am-1;
                            gc_validate_old_edge(page, object, ((object_t**)array)[i]);
                        }
                    }
                }
            }
        }
    }
}

static void gc_validate_old_pages(void) {
    gc_pool_lock();
    gc_validate_old_list(&old_pages);
    gc_validate_old_list(&carded_pages);
    gc_pool_unlock();
}
#endif

// Mark what a carded object's fields hold, through the fields: a referent
// that compaction moved is followed, and the field rewritten to its copy.
static void gc_trace_carded_fields(object_t *object, vtable_t *vt) {
    GC_FOR_EACH_PTR_WINDOW(vt, object, m, slots)
    while (m) {
        unsigned i = __builtin_ctzll(m); m &= m - 1;
        atomic_gc_object_seen_by_field(&slots[i]);
    }
    if (vt->array_el_pointer_locations) {
        uint32_t len = *(uint32_t*)&((char*)object)[vt->array_len_offset];
        char *array = ((char*)object) + vt->object_size;
        for (; len-- > 0; array += vt->array_el_size) {
            ptr_mask_t am = vt->array_el_pointer_locations;
            while (am) {
                unsigned i = __builtin_ctzll(am); am &= am - 1;
                atomic_gc_object_seen_by_field(&((object_t**)array)[i]);
            }
        }
    }
}

static bool gc_object_refs_are_old(gc_page_t *page, object_t *object, vtable_t *vt);

// One card: trace the object's fields, then keep the card only while the
// object still holds something young. CLEAR FIRST, then re-check: a late pin
// sets the card under the pin and before its store (object_pin_note_old), so
// either its card lands after the clear, or the re-check reads the pin or —
// past the unpin's release — the store. Returns whether the card stays.
static bool gc_card_object(gc_page_t *page, unsigned slot) {
    mask_bits_t bit = (mask_bits_t)1 << (slot % GC_MASK_SIZE);
    atomic_fetch_and_explicit((_Atomic(mask_bits_t)*)&page->head.cards.a[slot / GC_MASK_SIZE],
                              ~bit, memory_order_seq_cst);
    if (!bitmap_test(&page->head.objects, slot))
        return false;                        // died (a major's prune left the bit)
    object_t *object = (object_t*)&page->slots[slot];
    uintptr_t word = __atomic_load_n((uintptr_t*)&object->vtable, __ATOMIC_ACQUIRE);
    // A STUB (an old object a major moved) is traced like the object it was:
    // its body, through its copy's vtable, as the scanner does a young stub's.
    vtable_t *vt = vtable_is_forward((vtable_t*)word) ? object_get_vtable_inline(object)
                                                      : vtable_untag((vtable_t*)word);
    gc_trace_carded_fields(object, vt);
    if (!vtable_is_pinned((vtable_t*)word) && gc_object_refs_are_old(page, object, vt))
        return false;
    atomic_fetch_or_explicit((_Atomic(mask_bits_t)*)&page->head.cards.a[slot / GC_MASK_SIZE],
                             bit, memory_order_relaxed);
    return true;
}

// The CARDS, at the end of SCAN_ROOTS (see the generations comment). First
// the old pages a late pin flagged since the last scan join `carded_pages` —
// a walk of `old_pages` only when some thread's root scan raised the request,
// so the common case costs one atomic read. Then every carded object's fields
// are traced, and a page left with no cards goes back to `old_pages`.
//
// Every writer's root scan precedes this, so every late write made before its
// writer's scan is traced by the cycle in flight — which is what the ragged
// snapshot needs: an old page is not traced, and the writer may have dropped
// the value since. A write after its writer's scan needs nothing this cycle
// (the writer held the value at the scan, or it was born marked); its
// thread's flag waits for the next cycle's scan.
//
// A minor only: a major has taken both lists into its rotation, where every
// object is traced anyway, and its prune returns each page to the right list.
static void gc_collect_cards(void) {
    if (UNLIKELY(atomic_exchange_explicit(&gc_cards_requested, false,
                                          memory_order_acquire))) {
        gc_pool_lock();
        for (list_element_t *node = old_pages.next; node != &old_pages; ) {
            gc_page_t *p = (gc_page_t*)node;
            node = node->next;               // saved: the unlink below clears it
            if (!atomic_exchange_explicit(&p->head.carded, false, memory_order_acquire))
                continue;
            list_unlink((list_element_t*)&p->head.list);
            list_link(&carded_pages, (list_element_t*)&p->head.list);
            gc_carded_page_count += 1;
        }
        gc_pool_unlock();
    }
    // Pages left with no card go back to `old_pages` together, under one hold
    // of the lock. Nothing else touches `carded_pages` in this exclusive stage
    // (prune publishes into it, and a major's start takes it), so the walk
    // gathers them on a local chain first.
    list_element_t emptied = {&emptied, &emptied};
    size_t emptied_n = 0;
    for (list_element_t *node = carded_pages.next; node != &carded_pages; ) {
        gc_page_t *p = (gc_page_t*)node;
        node = node->next;
        // Cleared before the cards are read: a pin that sets one after this
        // read flags the page again, and its thread's next scan finds it.
        gc_page_take_carded_flag(p);
        bool any = false;
        for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
            mask_bits_t bits = atomic_load_explicit((_Atomic(mask_bits_t)*)&p->head.cards.a[index],
                                                    memory_order_acquire);
            while (bits) {
                unsigned slot = __builtin_ctzll(bits) + index * GC_MASK_SIZE;
                bits &= bits - 1;
                any |= gc_card_object(p, slot);
            }
        }
        if (!any) {
            list_unlink((list_element_t*)&p->head.list);
            list_link(&emptied, (list_element_t*)&p->head.list);
            emptied_n += 1;
        }
    }
    if (emptied_n != 0) {
        gc_pool_lock();
        list_move(&old_pages, &emptied);
        gc_carded_page_count -= emptied_n;
        gc_pool_unlock();
    }
}

static NOINLINE_DEBUG enum gc_stage gc_fsa_start() {
    // The ring starts empty. The cycle opens once all of this is written,
    // just before the barrier flag goes up (THE HAND-OFF, OPENING AND
    // CLOSING).
    reprocess_page_head = reprocess_page_tail = 0;
    memset(reprocess_page_list, 0, sizeof(reprocess_page_list));
    if (++epoch == 0)
        epoch = 1;

    // This cycle's sparse threshold, from the blocks as they are (#134).
    memory_blocks_retarget();

    // This cycle's compaction budget, from the headroom it starts with.
    {
        size_t total = memory_total_pages(), used = memory_count();
        size_t free  = used < total ? total - used : 0;
        gc_cycle_compact_limit = free / 100 * gc_compact_free_percent
                               + free % 100 * gc_compact_free_percent / 100;
        atomic_store_explicit(&gc_cycle_compact_pages, 0, memory_order_relaxed);
        atomic_store_explicit(&gc_cycle_compact_skipped, 0, memory_order_relaxed);
    }

#ifdef YAFL_GC_VALIDATE_OLD
    // Diagnostic (test builds only): the old-generation invariant, checked
    // at every cycle start. Every outgoing reference of every object on an
    // old page must land on an old or non-heap target, unless the object is
    // carded (or pinned: a late write sets its card under the pin). An
    // old->young edge with no card is the state that lets a minor reclaim a
    // live object; catching it here names the breaking cycle instead of the
    // crash a hundred cycles later.
    gc_validate_old_pages();
#endif

    // Major-cycle decision: collect the old generation when it has grown to
    // gc_major_growth percent of its size after the last major (floored), or
    // by more than the heap has free, or on request. Old garbage is freed only
    // by a major, so growth past the free pages could be all that stands
    // between the heap and OOM. A rule on fullness alone (past half full) made
    // every cycle at 1g a full trace: 25% of its wall time (#134).
    {
        size_t old_total = gc_old_page_count;
        size_t grown     = gc_old_baseline * gc_major_growth / 100;
        size_t used = memory_count(), total = memory_total_pages();
        size_t free = used < total ? total - used : 0;
        bool squeezed = old_total > gc_old_baseline && old_total - gc_old_baseline >= free;
        gc_major_cycle = atomic_exchange_explicit(&gc_major_request, false, memory_order_relaxed)
            || (old_total >= GC_MAJOR_FLOOR && old_total >= grown)
            || squeezed;
        if (gc_major_cycle) {
            // Take the whole old generation into this cycle's rotation, to be
            // traced like any page; its prune returns each survivor to old.
            // Flags are cleared BEFORE the cycle opens and the barrier flag
            // goes up, so no mark source can observe old=true on a page that
            // is back in the rotation and skip a mark it owes. Each page is
            // restamped white (the last cycle's QUEUED: this one opens
            // below): an old page's stamp is as old as its promotion, and
            // after 2^31 cycles it could alias this cycle's BORN.
            uint32_t white = GC_STAMP_QUEUED(atomic_load_explicit(&gc_handoff_cycle,
                                                                  memory_order_relaxed));
            for (list_element_t *list = &old_pages; list != NULL;
                 list = list == &old_pages ? &carded_pages : NULL)
                for (list_element_t *node = list->next; node != list; node = node->next) {
                    gc_page_t *page = (gc_page_t*)node;
                    page->head.old = false;
                    page->head.was_old = true;
                    atomic_store_explicit(&page->head.cycle_stamp, white, memory_order_relaxed);
                }
            list_move(&pages_to_scan, &old_pages);
            list_move(&pages_to_scan, &carded_pages);
            gc_old_page_count = 0;
            gc_carded_page_count = 0;
        }
    }

    gc_cycle_survivors = 0;   // accumulated through this cycle's PRUNE stage
    gc_cycle_survivor_slots = 0;
    gc_cycle_young_kept = 0;
    mark_worklist_reset();    // already empty (drained per page); defensive
    memset(gc_occ_pages, 0, sizeof gc_occ_pages);   // page-occupancy survey accumulators
    memset(gc_occ_live,  0, sizeof gc_occ_live);
    memset(gc_occ_sparse, 0, sizeof gc_occ_sparse);
    memset(gc_occ_sparse_free, 0, sizeof gc_occ_sparse_free);
    gc_occ_large = 0;
    gc_occ_sparse_fwd = gc_occ_sparse_pin = gc_occ_sparse_oth = 0;

    // The cycle opens, all of it written, and is published before the flag
    // (THE HAND-OFF, OPENING AND CLOSING).
    gc_handoff_open_cycle();
    atomic_thread_fence(memory_order_release);
    gc_write_barrier_requested = true;
    // The flag before any thread's state is read (gc_fsa_starting): a thread
    // seen suspended resumes after it, and reads it up.
    atomic_thread_fence(memory_order_seq_cst);

    // Every thread to a safe point: to acknowledge the cycle, then for its
    // root scan (THE OPENING HANDSHAKE).
    for (struct gc_thread_info *thread = threads; thread != NULL; thread = thread->next) {
        atomic_fetch_or(&thread->alloc->safe_point_request, GC_SAFE_POINT_SCAN_ROOTS);
        thread->roots_scanned = false;
    }

    return GC_STAGE_STARTING;
}

// No scan until every thread has acknowledged the open cycle (THE OPENING
// HANDSHAKE). The caller acknowledged on its way in (gc_fsa_impl); a
// suspended thread is acknowledged here, for it. A running thread that has
// not yet reached a safe point holds the cycle here.
static NOINLINE_DEBUG enum gc_stage gc_fsa_starting() {
    uint32_t cycle = atomic_load_explicit(&gc_handoff_cycle, memory_order_relaxed);
    for (struct gc_thread_info *thread = threads; thread != NULL; thread = thread->next) {
        if (atomic_load_explicit(&thread->acked_cycle, memory_order_acquire) == cycle)
            continue;
        if (atomic_load(&thread->thread_state) == THREAD_STATE_RUNNING)
            return GC_STAGE_STARTING;
        atomic_store_explicit(&thread->acked_cycle, cycle, memory_order_relaxed);
    }
    return GC_STAGE_SCAN_ROOTS;
}






// Highest set bit ≤ slot in `bm`, or -1. The conservative scan's
// interior-pointer resolution: the containing object is the nearest object
// START at or before the addressed slot.

static NOINLINE_DEBUG void gc_fsa_scan_roots$scan_range(object_t **range_ptr, object_t **range_end) {
    // Every byte offset, not only aligned words: see gc_stack_word_at.
    for (const char *p = (const char*)range_ptr; p + sizeof(object_t*) <= (const char*)range_end; ++p) {
        object_t *object = gc_ref(gc_stack_word_at(p));
        // Conservative candidate — INTERIOR POINTERS INCLUDED. An optimising
        // C compiler may keep only a derived pointer live (a rolling
        // &obj->items[i] in a register) while the base pointer is dead; the
        // object is still reachable, so an exact-base-only scan frees live
        // objects (test_large_objects: the root array survived only as an
        // interior pointer at -O2 and was pruned). Resolution: any 8-aligned
        // address inside a live allocation — head page or a run's body pages
        // — marks the nearest object START at or before it. A stale integer
        // that happens to resolve costs over-retention, never a miss; a
        // candidate racing a page drain hits FREE markers or a dead tag and
        // is rejected, which is always correct because live pages are never
        // freed. The reprocess-queue handling that atomic_gc_object_mark_as_
        // seen does is not needed here: during SCAN_ROOTS no page has been
        // mark-swept this epoch yet.
        if (object == NULL
            || ((uintptr_t)object & (sizeof(void*) - 1)) != 0
            || (size_t)((char*)object - _memory_heap_base) >= _memory_heap_bytes)
            continue;
        gc_page_t* page = (gc_page_t*)memory_pages_alloc_head_of(object);
        if (page == NULL || page->head.tag != PAGE_MAGIC_NUMBER)
            continue;
        ptrdiff_t byte_off = (char*)object - (char*)page->slots;
        if (byte_off < 0)
            continue;   // points into the head page's header
        long slot = byte_off / GC_SLOT_SIZE;
        if (slot >= (long)SLOTS_PER_PAGE)
            slot = SLOTS_PER_PAGE - 1;   // run body page: the run head's last object covers it
        long containing = bitmap_prev_set(&page->head.objects, slot);
        if (containing < 0)
            continue;   // before the first object on the page
        if (page->head.old) continue;   // old generation: implicitly live, never pruned
        if (gc_handoff_outside(page)) continue;   // born this cycle: live
        page->head.scanner.pinned = true;
        // DIAGNOSTIC: a conservative root landing on an already-EVACUATED page.
        // Only two referent classes can keep a husk alive — a mutable object's
        // field and a stack/register reference. Ordinary heap references are
        // snapped in a single sweep, and mutable fields are now snapped too
        // (gc_snap_mutable_slot, counted by gc_prof_mut_fwd_hops), which leaves
        // this one: the collector cannot rewrite a stack slot at all, since
        // conservative scanning cannot tell a pointer from an integer. So this
        // counter is the residual class, and a husk outliving a couple of
        // cycles should be traceable to it or to a CAS that lost.
        if (UNLIKELY(gc_stats_enabled) && page->head.compacted) gc_prof_stack_held_husk++;
        if (!atomic_bitmap_fetch_set(&page->head.scanner.atomic_seen, containing))
            GC_STAT_BUMP(gc_stat_cons_seeds);   // diagnostic: conservative root seeds
        gc_handoff_first_mark(page);
    }
}

static NOINLINE_DEBUG enum gc_stage gc_fsa_scan_roots() {
    struct gc_thread_info *thread;
    enum thread_state old_state;

    if (!gc_thread_info.roots_scanned) {
        old_state = THREAD_STATE_RUNNING;
        atomic_store(&gc_thread_info.thread_state, THREAD_STATE_SUSPENDED_SCAN);
        if (!gc_thread_info.entry_captured)   // captured at the collector's entry (gc_fsa)
            gc_update_stack_address_and_registers();
        thread = &gc_thread_info;
    } else {
        old_state = THREAD_STATE_SUSPENDED;
        for (thread = threads; thread != NULL; thread = thread->next)
            if (!thread->roots_scanned && gc_change_thread_state(thread, THREAD_STATE_SUSPENDED, THREAD_STATE_SUSPENDED_SCAN))
                break;
    }

    if (thread != NULL) {
        thread->roots_scanned = true;
        // Its pages born from here on are outside this cycle (THE HAND-OFF).
        thread->scanned_cycle = atomic_load_explicit(&gc_handoff_cycle, memory_order_relaxed);
        // Greedily take this thread's bump pages into the collection pool. Objects
        // it allocates AFTER this (region reset below) land on fresh pages that
        // are taken NEXT cycle — that is the birth protection. The take must be
        // prompt — it rides on GC_SAFE_POINT and gc_page_alloc driving the FSA —
        // so this cycle's objects land after it rather than straddling onto a
        // taken page.
        gc_grey_flush(thread);   // the hybrid barrier's last pending store
        list_move(&pages_to_scan, &thread->new_pages);
        // Late writes into stamped objects since the last scan (object_pin):
        // the end of SCAN_ROOTS collects the pages they flagged. The thread is
        // held at its safe point or suspended, so its flag and the cards it
        // set before are all visible here.
        if (thread->alloc->old_writes) {
            thread->alloc->old_writes = false;
            atomic_store_explicit(&gc_cards_requested, true, memory_order_release);
        }
        thread->alloc->region_immutable.base = thread->alloc->region_mutable.base = NULL;
        thread->alloc->region_immutable.bump = thread->alloc->region_mutable.bump = NULL;
        // Scan stack and registers
        gc_fsa_scan_roots$scan_range(thread->stack_lower_ptr, thread->stack_upper_ptr);
        gc_fsa_scan_roots$scan_range((object_t**)&thread->saved_registers[0], (object_t**)&thread->saved_registers[1]);
        gc_fsa_scan_roots$scan_range((object_t**)&thread->saved_callee_regs[0],
                                     (object_t**)&thread->saved_callee_regs[ARCH_CALLEE_REGS]);
        // Thread library has some stuff
        thread->thread_roots_declaration_func(thread->thread_roots_context, atomic_gc_object_seen_by_field);
        // Release the thread state
        atomic_fetch_and(&thread->alloc->safe_point_request, ~GC_SAFE_POINT_SCAN_ROOTS);
        atomic_store(&thread->thread_state, old_state);
        thread->lag_counter = 0;
    }

    for (thread = threads; thread != NULL; thread = thread->next)
        if (!thread->roots_scanned)
            return GC_STAGE_SCAN_ROOTS;

    // The declared roots, after every stack (THE OPENING HANDSHAKE): what a
    // slot holds now, and what any store since the cycle opened overwrote,
    // which that store's barrier shaded.
    declare_roots_yafl(atomic_gc_object_seen_by_field);
    declare_roots_thread(atomic_gc_object_seen_by_field);

    // The carded old objects are roots of a minor (late writes made before
    // their writer's scan among them).
    if (!gc_major_cycle)
        gc_collect_cards();

    if (list_empty(&pages_to_scan)) {   // instrumented assert (P1 debugging)
        fprintf(stderr, "[SCAN_ROOTS EMPTY] cycle=%llu epoch=%u in_flight=%d executors=%d prune_empty=%d in_use=%zu\n",
                (unsigned long long)atomic_load(&gc_cycle_count), epoch,
                atomic_load(&gc_pages_in_flight), atomic_load(&gc_stage_executors),
                (int)list_empty(&pages_to_prune), memory_count());
        fflush(stderr);
        abort();
    }
    assert(list_empty(&pages_to_prune));

    gc_handoff_form_lists();
    return GC_STAGE_MARK_SWEEP;
}





// True when this call put the page in line for a rescan (moved it, or left
// the request with its claiming owner); false when it was there already or
// marking has ended.
static bool gc_fsa_mark_sweep$page_needs_scan(gc_page_t *page) {
    gc_pool_lock();
    // Marking only. A mark executor pumps the ring with no stage check, so it
    // can get here after the tail has retired the stage to PRUNE. The page is
    // then on pages_to_prune, and moving it back to pages_to_scan would take it
    // out of this cycle's prune: its seen/scanned/atomic_seen bitmaps never
    // reset, the next cycle's page pass (seen & ~scanned) would skip every
    // object scanned this cycle, and their children would be freed under them.
    // The tail retires the stage under this same lock, so the check is exact. A
    // request dropped here is for a mark that landed after marking ended:
    // prune's residue merge keeps that object.
    if (atomic_load_explicit(&stage, memory_order_relaxed) != GC_STAGE_MARK_SWEEP) {
        gc_pool_unlock();
        return false;
    }
    // CLAIMED page (popped by an executor, on no list): do NOT touch it — its
    // links are stale-nulled and its bitmaps are owner-exclusive. Skipping is
    // sound: the marks this requeue is signalling live in atomic_seen, and
    // the owner's end-of-page re-merge reads exactly that bitmap and requeues
    // the page itself if anything landed.
    if (page->head.list.next == NULL) {
        // Hand the request to the owner instead of dropping it: a mark that
        // landed AFTER the owner's end-of-page re-merge has no other catch
        // point (its ring entry is being consumed right here).
        bool was = atomic_exchange(&page->head.scanner.requeue_pending, true);
        gc_pool_unlock();
        return !was;
    }
    if (page->head.processed_by_epoch != epoch) {   // on the scan list already
        gc_pool_unlock();
        return false;
    }
    GC_STAT_BUMP(gc_stat_requeued);
    page->head.processed_by_epoch = 0;
    list_unlink((list_element_t*)&page->head.list);
    list_link(&pages_to_scan, (list_element_t*)&page->head.list);
    gc_pool_unlock();
    return true;
}
#ifdef YAFL_GC_RETIRE_PROBE
// tests/test_gc_late_requeue.c: a ring pump's rescan request, made by hand.
void gc_test_page_needs_scan(void *page);
void gc_test_page_needs_scan(void *page) { gc_fsa_mark_sweep$page_needs_scan((gc_page_t*)page); }
#endif

static void gc_fsa_mark_sweep$mark_object(object_t *object) {
    if (UNLIKELY(gc_stats_enabled)) gc_prof_ptrs++;
    // Mark the target object
    gc_page_t *page; ptrdiff_t slot;
    object_get_page_and_slot(object, &page, &slot);
    if (page->head.old) return;   // old generation: implicitly live in minor cycles
    // The claim's own page: set in `seen` directly, scanned depth first by
    // the drain. Not while the heap census runs, which counts an object on
    // its first mark in atomic_seen below: the owner's loop merges that and
    // scans the object on its next pass (test_heapprof_chain).
    if (page == gc_owned_page && LIKELY(!yafl_heapprof_enabled)) {
        if (!bitmap_fetch_set(&page->head.scanner.seen, slot))
            mark_worklist_push(object);
        return;
    }
    if (gc_handoff_outside(page)) return;   // born this cycle: live

    // PARALLEL-MARKING DISCIPLINE: a scanner marks remote objects through
    // atomic_seen — the same lock-free route the mutator barrier uses — never
    // the plain `seen` bitmap, which only a page's CLAIMING scanner may touch
    // (merge + diff). The merge machinery that already absorbs mutator marks
    // absorbs scanner marks identically. The racy read of `seen` first is a
    // bounded-duplicate filter, not a correctness gate: seen bits are
    // monotonic within an epoch, so a stale 1 is impossible; a stale 0 merely
    // falls through to the atomic test.
    if (bitmap_test(&page->head.scanner.seen, slot)) return;
    // Same racy pre-filter against atomic_seen: a locked fetch_or costs a
    // store-buffer drain (~20-40 cycles) even uncontended — measured at 58%
    // of mark_object's cycles at T=12 — while an already-marked object needs
    // nothing. Reading 1 is decisive at that instant: the bit is either still
    // in atomic_seen or has been drained into seen by a merge, so the object
    // is recorded either way and the setter made the worklist decision.
    // Reading a stale 0 merely falls through to the fetch_set — and the load
    // has warmed the exact line the RMW then needs.
    if (bitmap_test(&page->head.scanner.atomic_seen, slot)) return;
    bool was_set = atomic_bitmap_fetch_set(&page->head.scanner.atomic_seen, slot);
    // Heap census: exactly once per live object per cycle, on the winning
    // first-mark (docs/heap-profiling-design.md).
    if (UNLIKELY(yafl_heapprof_enabled) && !was_set)
        yafl_heapprof_census((const struct vtable *)object_get_vtable(object),
                             object_get_size(object));

    if (was_set)
        return;
    if (page->head.processed_by_epoch == epoch) {
        // Scanned already this cycle: a back-edge, for this claim's drain
        // (gc_fsa_mark_sweep$drain; every mark is made inside a claim).
        assert(gc_owned_page != NULL);
        mark_worklist_push(object);
    } else {
        gc_handoff_first_mark(page);   // white: hand it over (or it is queued already)
    }
}

// Snap a MUTABLE container's slot to the forwarding tail — by COMPARE-EXCHANGE,
// never a blind store. The blind store is what made this unsafe before: the GC
// reads P, computes the tail P', and meanwhile the mutator stores an unrelated
// Q; a plain write then reverts Q to P' and the mutator's update is lost (the
// old comment's "clobber its update with the slot's previous occupant"). A CAS
// from exactly the value this scan observed cannot do that — if anything at all
// changed the slot, it fails and the mutator's value stands. Failure needs no
// handling: the slot then holds something newer than what we traced, the husk
// simply survives to the next cycle, and the old copy stays live because we
// marked the whole chain regardless.
//
// Worth doing because an unsnapped mutable slot pins a whole evacuated page
// until someone happens to read it — measured at ~29 such children per cycle,
// the dominant class of husk holders. Cost is one atomic per FORWARDED child,
// i.e. inside a branch that is already UNLIKELY, never on the common path.
//
// Sound for the reader either way: the target is immutable (mutable objects are
// never evacuated — gc_compact_page returns early on page->head.mutable), so P
// and P' have identical field values and "either copy is fine" holds. No write
// barrier is owed: SATB wants the prior value marked, and the whole forwarding
// chain including P was marked by the walk above.
//
// RELEASE on success is load-bearing, not decoration. gc_compact_page publishes
// the forwarding word with __ATOMIC_RELEASE so that "a reader that follows this
// word must see a fully written object"; a reader arriving at P' through THIS
// store never touches that word, so this store has to carry the same edge or
// the copy's contents could be observed uninitialised. It is free where it
// matters least and correct where it matters most: on x86-64 the lock-prefixed
// exchange is already a full barrier (release compiles to identical machine
// code — verified by disassembly), while on a weakly-ordered target it is the
// difference between correct and subtly broken.
static inline void gc_snap_mutable_slot(object_t **slot, object_t *expected, object_t *tail) {
    _Atomic(object_t*) *a = (_Atomic(object_t*)*)slot;
    object_t *want = expected;
    atomic_compare_exchange_strong_explicit(a, &want, tail,
                                            memory_order_release, memory_order_relaxed);
}

// Mark a gathered batch of children: the mark + forwarding walk shared by
// the fixed-field scan and the fused array-payload scan below. The batch
// carries the child VALUE the gather loaded, not a re-read of the slot: the
// gather already proved that value on-heap (so no per-entry range test is
// owed here — a forward target is always on-heap too), and a mutable
// container's slot may be rewritten by the mutator between gather and flush,
// where a re-read could observe NULL. Marking the gathered value is the same
// SATB obligation either way.
static void gc_fsa_mark_sweep$scan_flush(object_t ***batch_slot, object_t **batch_obj,
                                         unsigned count, bool fixup) {
    for (unsigned i = 0; i < count; ++i) {
        object_t **ptr_ptr = batch_slot[i];
        object_t *object = batch_obj[i];
        object_t *loaded = object;   // what the gather saw; the CAS's expected value

        for (;;) {
            gc_fsa_mark_sweep$mark_object(object);

            // Apply any forwarding pointer if found
            vtable_t *vt = object->vtable;
            if (LIKELY(!vtable_is_forward(vt)))
                break;

            object = (object_t*)vt;
            if (UNLIKELY(gc_stats_enabled) && !fixup) gc_prof_mut_fwd_hops++;
            if (fixup) *ptr_ptr = object;
        }
        if (!fixup && object != loaded)
            gc_snap_mutable_slot(ptr_ptr, loaded, object);
    }
}

// `fixup` controls whether a relocated child's field is snapped to the
// forwarding target. For an IMMUTABLE container the GC owns the field and snaps
// it (true). For a MUTABLE container the mutator may be writing the same slot in
// parallel (async state objects rewrite their coalesced array slots as they
// run); a blind fixup write there races the mutator and can clobber its update
// with the slot's previous occupant, so `fixup` stays false for them. They are
// still snapped — by compare-exchange, which cannot lose a racing write — in
// gc_snap_mutable_slot above; the walk marks the whole forward chain either way,
// so the original stays live if the CAS loses.
static void gc_fsa_mark_sweep$scan_elements(object_t **base_ptr, ptr_mask_t pointer_locations, bool fixup) {
    // Single-pointer fast path — list nodes and other one-child shapes
    // dominate chain-heavy heaps; skip the batch machinery for them.
    if ((pointer_locations & (pointer_locations - 1)) == 0) {
        unsigned index = (unsigned)__builtin_ctzll(pointer_locations);
        object_t **ptr_ptr = &base_ptr[index];
        object_t *object = gc_ref(*ptr_ptr);   // a task never forwards: no snap
        object_t *loaded = object;   // the CAS's expected value, see scan_flush
        // One range test on entry; forward targets are always on-heap, so
        // the hop loop needs no re-test.
        if (gc_object_is_on_heap_fast(object)) {
            __builtin_prefetch(object, 0);
            for (;;) {
                gc_fsa_mark_sweep$mark_object(object);
                vtable_t *vt = object->vtable;
                if (LIKELY(!vtable_is_forward(vt)))
                    break;
                object = (object_t*)vt;
                if (UNLIKELY(gc_stats_enabled) && !fixup) gc_prof_mut_fwd_hops++;
                if (fixup) *ptr_ptr = object;
            }
            if (!fixup && object != loaded)
                gc_snap_mutable_slot(ptr_ptr, loaded, object);
        }
        return;
    }
    // Two passes: first gather the heap children and prefetch their page
    // headers (where the mark bitmaps live), then mark them. The gather pass
    // issues all the independent loads up front so the header misses overlap
    // instead of serialising one per child.
    object_t **batch_slot[64];
    object_t  *batch_obj[64];
    unsigned   count = 0;
    for (ptr_mask_t m = pointer_locations; m; m &= m - 1) {
        unsigned index = __builtin_ctzll(m);
        object_t *object = gc_ref(base_ptr[index]);
        if (gc_object_is_on_heap_fast(object)) {
            __builtin_prefetch(&((gc_page_t*)((uintptr_t)object &~ (uintptr_t)(GC_PAGE_SIZE-1)))->head.scanner, 1);
            __builtin_prefetch(object, 0);   // child body (vtable + first fields) —
                                             // the LIFO pops it next; start the line now
            batch_slot[count] = &base_ptr[index];
            batch_obj[count]  = object;
            ++count;
        }
    }

    gc_fsa_mark_sweep$scan_flush(batch_slot, batch_obj, count, fixup);
}

// poison-mode dangle check: gc_debug.c

static void gc_fsa_mark_sweep$scan_object(object_t *object) {
    gc_thread_info.traced++;
    if (UNLIKELY(gc_stats_enabled)) gc_prof_objs++;
    if (UNLIKELY(gc_poison_enabled))
        gc_dbg_dangle_check(object);
    // Find the real vtable pointer (forwarding-aware; targets get marked too:
    // a mutator may have read any hop's address before we got here, so every
    // hop must survive this cycle).
    vtable_t *vt = object->vtable;
    if (UNLIKELY(vtable_is_forward(vt))) {
        object_t *tail = object;
        do {
            tail = (object_t*)vt;
            gc_fsa_mark_sweep$mark_object(tail);
            vt = tail->vtable;
        } while (vtable_is_forward(vt));
        // Path-compress: point every walked stub straight at the tail. Heap
        // FIELDS are already snapped to the tail as the trace rewrites them,
        // but the stubs' own forward words were not — and a head stub kept
        // alive by an unrewritable reference (a conservative stack slot)
        // re-marks every intermediate hop each cycle, so a chain could grow
        // a hop per compaction of its current tail, forever. Compressed,
        // the bypassed intermediates stop being marked and die naturally.
        // A racing mutator walk sees either the old word (further down the
        // same chain) or the tail — both valid, same as compaction's own
        // store of the forward word.
        for (object_t *hop = object; hop != tail; ) {
            object_t *next = (object_t*)hop->vtable;
            hop->vtable = (vtable_t*)tail;
            hop = next;
        }
    }
    // A PINNED object (a ListBuilder tail mid-construction) carries the pin
    // bit in its vtable word; every field read off a tagged vtable is
    // misaligned garbage — the scan would walk a nonsense pointer mask and
    // silently mark NONE of the object's real children (observed: a pinned
    // ChainLink's payload freed while the link lived). Strip it before use.
    // Pinned objects are never forwarders (compaction skips them), so this
    // cannot mask a forward word.
    vt = vtable_untag(vt);

    // A mutable container's pointer slots may be written by the mutator in
    // parallel with this scan, so the GC must not snap them to forwarding
    // targets (it would race / clobber the mutator's store). Mark through but
    // don't rewrite. `vt` is the resolved (forwarding-followed) vtable and
    // carries the same mutability bit object_create used to place the object on
    // a mutable page, so it is authoritative without a separate page lookup.
    // A PINNED object is mutable in the same sense — a ListBuilder tail whose
    // `next` the mutator may write in parallel — so its fields must not be
    // snapped either (pinned objects are never forwarded themselves, so the
    // raw vtable word test is safe here).
    bool fixup = !vt->is_mutable && !vtable_is_pinned(object->vtable);

    // Scan references. Windowed map: scan_elements takes a base + one mask
    // word, so each 64-slot window is one call (window 0 stays the inline
    // word — the overwhelmingly common single-window case is unchanged).
    if (vt->object_pointer_locations) {
        gc_fsa_mark_sweep$scan_elements((object_t**)object, vt->object_pointer_locations, fixup);
    }
    if (UNLIKELY(vt->object_pointer_masks != NULL)) {
        for (unsigned w = 1; w < vt->object_pointer_mask_words; w++) {
            if (vt->object_pointer_masks[w])
                gc_fsa_mark_sweep$scan_elements((object_t**)object + (size_t)w * 64,
                                                vt->object_pointer_masks[w], fixup);
        }
    }

    if (vt->array_el_pointer_locations) {
        uint32_t len = *(uint32_t*)&((char*)object)[vt->array_len_offset];
        char*  array = ((char*)object) + vt->object_size;
        const ptr_mask_t am     = vt->array_el_pointer_locations;
        const uint32_t   stride = vt->array_el_size;
        // Fused element walk (experiment): children are gathered into the
        // batch ACROSS elements, so the page-header prefetches of one
        // element's children overlap the gather of the next — the
        // per-element scan_elements call could only overlap within one
        // element's mask. Flush order equals the old per-element order.
        object_t **batch_slot[64];
        object_t  *batch_obj[64];
        unsigned   count = 0;
        for (; len-- > 0; array += stride) {
            // Stride prefetch: the parent's own element lines past the first
            // 64B are cold (the body prefetch warmed line 0 only) — start
            // the line two elements ahead while gathering this one.
            __builtin_prefetch(array + 2u * stride, 0);
            for (ptr_mask_t m = am; m; m &= m - 1) {
                object_t **pp = &((object_t**)array)[__builtin_ctzll(m)];
                object_t *child = gc_ref(*pp);
                if (gc_object_is_on_heap_fast(child)) {
                    __builtin_prefetch(&((gc_page_t*)((uintptr_t)child &~ (uintptr_t)(GC_PAGE_SIZE-1)))->head.scanner, 1);
                    __builtin_prefetch(child, 0);
                    batch_slot[count] = pp;
                    batch_obj[count]  = child;
                    ++count;
                    if (count == 64) {
                        gc_fsa_mark_sweep$scan_flush(batch_slot, batch_obj, count, fixup);
                        count = 0;
                    }
                }
            }
        }
        if (count)
            gc_fsa_mark_sweep$scan_flush(batch_slot, batch_obj, count, fixup);
    }
}

static NOINLINE_DEBUG bool gc_fsa_mark_sweep$scan_page(gc_page_t *page) {
    mask_bits_t did_some = 0;
    for (unsigned index = 0; index < sizeof(bitmap_t)/sizeof(mask_bits_t); ++index) {
        // Only OBJECTS are scanned: a seen bit means something only on a slot
        // that holds one, and the mask keeps a stray bit from ever leading
        // the marker into a dead slot.
        mask_bits_t seen_bits = page->head.scanner.seen.a[index] & page->head.objects.a[index];
        _Atomic(mask_bits_t) *scanned = (_Atomic(mask_bits_t)*)&page->head.scanner.scanned.a[index];
        mask_bits_t scan_bits = seen_bits &~ atomic_load_explicit(scanned, memory_order_relaxed);
        // Claim the scans by fetch-or: a back-edge drain on another executor
        // may claim an object's scan on this page (it sets its `scanned` bit
        // first). Its claim is a plain store, so a race can scan an object
        // twice, never not at all (gc_fsa_mark_sweep$drain).
        if (scan_bits)
            scan_bits &= ~atomic_fetch_or_explicit(scanned, scan_bits, memory_order_relaxed);
        did_some |= scan_bits;

        unsigned offset = index * GC_MASK_SIZE;
        while (scan_bits) {
            unsigned slot = __builtin_ctzll(scan_bits);
            scan_bits &= scan_bits - 1; // Clears the lowest bit with value 1
            gc_fsa_mark_sweep$scan_object((object_t*)&page->slots[slot + offset]);
        }
    }
    return did_some != 0;
}

// Scan, depth first, what this claim marked on the page it owns, and — up to
// GC_BACKEDGE_BUDGET per claimed page — the objects it marked on pages already
// scanned this cycle (back-edges). Each scan sets the object's `scanned` bit,
// so a page pass does not scan it again. A plain load and store, not a locked
// fetch-set (0.85% of a 6G self-compile): a racing claim can only make one
// object scan twice, and a scan is idempotent (mark_object skips children
// already seen). A back-edge past the budget is not scanned here: its page
// goes back on the list, with a page owed, and the next claim of that page
// scans it (its `scanned` bit is still clear).
//
// SCAN IMMEDIATELY ON POP — do not batch. It is tempting to accumulate a burst
// of back-edges and group it by address before scanning, since they DO
// cluster (measured: ~15 per page). Both shapes were built and measured, and
// both are worse: a 64-object burst costs +6% mark on its own, and sorting
// the burst by address costs +16%. This pop is the CONSUMER END OF A PREFETCH
// PIPELINE — scan_elements' gather issued a prefetch for each child's body and
// then marked it, so the object the LIFO hands back next is the one whose line
// was most recently requested.
static thread_local size_t gc_backedge_budget_left = 0;
static void gc_fsa_mark_sweep$drain(gc_page_t *page) {
    for (object_t *o; (o = mark_worklist_pop()) != NULL; ) {
        gc_page_t *pg = (gc_page_t*)((uintptr_t)o & ~(uintptr_t)(GC_PAGE_SIZE - 1));
        unsigned slot = (unsigned)((slot_t*)o - pg->slots);
        if (pg != page) {
            if (gc_backedge_budget_left == 0) {
                // Past the budget: the page goes back on the list once, with
                // a page owed; its next claim scans this object (its
                // `scanned` bit is still clear). The reads skip the lock for
                // the page's other back-edges; page_needs_scan decides.
                if (atomic_load_explicit(&pg->head.processed_by_epoch, memory_order_relaxed) == epoch
                        && !atomic_load_explicit(&pg->head.scanner.requeue_pending, memory_order_relaxed)
                        && gc_fsa_mark_sweep$page_needs_scan(pg))
                    atomic_fetch_add_explicit(&gc_scan_clock, 1, memory_order_relaxed);
                continue;
            }
            gc_backedge_budget_left -= 1;
        }
        _Atomic(mask_bits_t) *word = (_Atomic(mask_bits_t)*)&pg->head.scanner.scanned.a[slot / GC_MASK_SIZE];
        mask_bits_t bit = (mask_bits_t)1 << (slot % GC_MASK_SIZE), w = atomic_load_explicit(word, memory_order_relaxed);
        if (w & bit)
            continue;
        atomic_store_explicit(word, w | bit, memory_order_relaxed);
        if (UNLIKELY(gc_stats_enabled)) gc_prof_drained++;
        gc_fsa_mark_sweep$scan_object(o);
    }
}

// Multi-consumer reprocess-ring pump. Head is claimed by CAS (an
// unconditional fetch_add could pass `tail` when two pumpers race one entry,
// leaving the loser spinning on an empty slot forever).
static void gc_fsa_mark_sweep$pump_ring(void) {
    for (;;) {
        size_t head = atomic_load(&reprocess_page_head);
        if (head >= atomic_load(&reprocess_page_tail))
            break;
        // The entry is IN FLIGHT from before it leaves the ring until its
        // requeue (or deferral to the claiming owner) lands — the transition
        // tail must not declare the stage done while an entry is between the
        // ring and the lists. Counted BEFORE the claim: counted after it, a
        // tail checking in between saw an empty ring and nothing in flight,
        // retired the stage, and the requeue was then dropped (page_needs_scan
        // does nothing once marking ends) — the mutator's mark kept by prune's
        // residue merge but never scanned, its children freed under it.
        atomic_fetch_add_explicit(&gc_pages_in_flight, 1, memory_order_seq_cst);
        if (!atomic_compare_exchange_weak(&reprocess_page_head, &head, head + 1)) {
            atomic_fetch_sub_explicit(&gc_pages_in_flight, 1, memory_order_seq_cst);
            continue;
        }
#if defined(YAFL_GC_PUMP_PROBE) || defined(YAFL_GC_RESET_PROBE) || defined(YAFL_GC_LAP_PROBE)
        // Test-only hook (tests/test_gc_pump_window.c, test_gc_reset_window.c):
        // an entry is between the ring and the lists, where another executor
        // may run the tail.
        { extern void gc_test_pump_probe(void); gc_test_pump_probe(); }
#endif
        gc_page_t *page;
        do {page = atomic_exchange(&reprocess_page_list[head % REPROCESS_PAGE_COUNT], NULL);
        } while (page == NULL);
        GC_STAT_BUMP(gc_stat_rq_repro);
        gc_fsa_mark_sweep$page_needs_scan(page);
        atomic_fetch_sub_explicit(&gc_pages_in_flight, 1, memory_order_seq_cst);
    }
}

// Is any marking still outstanding? Under the pool lock. Work moves forward
// through five places — a mutator's push in progress (ring_writing), the ring,
// in flight, the hand-off stack, the scan list — and each is entered before the
// previous is left. So they are read in that order: work that moves on between
// two reads is then seen in the later place. Read backwards, it can move from a
// place not yet read into one already read, and be missed at both. (A claim
// takes a page from the scan list into flight, and a publish puts it back or
// retires it, under the pool lock this holds: neither moves while it reads.)
static bool gc_ring_writer_active(void) {
    if (atomic_load(&gc_ring_writers) != 0) return true;
    for (struct gc_thread_info *t = atomic_load(&threads); t != NULL; t = t->next)
        if (atomic_load(&t->ring_writing) != 0) return true;
    return false;
}
static bool gc_mark_work_outstanding(void) {
    if (gc_ring_writer_active()) return true;
    if (atomic_load(&reprocess_page_head) != atomic_load(&reprocess_page_tail)) return true;
    if (atomic_load(&gc_pages_in_flight) != 0) return true;
    if (atomic_load(&handoff_pending) != NULL) return true;
    return !list_empty(&pages_to_scan);
}

// One claimed page, scanned to completion: its marks, the in-page chains they
// lead to, and back-edges within the budget (gc_fsa_mark_sweep$drain). True
// when marks landed during it, or a requeue was deferred to it: the page goes
// back on the scan list rather than to prune.
static bool gc_fsa_mark_sweep$scan_claimed(gc_page_t *page, uint64_t *t0) {
    GC_STAT_BUMP(gc_stat_pages_popped);
    if (page->head.processed_by_epoch == epoch) {   // instrumented assert
        fprintf(stderr, "[DOUBLE-CLAIM] page=%p epoch=%u links=%p/%p pending=%d cycle=%llu\n",
                (void*)page, epoch, (void*)page->head.list.next, (void*)page->head.list.prev,
                (int)atomic_load(&page->head.scanner.requeue_pending),
                (unsigned long long)atomic_load(&gc_cycle_count));
        fflush(stderr);
        abort();
    }

    GC_PROF_LAP(gc_prof_t_merge, *t0);
    // ENTER on "the merged target has any bits" — a REQUEUED page arrives
    // with its late marks already folded into `seen` (end-of-page re-merge)
    // and an empty atomic source, and its diff must still run. REPEAT on
    // "the merge added NEW bits" — the only loop-safe condition (target
    // bits are monotonic and bounded; looping on target-nonempty spins
    // forever, and on source-nonempty for as long as mutators re-mark).
    gc_owned_page = page;
    gc_backedge_budget_left = GC_BACKEDGE_BUDGET;
    if (bitmap_or_test_reset_all(&page->head.scanner.seen, &page->head.scanner.atomic_seen)) {
        do {
            while (gc_fsa_mark_sweep$scan_page(page)) {
                if (UNLIKELY(gc_stats_enabled)) gc_prof_passes++;
                gc_fsa_mark_sweep$drain(page);
            }
        } while (bitmap_or_test_new_reset_all(&page->head.scanner.seen, &page->head.scanner.atomic_seen));
    }
    gc_owned_page = NULL;

    page->head.processed_by_epoch = epoch;
    // A store then loads, against markers that do the mirror image (set
    // the atomic_seen bit, then read processed_by_epoch): each side must
    // see the other's store, or a mark that lands now is pushed by
    // neither — kept live by prune's residue merge but never scanned, its
    // children freed under it. The markers' side is ordered (a seq_cst
    // RMW, then a seq_cst load); this one is a seq_cst store followed by
    // the re-merge's RELAXED loads, which aarch64 may satisfy before the
    // store is visible (x86's xchg store is a full barrier already). Once
    // per page.
    atomic_thread_fence(memory_order_seq_cst);
    GC_PROF_LAP(gc_prof_t_pages, *t0);

    // Catch mutator marks that landed in atomic_seen during this page's
    // own processing — chiefly the window between the merge above and
    // processed_by_epoch being set, where the barrier saw a mismatch and
    // did NOT self-enqueue on the reprocess ring (this is their only catch
    // point); marks after epoch was set are also caught here, redundantly
    // with the ring. Re-queue the page so the merged bits get scanned.
    bool late_bits = bitmap_or_test_source_reset_all(&page->head.scanner.seen, &page->head.scanner.atomic_seen);
    bool deferred  = atomic_exchange(&page->head.scanner.requeue_pending, false);
    return late_bits || deferred;
}

// The PARALLEL BODY of the mark stage: any number of executors run this
// concurrently. Page claims and links go through the pool lock; everything
// inside a claimed page is owner-exclusive. Returns true when the scan list
// looks empty — a HINT to attempt the (exclusive) transition, never a verdict.
static NOINLINE_DEBUG bool gc_fsa_mark_sweep_body() {
    GC_STAT_BUMP(gc_stat_mark_steps);
    // Allowance = how far REAL scanning lags the target (the scan clock:
    // each allocated page at the scan rate in force when it was allocated,
    // gc_scan_rate). A big object's span-counted scan runs pages_scanned
    // AHEAD of the target and later calls fall through here with the
    // floor only. The floor of 1 is liveness, not pacing: manual-mode
    // stepped tests and end-of-allocation drains must still progress.
    const uint64_t _target = atomic_load_explicit(&gc_scan_clock, memory_order_relaxed);
    const unsigned _rate = gc_scan_rate();
    const uint64_t _done = atomic_load_explicit(&gc_pages_scanned, memory_order_relaxed);
    uint64_t _lag = _target > _done ? _target - _done : 0;
    const uint64_t _cap = (uint64_t)_rate * GC_PACE_CREDIT_MAX;
    if (_lag > _cap) _lag = _cap;
    // Floor = one CREDIT's worth (the current rate's pages), matching the old
    // claim-pool floor exactly: under heap-full synchronous driving the
    // clock freezes while REQUEUED pages (mutator re-marks) refill the
    // queue — work the clock never funded — and a 1-page floor drains it
    // too slowly to outrun the allocator stall (test_gc_pressure OOM).
    const unsigned step_pages = _lag > 0 ? (unsigned)_lag : _rate;
    uint64_t _t0 = gc_stats_enabled ? gc_tsc() : 0;

    // Move re-process pages back on to the scan list
    gc_fsa_mark_sweep$pump_ring();

    // BATCHED claims/publication, same shape as prune (see the comment
    // there): one hold publishes the batch in hand — its requeues and
    // completions — and claims the next, up to MARK_CLAIM_BATCH pages. The
    // last hold publishes only, and reads whether the scan list looks empty.
    enum { MARK_CLAIM_BATCH = 8 };
    gc_page_t *batch[MARK_CLAIM_BATCH];
    bool requeue_now[MARK_CLAIM_BATCH];   // per page: back to pages_to_scan
    unsigned n = 0;                       // pages in hand, claimed and processed
    unsigned count = 0;
    bool maybe_done;
    for (;;) {
        unsigned want = count < step_pages ? step_pages - count : 0;
        if (want > MARK_CLAIM_BATCH) want = MARK_CLAIM_BATCH;
        gc_pool_lock();
        // Publish. Every page stays UNLINKED until here — claimed, on no
        // list — so a concurrent requeue (page_needs_scan, pool-locked) sees
        // NULL links and defers to the owner through requeue_pending, which
        // is consumed here under the same lock. No executor-local list: a
        // requeue would take a page linked on one for a page on a global list
        // and unlink it while the executor was still appending to it.
        for (unsigned bi = 0; bi < n; ++bi) {
            gc_page_t *page = batch[bi];
            if (requeue_now[bi] || atomic_exchange(&page->head.scanner.requeue_pending, false)) {
                GC_STAT_BUMP(gc_stat_rq_drain);
                GC_STAT_BUMP(gc_stat_requeued);
                page->head.processed_by_epoch = 0;
                list_link(&pages_to_scan, (list_element_t*)&page->head.list);
            } else {
                list_link(&pages_to_prune, (list_element_t*)&page->head.list);
            }
        }
        int in_flight = -(int)n;   // released only with publication (see prune)
        n = 0;
        // Stage-guarded claim: the pool lock serialises this against the
        // transition tail's verify-and-store, so a pop can never race the
        // stage forward and claim a NEXT-cycle page, and the in_flight
        // increment is visible to any tail that observes the pop.
        if (want != 0 && atomic_load_explicit(&stage, memory_order_acquire) == GC_STAGE_MARK_SWEEP) {
            gc_handoff_take_locked();
            while (n < want) {
                gc_page_t *p = (gc_page_t*)list_pop(&pages_to_scan);
                if (p == NULL) break;
                // Fresh-claim flag clear INSIDE the lock: outside it, a pump's
                // concurrent deferral (also pool-locked) could land between
                // the pop and the clear and be silently clobbered.
                atomic_store(&p->head.scanner.requeue_pending, false);
                batch[n++] = p;
            }
        }
        in_flight += (int)n;
        if (in_flight != 0)
            atomic_fetch_add_explicit(&gc_pages_in_flight, in_flight, memory_order_acq_rel);
        maybe_done = n == 0 && list_empty(&pages_to_scan)
                  && atomic_load_explicit(&handoff_pending, memory_order_acquire) == NULL;
        gc_pool_unlock();
        if (n == 0) break;
        count += n;
        for (unsigned bi = 0; bi < n; ++bi) {
            // PACE ACCOUNTING for multi-page objects: this ONE pop scans the
            // object's whole extent (the trailing-array walk crosses every
            // page of the allocation), so charge the full span against the
            // step budget — the "scan N pages per allocation" promise is kept
            // in PAGES, not pops. Without this an Array spanning 30 pages
            // costs one pop's credit while doing 30 pages of work: the call
            // quantum blows up by the span and the whole cycle cadence
            // mis-paces (observed as a 16x cycle collapse and +53% mark time
            // on the array-backed self-compile). The head page's `pages`
            // field is 1 for ordinary pages, so this is a no-op off the
            // multi-page path.
            if (batch[bi]->head.pages > 1)
                count += batch[bi]->head.pages - 1;
            requeue_now[bi] = gc_fsa_mark_sweep$scan_claimed(batch[bi], &_t0);
        }
#ifdef YAFL_GC_PUBLISH_PROBE
        // Test-only hook (tests/test_gc_claim_epoch.c): the batch is scanned
        // and stamped, and not yet published.
        { extern void gc_test_publish_probe(void); gc_test_publish_probe(); }
#endif
    }

    // Publish REAL pages scanned (spans included): this is what the
    // allowance above nets against the target, so a big object's surplus
    // survives this call and eases the following ones.
    if (count > 0)
        atomic_fetch_add_explicit(&gc_pages_scanned, count, memory_order_relaxed);

    // And the objects on them: what this cycle costs (gc_goal_percent_for).
    if (gc_thread_info.traced != 0) {
        atomic_fetch_add_explicit(&gc_cycle_traced, gc_thread_info.traced, memory_order_relaxed);
        gc_thread_info.traced = 0;
    }

    // maybe_done: the worklist is always empty here — it is drained per page
    // — so only the scan list governs whether a transition is worthwhile.
    return maybe_done;
}

// The EXCLUSIVE transition tail of the mark stage: runs under fsa_lock, so no
// other TAIL runs beside it, re-verifies completion, and either requeues work
// (overflow re-scan) or retires the stage. Exclusive among tails only: nothing
// waits for gc_stage_executors to drain, so body executors (pumping the ring,
// claiming pages) and mutators' barriers (pushing on the ring) run on beside
// it. Every decision here rests on the pool lock and the in-flight counts,
// never on being alone — see the overflow branch (issue #132).
static NOINLINE_DEBUG void gc_fsa_mark_sweep_tail() {
#if defined(YAFL_GC_PUMP_PROBE) || defined(YAFL_GC_WRITER_PROBE) || defined(YAFL_GC_RESET_PROBE) || defined(YAFL_GC_LAP_PROBE)
    { extern void gc_test_tail_probe(void); gc_test_tail_probe(); }
#endif
    // Late ring entries (and any page they requeue) keep the stage alive.
    gc_fsa_mark_sweep$pump_ring();
    // The decisive check-and-store happens WITH THE POOL LOCK HELD: any
    // executor mid-claim either finished (visible in_flight/list state) or
    // will re-check the stage under this same lock and back off. A non-zero
    // in-flight count means a page (or a pumped ring entry) is still being
    // worked; try again on a later step.
    gc_pool_lock();
    gc_handoff_take_locked();
    bool busy = gc_mark_work_outstanding();
    gc_pool_unlock();
    if (busy)
        return;

    // The reprocess ring overflowed at some point: barrier marks were dropped
    // on the floor, so re-queue every page processed this cycle for a
    // conservative re-scan (the ring carries processed pages only).
    // This is expensive but safe — and the adaptive pacing (GC work scales
    // with live heap) guarantees the re-scan completes faster than the
    // mutator can re-trigger the overflow, so it cannot livelock.
    bool rp_flag = atomic_exchange(&reprocess_overflow_flag, false);
    if (rp_flag) {
        GC_STAT_BUMP(gc_stat_overflows);
#ifdef YAFL_GC_RESET_PROBE
        // Test-only hook (tests/test_gc_reset_window.c): the overflow re-scan
        // has been decided, its emptiness check made and the pool lock let go,
        // where a mutator may push and another executor claim the entry.
        { extern void gc_test_reset_probe(void); gc_test_reset_probe(); }
#endif
        // The ring is NOT reset here. The emptiness check above was made
        // under the pool lock, but mutators' barriers and other executors'
        // pumps run on after it, lock-free: a push can reserve an index and
        // fill its slot, and a pump claim that index (counting itself in
        // flight), at any moment. Clearing the slots and rewinding head and
        // tail could empty a slot after its pump claimed it, and the pump
        // would spin on it forever, in flight, so marking never retired —
        // every allocator then stalled in the reserve gate with the heap
        // full (issue #132, test_gc_reset_window). Nor does the ring need it:
        // head and tail are monotonic and slots are addressed modulo the
        // ring, so the ring is simply empty, and entries pushed from here on
        // are delivered as usual (page_needs_scan, during the re-scan).
        //
        // The check is made again, in the same pool-locked breath as the
        // bump (issue #148). Between the first check and here, a barrier can
        // hand a page over and an executor claim it; a claimed page is on no
        // list, so the move below would miss it, and its claim would stamp it
        // with the epoch the bump ends and publish it to pages_to_prune. A
        // later mark there finds processed_by_epoch != epoch, takes the page
        // for one on the scan list, and neither pushes nor scans it: the
        // object is kept by prune's residue merge, its children freed under
        // it. With nothing outstanding under this lock, every page processed
        // so far is on pages_to_prune. Otherwise the flag goes back, and a
        // later tail runs the re-scan (only a tail clears it, and tails run
        // one at a time).
        gc_pool_lock();
        gc_handoff_take_locked();
        if (gc_mark_work_outstanding()) {
            atomic_store(&reprocess_overflow_flag, true);
            gc_pool_unlock();
            return;
        }
        // Epoch bumps BEFORE the pages become poppable: a concurrent body's
        // claim (serialised by this same lock) must never see a freshly
        // re-queued page still carrying processed_by_epoch == epoch.
        epoch = epoch==UINT32_MAX ? 1 : epoch+1;
        list_move(&pages_to_scan, &pages_to_prune);
        gc_pool_unlock();
        return;   // stage stays MARK_SWEEP for the re-scan
    }
#ifdef YAFL_GC_OVERFLOW_PROBE
    // Test-only hook (tests/test_gc_overflow_window.c): the flag is read and
    // the final check not yet made, where a mutator's push can overflow.
    { extern void gc_test_overflow_probe(void); gc_test_overflow_probe(); }
#endif

    // All done — verify emptiness and retire the stage in ONE pool-locked
    // breath, so no claim can slip between the verdict and the store. (A
    // mutator barrier that loaded `requested==true` before the store below
    // can still land one late ring entry; it is dropped at the next cycle's
    // ring reset and the object's liveness is covered by prune's residue
    // merge. Pre-existing window, unchanged shape.) The overflow flag is read
    // again, after the writer count: a push dropped since the read above, its
    // ring entries drained since, leaves only the flag behind. Its writer set
    // the flag inside the window, so with the count read as zero the flag is
    // seen; the next attempt answers it with the re-scan.
    gc_pool_lock();
    if (!gc_mark_work_outstanding() && !atomic_load(&reprocess_overflow_flag)) {
#ifdef YAFL_GC_HANDOFF_PROBE
        // Test-only hook (tests/test_gc_late_handoff.c): the final check has
        // found nothing, and marking is still open to a mutator's barrier.
        { extern void gc_test_handoff_probe(void); gc_test_handoff_probe(); }
#endif
        // Close marking (THE HAND-OFF, OPENING AND CLOSING): the flag down,
        // then every barrier still inside its window out of it — before the
        // stage moves on, so no mark lands on a page prune has reset. A page
        // one of them handed over is dropped: the mark only repeated one
        // that marking made.
        gc_write_barrier_requested = false;
        atomic_store_explicit(&gc_handoff_open, false, memory_order_seq_cst);
        while (gc_ring_writer_active())
            cpu_relax();
        atomic_store_explicit(&handoff_pending, NULL, memory_order_relaxed);
        list_move(&pages_to_prune, &pages_white);   // never marked: all dead
        atomic_store_explicit(&stage, GC_STAGE_PRUNE, memory_order_release);
    }
    gc_pool_unlock();
#ifdef YAFL_GC_RETIRE_PROBE
    // Test-only hook (tests/test_gc_late_requeue.c), compiled into that target
    // alone: called once marking has retired, where a mark executor still
    // pumping the reprocess ring can ask for a page to be rescanned.
    if (atomic_load(&stage) == GC_STAGE_PRUNE) {
        extern void gc_test_retire_probe(void);
        gc_test_retire_probe();
    }
#endif
}
#if defined(YAFL_GC_PUMP_PROBE) || defined(YAFL_GC_OVERFLOW_PROBE) || defined(YAFL_GC_WRITER_PROBE) || defined(YAFL_GC_RESET_PROBE) || defined(YAFL_GC_LAP_PROBE) || defined(YAFL_GC_HANDOFF_PROBE)
// tests/test_gc_pump_window.c, test_gc_overflow_window.c, test_gc_writer_window.c,
// test_gc_late_handoff.c: a mutator's
// mark, a second executor's tail, other executors' marking, and the state the
// probes wait for, by hand.
void gc_test_drain_marking(void);
void gc_test_drain_marking(void) {   // pump and scan until nothing is outstanding
    for (;;) {
        gc_fsa_mark_sweep$pump_ring();
        while (!gc_fsa_mark_sweep_body()) {}
        gc_pool_lock();
        bool busy = gc_mark_work_outstanding();
        gc_pool_unlock();
        if (!busy) return;
    }
}
void gc_test_mutator_mark(object_t *object);
void gc_test_mutator_mark(object_t *object) { atomic_gc_object_mark_as_seen(object); }
void gc_test_mutator_mark_unfiltered(object_t *object);
void gc_test_mutator_mark_unfiltered(object_t *object) {   // a barrier whose filter ran a cycle ago
    gc_page_t* page; ptrdiff_t slot;
    object_get_page_and_slot(object, &page, &slot);
    atomic_gc_object_mark_as_seen$counted(page, slot);
}
void gc_test_mark_tail(void);
void gc_test_mark_tail(void) { gc_fsa_mark_sweep_tail(); }
void gc_test_pump_ring(void);
void gc_test_pump_ring(void) { gc_fsa_mark_sweep$pump_ring(); }   // one executor's pump, alone
bool gc_test_object_seen(object_t *object);
bool gc_test_object_seen(object_t *object) {
    gc_page_t* page; ptrdiff_t slot;
    object_get_page_and_slot(object, &page, &slot);
    return bitmap_test(&page->head.scanner.seen, slot) || bitmap_test(&page->head.scanner.atomic_seen, slot);
}
bool gc_test_page_done(void *page);
bool gc_test_page_done(void *page) {   // processed this epoch, and nothing left to scan
    gc_pool_lock();
    bool done = ((gc_page_t*)page)->head.processed_by_epoch == epoch && list_empty(&pages_to_scan)
             && atomic_load(&handoff_pending) == NULL;
    gc_pool_unlock();
    return done;
}
#endif




// Does `object` hold anything young? A reference is old enough if it points
// within this page (promoted together) or to an old page, or to one a major
// has in its rotation (was_old): its prune returns it to old. Anything else —
// a young page, a compacted page's forwarder, a mutable object, which never
// promotes — means the object, if old, needs its card.
static bool gc_object_refs_are_old(gc_page_t *page, object_t *object, vtable_t *vt) {
    GC_FOR_EACH_PTR_WINDOW(vt, object, m, slots)
    while (m) {
        unsigned i = __builtin_ctzll(m); m &= m-1;
        object_t *child = gc_ref(slots[i]);
        if (!gc_object_is_on_heap_fast(child)) continue;
        gc_page_t *cp = (gc_page_t*)((uintptr_t)child &~ (uintptr_t)(GC_PAGE_SIZE-1));
        if (cp != page && !cp->head.old && !cp->head.was_old) return false;
    }
    if (vt->array_el_pointer_locations) {
        uint32_t len = *(uint32_t*)&((char*)object)[vt->array_len_offset];
        char*  array = ((char*)object) + vt->object_size;
        for (; len-- > 0; array += vt->array_el_size) {
            ptr_mask_t am = vt->array_el_pointer_locations;
            while (am) {
                unsigned i = __builtin_ctzll(am); am &= am-1;
                object_t *child = gc_ref(((object_t**)array)[i]);
                if (!gc_object_is_on_heap_fast(child)) continue;
                gc_page_t *cp = (gc_page_t*)((uintptr_t)child &~ (uintptr_t)(GC_PAGE_SIZE-1));
                if (cp != page && !cp->head.old && !cp->head.was_old) return false;
            }
        }
    }
    return true;
}

// Is any object on the page PINNED? Read-only, so the refusal leaves no trace
// on the page's objects. A pinned object is mid-mutation (a builder's array or
// tail, filled across safe points by stores that owe no card, or a late pin
// publishing a write-once slot): its fields can acquire YOUNG references after
// promotion has looked, and nothing would card them. So a page with a pin
// waits; a later prune tries again. This walk alone is check-then-act — a late
// pin can land on an object it has already passed — which gc_page_stamp_old
// closes.
static bool gc_page_has_pins(gc_page_t *page) {
    for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
        mask_bits_t bits = page->head.objects.a[index];
        unsigned  offset = index * GC_MASK_SIZE;
        while (bits) {
            unsigned slot = __builtin_ctzll(bits) + offset;
            bits &= bits-1;
            object_t *object = (object_t*)&page->slots[slot];
            if (vtable_is_pinned(object->vtable))
                return true;
        }
    }
    return false;
}

// Stamp every object of a page that has just passed gc_page_has_pins
// (VTABLE_OLD_BIT), and card each that, read after its stamp, holds anything
// young: the promoter's half of the late pin's protocol (object_pin, yafl.h).
// The stamp is an atomic OR on the very word a late pin CASes, so the two are
// ordered: a pin that won before the stamp is either still held — refusal —
// or has released, and the stamp's acquire then makes its write visible to
// the check, which cards the object for a young referent. A pin after the
// stamp sees it and cards the object itself. The cards start clear: what a
// stale stamp's pin set before them is re-read. False refuses the page;
// stamps already made stay, which costs a later pin on those objects a
// needless card, never correctness.
static bool gc_page_stamp_old(gc_page_t *page) {
#ifdef YAFL_GC_RACE_PROBE
    // Test-only hook (tests/test_gc_late_pin_race.c): window 0, between the
    // read-only walk and the stamps, where a late pin still finds the page's
    // objects unstamped.
    { extern void gc_test_race_probe(gc_page_t*, int);
      gc_test_race_probe(page, 0); }
#endif
    for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index)
        atomic_store_explicit((_Atomic(mask_bits_t)*)&page->head.cards.a[index], 0,
                              memory_order_relaxed);
    for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
        mask_bits_t bits = page->head.objects.a[index];
        unsigned  offset = index * GC_MASK_SIZE;
        while (bits) {
            unsigned slot = __builtin_ctzll(bits) + offset;
            bits &= bits-1;
            object_t *object = (object_t*)&page->slots[slot];
            uintptr_t prior = __atomic_fetch_or((uintptr_t*)&object->vtable,
                                                VTABLE_OLD_BIT, __ATOMIC_ACQUIRE);
            if (prior & VTABLE_PIN_BIT)
                return false;
            if (!gc_object_refs_are_old(page, object, vtable_untag((vtable_t*)prior)))
                atomic_bitmap_fetch_set(&page->head.cards, slot);
        }
    }
    return true;
}

// Does a page that came through this prune count as live, for the heap goal?
// Not once it has been evacuated: what lived on it is counted where it went
// (gc_cycle_compact_pages), and the page itself is freed by the second prune
// after, once its forwarders' referrers are rewritten. One still here then is
// held by something the collector cannot rewrite (a mutable field, a stack
// word), or holds an object that would not move. It stays as long as that
// does, so it is as live as any.
static inline bool gc_page_is_kept(const gc_page_t *page) {
    uint32_t cycle = (uint32_t)atomic_load_explicit(&gc_cycle_count, memory_order_relaxed);
    return !page->head.compacted || cycle - page->head.compacted_cycle >= 2;
}

// The PARALLEL BODY of the prune stage: any number of executors run this
// concurrently. A claimed page is owner-exclusive for everything — liveness,
// poison, promotion decisions, COMPACTION (relocation targets go to the
// claiming worker's own bump regions), and freeing. Shared effects reduce to
// pool-locked list surgery and relaxed atomic counter adds. Returns true when
// the prune list looks empty — a hint to attempt the exclusive transition.
static NOINLINE_DEBUG bool gc_fsa_prune_body() {
    GC_STAT_BUMP(gc_stat_prune_steps);
    // Prune keeps no cumulative books (the claim pool hands out allocation
    // credit), so the rate in force at this call applies to the credit it
    // claims.
    const unsigned step_pages = gc_prune_rate() * gc_pace_credit();
    // BATCHED claims and publication: each pool-lock hold publishes the
    // batch in hand — its survivors and promotions — and claims up to
    // PRUNE_CLAIM_BATCH more. Per-page holds made the pool lock the
    // machine-wide bottleneck at T=12 (~47% of ALL cycles waiting on it —
    // perf c2c, 2026-07-08); prune is the heaviest client at ~16x the scan by default
    // claim rate. Batch results collect on LOCAL chains — claimed pages are
    // unlinked and invisible, so no lock is needed until publication, and
    // promotion simplifies: the page joins old_pages directly instead of
    // being published to pages_to_scan and unlinked again.
    enum { PRUNE_CLAIM_BATCH = 16 };
    gc_page_t *batch[PRUNE_CLAIM_BATCH];
    list_element_t survivors = {&survivors, &survivors};   // -> pages_to_scan
    list_element_t promoted  = {&promoted,  &promoted};    // -> old_pages
    list_element_t promoted_carded = {&promoted_carded, &promoted_carded};   // -> carded_pages
    unsigned count = 0, n = 0;   // n: pages in hand, claimed and pruned
    bool maybe_done;
    for (;;) {
        unsigned want = count < step_pages ? step_pages - count : 0;
        if (want > PRUNE_CLAIM_BATCH) want = PRUNE_CLAIM_BATCH;
        // One hold publishes the batch in hand and claims the next; the last
        // publishes only, and reads whether the prune list looks empty.
        gc_pool_lock();
        list_move(&pages_to_scan, &survivors);
        list_move(&old_pages, &promoted);
        list_move(&carded_pages, &promoted_carded);
        // Release in-flight only WITH publication: a transition that sees
        // zero in-flight must also see every batch page on its final list.
        int in_flight = -(int)n;
        n = 0;
        if (want != 0 && atomic_load_explicit(&stage, memory_order_acquire) == GC_STAGE_PRUNE) {
            while (n < want) {
                gc_page_t *p = (gc_page_t*)list_pop(&pages_to_prune);
                if (p == NULL) break;
                // Flag clear INSIDE the claim lock (see mark body).
                atomic_store(&p->head.scanner.requeue_pending, false);
                batch[n++] = p;
            }
        }
        in_flight += (int)n;
        if (in_flight != 0)
            atomic_fetch_add_explicit(&gc_pages_in_flight, in_flight, memory_order_acq_rel);
        maybe_done = n == 0 && list_empty(&pages_to_prune);
        gc_pool_unlock();
        if (n == 0) break;
        count += n;
        size_t batch_survivor_pages = 0, batch_survivor_slots = 0, batch_promoted = 0,
               batch_returned = 0, batch_carded = 0, batch_young_kept = 0;
        for (unsigned bi = 0; bi < n; ++bi) {
        gc_page_t *page = batch[bi];
        // (flag cleared under the claim lock above)   // stale by now:
        // during PRUNE the barrier is off and mark executors are gone, so a
        // lingering flag can only be a consumed mark-stage duplicate whose
        // bits the residue merge below already covers.

        // Merge any residual atomic_seen bits into the liveness record before
        // reading it. By prune time these can only be DRAINED BACK-EDGES:
        // mark_object records a back-edge in atomic_seen and direct-scans it
        // via the worklist (children fully traced), but nothing merges the bit
        // once the page has been processed — without this merge, prune would
        // free an object the drain proved live. Everything else is excluded:
        // mutator marks in the pre-processed window are absorbed by the
        // end-of-page re-merge, later mutator marks ring-enqueue the page for
        // a genuine re-scan, and a barrier straddling the mark stage's retire
        // is counted (ring_writing, atomic_gc_object_mark_as_seen), so the
        // tail does not retire under it. One that counts itself only after
        // the final check finds marking closed and marks nothing (THE
        // HAND-OFF, OPENING AND CLOSING).
        bitmap_or_test_source_reset_all(&page->head.scanner.seen,
                                        &page->head.scanner.atomic_seen);
        // Marks on slots that hold no object mean nothing (see scan_page);
        // without this the overwrite of `objects` with `seen` below would
        // resurrect such a slot.
        for (unsigned i = 0; i < sizeof(bitmap_t) / sizeof(mask_bits_t); ++i)
            page->head.scanner.seen.a[i] &= page->head.objects.a[i];

        if (bitmap_test_all(&page->head.scanner.seen)) {
            if (UNLIKELY(gc_stats_enabled))
                gc_occupancy_account(page);
            // Debug (YAFL_GC_POISON): wipe each reclaimed object with 0x42 so
            // any surviving reference to it fails loudly instead of silently
            // reading stale data. Paired with the poison check in scan_object.
            //
            // Sizes come from the objects bitmap alone — bump allocation packs
            // objects contiguously, so an object extends from its start bit to
            // the next start bit (or the end of the page). Never read vtables
            // here: a dead slot can be a forwarder left by compaction, and
            // following its chain can land on a target poisoned moments ago.
            if (UNLIKELY(gc_poison_enabled)) {
                unsigned prev_slot = 0;
                bool     prev_dead = false;
                for (unsigned index = 0; index < sizeof(bitmap_t) / sizeof(mask_bits_t); ++index) {
                    mask_bits_t starts = page->head.objects.a[index];
                    unsigned    offset = index * GC_MASK_SIZE;
                    while (starts) {
                        unsigned slot = __builtin_ctzll(starts) + offset;
                        starts &= starts-1;
                        if (prev_dead) {
                            LOG(ULTRA, "RELEASE(0x%lx)", (uintptr_t)&page->slots[prev_slot]);
                            memset(&page->slots[prev_slot], 0x42,
                                   (size_t)(slot - prev_slot) * sizeof(slot_t));
                        }
                        prev_slot = slot;
                        prev_dead = !bitmap_test(&page->head.scanner.seen, slot);
                    }
                }
                if (prev_dead) {
                    LOG(ULTRA, "RELEASE(0x%lx)", (uintptr_t)&page->slots[prev_slot]);
                    memset(&page->slots[prev_slot], 0x42,
                           (size_t)(SLOTS_PER_PAGE - prev_slot) * sizeof(slot_t));
                }
            }
            // Stability: did every object that entered this prune leave it
            // alive? Drives promotion below — sampled BEFORE the bitmap is
            // overwritten with the survivors.
            uint64_t _tp0 = gc_stats_enabled ? gc_tsc() : 0;
            bool page_stable = memcmp(&page->head.objects, &page->head.scanner.seen,
                                      sizeof(bitmap_t)) == 0;
            batch_survivor_pages += page->head.pages;
            // Byte-honest live count for the dwell threshold — sampled before
            // the bitmap overwrite (like the survey), but only ADDED below,
            // after the promotion decision: pages that leave the young
            // rotation must not count as young survivors, and that includes
            // the old pages a major's prune returns — counting those once
            // per major ballooned the threshold right back to the cap.
            size_t page_live_slots = page->head.pages > 1
                ? (size_t)page->head.pages * SLOTS_PER_PAGE
                : gc_page_live_slots(page);
            GC_PROF_LAP(gc_prof_t_live, _tp0);
            GC_TRACE_PAGE_DROPPED(page, GCT_PRUNE, &page->head.scanner.seen);
            page->head.objects = page->head.scanner.seen;
            bitmap_reset_all(&page->head.scanner.seen);
            bitmap_reset_all(&page->head.scanner.scanned);
            bitmap_reset_all(&page->head.scanner.atomic_seen);
            list_link(&survivors, (list_element_t*)&page->head.list);
            gc_compact_page(page);
            // Cleared for the next cycle: root scanning re-pins if a conservative
            // reference still points into this page.
            page->head.scanner.pinned = false;

            // An OLD page back from a major's rotation returns to old: old
            // stays old. Its dead objects are gone (they were struck above),
            // and so are their cards. Deaths here mean it promoted while still
            // churning: a promotion MISTAKE, which steers the volume.
            if (page->head.was_old) {
                page->head.was_old = false;
                if (!page_stable) gc_promote_mistake();
                for (unsigned i = 0; i < sizeof(bitmap_t) / sizeof(mask_bits_t); ++i)
                    atomic_fetch_and_explicit((_Atomic(mask_bits_t)*)&page->head.cards.a[i],
                                              page->head.objects.a[i], memory_order_relaxed);
                gc_page_take_carded_flag(page);
                page->head.old = true;
                list_unlink((list_element_t*)&page->head.list);
                if (gc_page_any_card(page)) {
                    list_link(&promoted_carded, (list_element_t*)&page->head.list);
                    batch_carded += 1;
                } else {
                    list_link(&promoted, (list_element_t*)&page->head.list);
                }
                batch_returned += 1;
            }
            // Promotion: an immutable single page that keeps surviving leaves
            // the rotation for the old generation, for good. Compacted pages
            // never promote — their forwarders point at YOUNG copies, and an
            // old page is never traced by a minor. Checked after
            // gc_compact_page so a page compacted THIS cycle is excluded.
            //
            // Ageing requires STABILITY across allocation VOLUME, not cycle
            // counts: a page promotes once it has stayed death-free across
            // the promotion volume. Any death resets the clock; the first
            // prune only STARTS it (birth protection makes that prune
            // force-stable, so it proves nothing). A cycle-count criterion
            // promoted mid-life churn wholesale whenever cycles were short,
            // and every allocation-frontier page when they were long.
            //
            // An object still holding something young promotes CARDED (see
            // gc_page_stamp_old), and a minor traces it until that referent
            // is old too. Only a pin holds a page back.
            else if (gc_gen_enabled
                    && !page->head.mutable && !page->head.compacted && page->head.pages == 1) {
                uint64_t clock = atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed);
                if (!page_stable || page->head.stable_since == UINT64_MAX) {
                    if (UNLIKELY(gc_stats_enabled)) gc_prof_block_unstable++;
                    page->head.stable_since = clock;
                }
                if (gc_promote_volume != 0
                        && page->head.stable_since != clock
                        && clock - page->head.stable_since >= gc_promote_volume) {
                    if (!gc_page_has_pins(page) && gc_page_stamp_old(page)) {
#ifdef YAFL_GC_RACE_PROBE
                        // Test-only hook (tests/test_gc_late_pin_race.c),
                        // compiled into that target alone: window 1, between
                        // the stamps and the old-claim, so the test can land
                        // a late write on a stamped object deterministically.
                        { extern void gc_test_race_probe(gc_page_t*, int);
                          gc_test_race_probe(page, 1); }
#endif
                        // Every object is stamped, so a late write from here
                        // on cards its object itself (object_pin).
                        page->head.old = true;
                        gc_page_take_carded_flag(page);
                        // No lock: the page sits on this batch's LOCAL
                        // survivors chain — move it to a local promoted
                        // chain; publication happens once, below.
                        list_unlink((list_element_t*)&page->head.list);
                        if (gc_page_any_card(page)) {
                            if (UNLIKELY(gc_stats_enabled)) gc_prof_promote_carded++;
                            list_link(&promoted_carded, (list_element_t*)&page->head.list);
                            batch_carded += 1;
                        } else {
                            if (UNLIKELY(gc_stats_enabled)) gc_prof_promote_ok++;
                            list_link(&promoted, (list_element_t*)&page->head.list);
                        }
                        batch_promoted += 1;
                    } else if (UNLIKELY(gc_stats_enabled)) {
                        gc_prof_promote_pinned++;
                    }
                } else if (UNLIKELY(gc_stats_enabled) && page->head.stable_since != clock) {
                    gc_prof_block_volume++;
                }
            } else if (UNLIKELY(gc_stats_enabled)) {
                gc_prof_block_kind++;
                // Decomposed: `kind` lumps three very different causes, and
                // they imply opposite fixes. multipage/mutable are inherent
                // (a large object or a mutable page simply cannot graduate),
                // whereas `compacted` is a flag we set and NEVER clear — an
                // evacuated-from page is barred from the old generation for
                // the rest of the run, so it is re-marked and re-pruned every
                // cycle forever. If that term dominates, raising the
                // compaction threshold compounds its own cost.
                if (page->head.pages != 1)      gc_prof_block_multipage++;
                else if (page->head.mutable)    gc_prof_block_mutable++;
                else if (page->head.compacted)  gc_prof_block_compacted++;
            }
            // Young survivor accounting (see comment above the sample site).
            if (!page->head.old) {
                batch_survivor_slots += page_live_slots;
                if (gc_page_is_kept(page))
                    batch_young_kept += page->head.pages;
            }
            if (UNLIKELY(gc_stats_enabled)) gc_prof_t_prune_rest += gc_tsc() - _tp0;
        } else {
            // Residue merged above, so an all-dead page truly has no marks.
            assert(bitmap_test_all(&page->head.scanner.atomic_seen) == false);
            gc_page_free(page);
        }
        }
        gc_cycle_survivors      += batch_survivor_pages;
        gc_cycle_survivor_slots += batch_survivor_slots;
        gc_cycle_young_kept     += batch_young_kept;
        gc_old_page_count       += batch_promoted + batch_returned;
        gc_carded_page_count    += batch_carded;
        atomic_fetch_add_explicit(&gc_promote_window_promoted, batch_promoted, memory_order_relaxed);
    }

    return maybe_done;
}

// The EXCLUSIVE transition tail of the prune stage: runs under fsa_lock with
// zero concurrent executors. Re-verifies the pool is drained, then runs the
// cycle epilogue (promotion volume, scavenge, baselines) and retires to IDLE.
static NOINLINE_DEBUG void gc_fsa_prune_tail() {
    gc_pool_lock();
    bool done = list_empty(&pages_to_prune)
             && atomic_load_explicit(&gc_pages_in_flight, memory_order_acquire) == 0;
    gc_pool_unlock();
    if (done) {
        size_t young = gc_cycle_survivor_slots / SLOTS_PER_PAGE;   // live young pages
        // Promotion volume for the next cycle (see gc_promote_volume): judged
        // once a window holds enough evidence — 64 promotions, or 8 mistakes
        // so a burst of them reacts at once. Over 1 mistake in 8 promotions
        // doubles it; under 1 in 64 halves it, never below the floor.
        if (gc_promote_volume < gc_promote_floor) gc_promote_volume = gc_promote_floor;
        {
            uint64_t promoted = atomic_load_explicit(&gc_promote_window_promoted, memory_order_relaxed);
            uint64_t mistakes = atomic_load_explicit(&gc_promote_window_mistakes, memory_order_relaxed);
            if (promoted >= 64 || mistakes >= 8) {
                if (mistakes * 8 > promoted) {
                    if (gc_promote_volume < memory_total_pages()) gc_promote_volume *= 2;
                } else if (mistakes * 64 < promoted && gc_promote_volume / 2 >= gc_promote_floor) {
                    gc_promote_volume /= 2;
                }
                atomic_store_explicit(&gc_promote_window_promoted, 0, memory_order_relaxed);
                atomic_store_explicit(&gc_promote_window_mistakes, 0, memory_order_relaxed);
            }
        }

        // What is live, for the heap goal: the old generation, the young pages
        // kept, and the pages evacuation filled, which no prune has seen yet
        // (a major's old copies are in two of these: a little high, once). Old
        // garbage counts until a major frees it, so between majors the goal
        // runs high by a share of whatever has died in the old generation.
        size_t live = gc_old_page_count + gc_cycle_young_kept
                    + atomic_load_explicit(&gc_cycle_compact_pages, memory_order_relaxed);
        atomic_store_explicit(&gc_live_pages, live, memory_order_relaxed);
        gc_goal_note_cycle();
        gc_run_note_cycle();

        // Hand back the pages that went this whole cycle without any thread
        // wanting them, and rotate the pool's generations. This is the
        // measured surplus; it needs no retain target because it is not
        // guessing at how much slack to keep — it is reporting how much went
        // unused. Runs as the last thing in the exclusive prune tail, where
        // the transient HEAD marker it uses stays invisible to the
        // conservative scanner.
        memory_pool_release_cycle();

        // The age-based scavenger still covers what the pool does not: freed
        // RUNS, and singles claimed by the fallback scan rather than the pool.
        // Its retain target is the term the release rule is meant to retire —
        // measured simultaneously 3x too large on test_gc_pressure and too
        // small here — so it stays only until the pool's numbers show the
        // remainder is not worth a second mechanism.
        size_t slack = young * 3;
        if (UNLIKELY(yafl_prof_enabled))
            yafl_prof_runtime_push(YAFL_PROF_RES_SCAVENGE);
        memory_scavenge(slack > GC_SCAVENGE_RETAIN_FLOOR ? slack : GC_SCAVENGE_RETAIN_FLOOR,
                        GC_SCAVENGE_BUDGET);
        if (UNLIKELY(yafl_prof_enabled))
            yafl_prof_runtime_pop();

        if (UNLIKELY(yafl_heapprof_sample_enabled))
            yafl_heapprof_sample_sweep();
        if (UNLIKELY(yafl_heapprof_enabled))
            yafl_heapprof_cycle_end(memory_count() * (size_t)GC_PAGE_SIZE,
                                    memory_total_pages() * (size_t)GC_PAGE_SIZE);
        if (UNLIKELY(gc_stats_enabled))
            fprintf(stderr, "[GC CYCLE] survivors=%zu old=%zu carded=%zu young=%zu promote_vol=%zu promote_mistakes=%llu in_use=%zu live=%zu goal=%zu goal_percent=%u largest_run=%zu cons_seeds=%llu compact=%zu/%zu skipped=%zu (pages)\n",
                    gc_cycle_survivors, gc_old_page_count, gc_carded_page_count,
                    young, gc_promote_volume,
                    (unsigned long long)atomic_load(&gc_promote_mistakes_total),
                    memory_count(), live, gc_heap_goal(),
                    atomic_load(&gc_heap_goal_percent), gc_recent_run(),
                    (unsigned long long)atomic_load(&gc_stat_cons_seeds),
                    atomic_load(&gc_cycle_compact_pages), gc_cycle_compact_limit,
                    atomic_load(&gc_cycle_compact_skipped));

        if (UNLIKELY(gc_stats_enabled)) {
            // Snapshot this cycle's page-occupancy survey for the exit report.
            memcpy(gc_snap_pages, gc_occ_pages, sizeof gc_occ_pages);
            memcpy(gc_snap_live,  gc_occ_live,  sizeof gc_occ_live);
            memcpy(gc_snap_sparse, gc_occ_sparse, sizeof gc_occ_sparse);
            memcpy(gc_snap_sparse_free, gc_occ_sparse_free, sizeof gc_occ_sparse_free);
            gc_snap_large = gc_occ_large;
            gc_snap_sparse_fwd = gc_occ_sparse_fwd;
            gc_snap_sparse_pin = gc_occ_sparse_pin;
            gc_snap_sparse_oth = gc_occ_sparse_oth;
        }

        // End of a full GC cycle. After a major, the re-promotions above have
        // rebuilt the old generation — record its size (clean AND dirty: the
        // bulk re-promotes through the dirty stage) as the doubling baseline.
        if (gc_major_cycle) {
            gc_old_baseline = gc_old_page_count;
            gc_major_cycle  = false;
            GC_STAT_BUMP(gc_stat_majors);
        }
        atomic_fetch_add(&gc_cycle_count, 1);
        // Retire under the pool lock: no prune claim can interleave between
        // the (re-verified) empty pool and the stage store.
        gc_pool_lock();
        if (list_empty(&pages_to_prune)
                && atomic_load_explicit(&gc_pages_in_flight, memory_order_acquire) == 0) {
            atomic_store_explicit(&gc_idle_since,
                                  atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed),
                                  memory_order_relaxed);
            atomic_store_explicit(&stage, GC_STAGE_IDLE, memory_order_release);
        }
        gc_pool_unlock();
    }
}






// Attempt the exclusive stage transition after a parallel body reported "no
// work left". Sound only when NO executor is mid-page: an in-flight executor
// can still requeue pages (end-of-page re-merge) or push ring entries, so the
// tail runs only at executors==0, under fsa_lock, and re-verifies emptiness
// itself. Losing the lock is fine — whoever holds it will attempt the same
// transition, and if the stage moves on nobody re-enters the old body.
static void gc_fsa_try_transition(enum gc_stage from) {
    bool expected = false;
    if (!atomic_compare_exchange_strong(&fsa_lock, &expected, true))
        return;
    if (atomic_load_explicit(&stage, memory_order_acquire) == from) {
        if (from == GC_STAGE_MARK_SWEEP)
            gc_fsa_mark_sweep_tail();
        else
            gc_fsa_prune_tail();
    }
    atomic_store(&fsa_lock, false);
}

static thread_local bool gc_in_fsa = false;

static NOINLINE_DEBUG bool gc_fsa_impl() {
    assert(gc_thread_info.thread_state == THREAD_STATE_RUNNING);

    // RE-ENTRANCY GUARD: collector work can allocate (compaction's relocation
    // targets refill bump regions, which drives pacing), and that inner
    // gc_page_alloc calls back into gc_fsa. Under the serial design the
    // fsa_lock CAS failed against its own holder — accidental but load-
    // bearing re-entrancy protection. The parallel stages take no lock, so
    // the guard must be explicit: a thread already inside the collector never
    // becomes a nested executor (which would clobber in_relocation, stall
    // relocation allocs in the reserve loop, and wedge with pages in flight).
    if (gc_in_fsa)
        return false;
    gc_in_fsa = true;

    // PARALLEL stages: MARK_SWEEP and PRUNE take no lock — every caller
    // becomes an executor and claims pages concurrently. The executor count
    // brackets the body so transitions can wait for mid-page work; the stage
    // recheck after incrementing closes the load->increment race (a raced
    // entry just backs out and the caller retries via its lag credit).
    enum gc_stage st = atomic_load_explicit(&stage, memory_order_acquire);
    if (st == GC_STAGE_MARK_SWEEP || st == GC_STAGE_PRUNE) {
        atomic_fetch_add_explicit(&gc_stage_executors, 1, memory_order_acq_rel);
        if (atomic_load_explicit(&stage, memory_order_acquire) != st) {
            atomic_fetch_sub_explicit(&gc_stage_executors, 1, memory_order_acq_rel);
            gc_in_fsa = false;
            return false;
        }
        struct timespec t_par_in;
        if (gc_stats_enabled) clock_gettime(CLOCK_MONOTONIC, &t_par_in);
        LOG(TRACE, st == GC_STAGE_MARK_SWEEP ? "GC_STAGE_MARK_SWEEP" : "GC_STAGE_PRUNE");
        bool maybe_done = (st == GC_STAGE_MARK_SWEEP)
            ? gc_fsa_mark_sweep_body()
            : gc_fsa_prune_body();
        if (gc_stats_enabled) {
            struct timespec t_par_out;
            clock_gettime(CLOCK_MONOTONIC, &t_par_out);
            uint64_t ns = (uint64_t)((t_par_out.tv_sec - t_par_in.tv_sec) * 1000000000LL
                                   + (t_par_out.tv_nsec - t_par_in.tv_nsec));
            atomic_fetch_add_explicit(&gc_stat_stage_ns[st], ns, memory_order_relaxed);
            atomic_fetch_add_explicit(&gc_stat_fsa_calls, 1, memory_order_relaxed);
            enum { LOG2_BASE_P = 8 * sizeof(uint64_t) - 1 };
            unsigned bucket = ns < 2 ? 0 : LOG2_BASE_P - (unsigned)__builtin_clzll(ns);
            if (bucket >= GC_LAT_BUCKETS) bucket = GC_LAT_BUCKETS - 1;
            atomic_fetch_add_explicit(&gc_stat_lat[st][bucket], 1, memory_order_relaxed);
        }
        atomic_fetch_sub_explicit(&gc_stage_executors, 1, memory_order_acq_rel);
        if (maybe_done)
            gc_fsa_try_transition(st);
        gc_in_fsa = false;
        return true;
    }

    // A thread at a safe point while the cycle opens acknowledges it, whether
    // or not it gets the lock (THE OPENING HANDSHAKE). The acquire load above
    // read the release that published STARTING, after the flag went up.
    if (st == GC_STAGE_STARTING)
        atomic_store_explicit(&gc_thread_info.acked_cycle,
                              atomic_load_explicit(&gc_handoff_cycle, memory_order_relaxed),
                              memory_order_release);

    // EXCLUSIVE stages: the original single-executor path.
    bool expected = false;
    if (!atomic_compare_exchange_strong(&fsa_lock, &expected, true)) {
        gc_in_fsa = false;
        return false;
    }

    struct timespec t_in;
    enum gc_stage entry_stage = atomic_load_explicit(&stage, memory_order_acquire);
    if (gc_stats_enabled) clock_gettime(CLOCK_MONOTONIC, &t_in);

    switch (entry_stage) {
        case GC_STAGE_NOT_STARTED:
            break;

        case GC_STAGE_IDLE:
            // The dwell (see the pacing comment). A stepped test drives every
            // stage itself, so manual mode never dwells. Nor does a requested
            // major, or an allocator stalled in the reserve gate: each needs a
            // collection now.
            LOG(TRACE, "GC_STAGE_IDLE");
            if (gc_idle_pages != 0 && !gc_debug_manual_mode && !gc_major_request) {
                uint64_t now = atomic_load_explicit(&gc_alloc_clock, memory_order_relaxed);
                if (!gc_thread_info.stalled
                        && now - atomic_load_explicit(&gc_idle_since, memory_order_relaxed) < gc_dwell())
                    break;
                // Square the books: the dwell's pages owe no scan or prune.
                uint64_t target = atomic_load_explicit(&gc_scan_clock, memory_order_relaxed);
                if (atomic_load_explicit(&gc_pages_scanned, memory_order_relaxed) < target)
                    atomic_store_explicit(&gc_pages_scanned, target, memory_order_relaxed);
                if (atomic_load_explicit(&gc_pace_claimed, memory_order_relaxed) < now)
                    atomic_store_explicit(&gc_pace_claimed, now, memory_order_relaxed);
            }
            atomic_store_explicit(&stage, GC_STAGE_START, memory_order_release);
            break;

        case GC_STAGE_START:
            LOG(TRACE, "GC_STAGE_START");
            atomic_store_explicit(&stage, gc_fsa_start(), memory_order_release);
            break;

        case GC_STAGE_STARTING:
            LOG(TRACE, "GC_STAGE_STARTING");
            atomic_store_explicit(&stage, gc_fsa_starting(), memory_order_release);
            break;

        case GC_STAGE_SCAN_ROOTS:
            LOG(TRACE, "GC_STAGE_SCAN_ROOTS");
            atomic_store_explicit(&stage, gc_fsa_scan_roots(), memory_order_release);
            break;

        case GC_STAGE_MARK_SWEEP:
        case GC_STAGE_PRUNE:
            // Raced: the stage moved into a parallel stage between our load
            // and the lock. Nothing to do here — the caller re-enters and
            // takes the parallel route.
            break;

        default:
            abort();
    }

    if (gc_stats_enabled) {
        struct timespec t_out;
        clock_gettime(CLOCK_MONOTONIC, &t_out);
        // Compute the whole delta in SIGNED arithmetic, then cast once: the
        // nanosecond term goes negative across a second boundary and the
        // seconds term cancels it. Casting that term to unsigned first would
        // wrap it instead of cancelling. CLOCK_MONOTONIC makes the total
        // non-negative.
        uint64_t ns = (uint64_t)((t_out.tv_sec - t_in.tv_sec) * 1000000000LL
                               + (t_out.tv_nsec - t_in.tv_nsec));
        atomic_fetch_add_explicit(&gc_stat_stage_ns[entry_stage], ns, memory_order_relaxed);
        atomic_fetch_add_explicit(&gc_stat_fsa_calls, 1, memory_order_relaxed);
        // Per-call latency histogram (log2 ns buckets): the uniformity of a
        // gc_fsa call's cost is a design goal — every call should retire a
        // similar-sized quantum of work. Printed as [GC LAT] at exit.
        // floor(log2 ns) = (bit width − 1) − leading zeros; ns is uint64_t,
        // and the _Static_assert above pins clzll's operand to that width.
        enum { LOG2_BASE = 8 * sizeof(uint64_t) - 1 };
        unsigned bucket = ns < 2 ? 0 : LOG2_BASE - (unsigned)__builtin_clzll(ns);
        if (bucket >= GC_LAT_BUCKETS) bucket = GC_LAT_BUCKETS - 1;
        atomic_fetch_add_explicit(&gc_stat_lat[entry_stage][bucket], 1, memory_order_relaxed);
    }

    atomic_store(&fsa_lock, false);
    gc_in_fsa = false;
    return true;
}

// Profiling shim: bracket ALL collector work with the (GC) pseudo-frame so
// sampled GC time is a named row instead of a smear over whichever function's
// allocation paced the cycle. One pair here beats edits at the four return
// sites of the impl. A nested call (compaction refill re-entering via
// gc_page_alloc) pushes a second (GC) frame around the impl's immediate
// re-entrancy bail-out — harmless and vanishingly rarely sampled.
//
// It is also where this thread's own ROOT SCAN starts. A step that will scan
// this thread's roots captures the stack pointer and the callee-saved
// registers HERE, in this frame, which stays live for the step: everything
// above it — the mutator, and runtime frames such as a string builder holding
// a heap pointer across an allocation — is scanned, and the callee-saved
// registers are the callers' (their caller-saved ones are spilled already).
// The collector's own frames below are not scanned: a step leaves addresses
// in slots the next step's frames sit over without writing, and found there
// they pinned pages against compaction and kept dead objects alive. The scan
// falls back to capturing where it runs (gc_fsa_scan_roots) when no step
// captured here; a nested call keeps the outer capture.
static bool gc_fsa() {
    // volatile: live across the setjmp below (nothing longjmps, but the
    // compiler cannot know that).
    volatile bool capture = !gc_thread_info.entry_captured
        && atomic_load_explicit(&stage, memory_order_acquire) == GC_STAGE_SCAN_ROOTS
        && !gc_thread_info.roots_scanned;
    if (capture) {
        void *sp;
        ARCH_READ_SP(sp);
        gc_thread_info.stack_lower_ptr = (object_t**)sp;
        setjmp(gc_thread_info.saved_registers);
        ARCH_SAVE_CALLEE_REGS(gc_thread_info.saved_callee_regs);
        gc_thread_info.entry_captured = true;
    }
    bool result;
    if (LIKELY(!yafl_prof_enabled)) {
        result = gc_fsa_impl();
    } else {
        yafl_prof_runtime_push(YAFL_PROF_RES_GC);
        result = gc_fsa_impl();
        yafl_prof_runtime_pop();
    }
    if (capture)
        gc_thread_info.entry_captured = false;
    return result;
}


// DEBUG: drive the GC FSA one stage at a time, and read its state, so a test can
// reproduce an exact interleaving deterministically.
EXPORT int  gc_debug_stage(void) { return (int)stage; }
EXPORT void gc_debug_step(void)  { gc_fsa(); }

// DEBUG: force the next cycle to be a major (collect the old generation).
EXPORT void gc_debug_request_major(void) { gc_major_request = true; }

// DEBUG: request a major and take a safe point NOW, callable from YAFL via
// __builtin_op__ (which needs a non-void return and at least one argument).
// Lets a YAFL test force collection activity at a chosen program point.
EXPORT bool gc_debug_major_now(object_t *ignored) {
    (void)ignored;
    gc_major_request = true;
    gc_fsa();
    return true;
}

// DEBUG: which generation holds this object? 0 = young, 1 = old,
// -1 = not a managed-heap object.
EXPORT int gc_debug_object_generation(object_t* o) {
    o = gc_ref(o);
    uintptr_t a = (uintptr_t)o;
    if (!o || (a & PTR_TAG_MASK) || (a & (GC_SLOT_SIZE - 1))) return -1;
    gc_page_t* pg = (gc_page_t*)(a & ~(uintptr_t)(GC_PAGE_SIZE - 1));
    if (!memory_pages_is_alloc_head(pg) || pg->head.tag != PAGE_MAGIC_NUMBER) return -1;
    return pg->head.old || pg->head.was_old ? 1 : 0;   // was_old: old, in a major's rotation
}

// DEBUG: is this object CARDED? 1 yes, 0 no, -1 not a managed-heap object.
EXPORT int gc_debug_object_carded(object_t* o) {
    o = gc_ref(o);
    uintptr_t a = (uintptr_t)o;
    if (!o || (a & PTR_TAG_MASK) || (a & (GC_SLOT_SIZE - 1))) return -1;
    gc_page_t* pg = (gc_page_t*)(a & ~(uintptr_t)(GC_PAGE_SIZE - 1));
    if (!memory_pages_is_alloc_head(pg) || pg->head.tag != PAGE_MAGIC_NUMBER) return -1;
    return bitmap_test(&pg->head.cards, (unsigned)((slot_t*)o - pg->slots)) ? 1 : 0;
}

// DEBUG: classify a heap pointer: 0 = not a managed-heap object slot,
// 1 = live (present in its page's objects bitmap), 2 = reclaimed (slot exists
// but no longer in objects — i.e. pruned this/last cycle).
EXPORT int gc_debug_object_state(object_t* o) {
    o = gc_ref(o);
    uintptr_t a = (uintptr_t)o;
    if (!o || (a & PTR_TAG_MASK) || (a & (GC_SLOT_SIZE - 1))) return 0;
    gc_page_t* pg = (gc_page_t*)(a & ~(uintptr_t)(GC_PAGE_SIZE - 1));
    if (!memory_pages_is_alloc_head(pg) || pg->head.tag != PAGE_MAGIC_NUMBER) return 0;
    if ((a & (GC_PAGE_SIZE - 1)) < offsetof(gc_page_t, slots)) return 0;
    ptrdiff_t slot = (slot_t*)o - pg->slots;
    if (slot < 0 || slot >= SLOTS_PER_PAGE) return 0;
    return bitmap_test(&pg->head.objects, slot) ? 1 : 2;
}

EXPORT void _gc_safe_point2() {
    uint_fast32_t sp = gc_alloc_tl.safe_point_request;
    if (sp & (GC_SAFE_POINT_SCAN_ROOTS|GC_SAFE_POINT_CATCH_UP)) {
        if (gc_fsa() && gc_thread_info.lag_counter > 0) {
            gc_thread_info.lag_counter -= 1;
        } else {
            atomic_fetch_and(&gc_alloc_tl.safe_point_request, ~GC_SAFE_POINT_CATCH_UP);
        }
    }
}


// Barrier slow paths (see yafl.h). _gc_write_barrier2 is field-based so a
// stale pointer to a relocated object follows (and snaps) the forwarding
// chain, exactly like the root scan's own marking; gc_root_overwrite uses it
// too.
EXPORT void _gc_mark_as_seen2(object_t *object) {
    object = gc_ref(object);
    if (gc_object_is_on_heap_fast(object)) {
        LOG(ULTRA, "MARK_AS_SEEN(0x%lx) -> %s", (uintptr_t)object, object_get_vtable(object)->name);
        atomic_gc_object_mark_as_seen(object);
    }
}


// THE HYBRID BARRIER. GC_WRITE_BARRIER_IN is a deletion (Yuasa) barrier: it
// shades what a store overwrites, which is the snapshot-at-the-beginning
// obligation of a thread whose root scan is done. A thread whose scan is
// still to come owes the insertion (Dijkstra) half as well, as in Go's
// hybrid barrier (golang.org/design/17503-eliminate-rescan): its stack may
// hold the only reference to an older object, and storing that into an
// object the cycle never scans — one born after its own thread's root scan,
// on a birth-protected page — then dropping it before this thread's scan,
// hides it from the cycle (a lazy waiter linked behind a fresh queue tail, a
// loop state stored into a fresh task). Once the thread is scanned it is black, and
// whatever it can still reach is protected by the heap; the shade stops.
//
// The barrier runs BEFORE its store and is not given the value, so the new
// value is shaded later, read back from the field: at this thread's next
// barrier call or its root scan. Marking proper starts only after every
// thread's scan, so shading by the thread's own scan is in time. The container
// cannot die in between: no prune runs before this thread's scan.
// Cost: nothing outside the root-scan window (a thread-local test), a branch
// and two stores within it. The generated code is unchanged.
static inline void gc_grey_flush(struct gc_thread_info *t) {
    object_t **s = t->grey_slot;
    if (s == NULL) return;
    t->grey_slot = NULL;
    _gc_write_barrier2(s, t->grey_mask);
}

EXPORT void _gc_write_barrier_in2(object_t **field, ptr_mask_t mask) {
    struct gc_thread_info *t = &gc_thread_info;
    gc_grey_flush(t);                      // the last store's new value
    _gc_write_barrier2(field, mask);       // this store's old value
    if (atomic_load_explicit(&gc_alloc_tl.safe_point_request, memory_order_relaxed)
            & GC_SAFE_POINT_SCAN_ROOTS) {
        t->grey_slot = field;              // this store's new value, later
        t->grey_mask = mask;
    }
}

EXPORT void _gc_write_barrier2(object_t **field, ptr_mask_t mask) {
    while (mask) {
        unsigned index = __builtin_ctzll(mask);
        mask &= mask-1;
        // Follow (and rewrite past) any forwarding pointer left by compaction,
        // so the barrier marks the live copy and the stale reference is replaced
        // rather than re-marked on a subsequent overwrite.
        atomic_gc_object_seen_by_field(&field[index]);
    }
}


// Read the configuration. Called by thread_start BEFORE any worker exists:
// thread 0 runs main() without waiting for gc_start (the last worker to
// register calls that), so anything every thread must agree on from its
// first instruction belongs here.
EXPORT void gc_configure(void) {
    gc_read_config();
}

EXPORT void gc_start() {
    assert(stage == GC_STAGE_NOT_STARTED);
    gc_read_config();
    yafl_heapprof_init();
    if (gc_stats_enabled) {
        clock_gettime(CLOCK_MONOTONIC, &gc_stats_t0);
        atexit(gc_stats_report);
    }
    stage = GC_STAGE_IDLE;
}

EXPORT void object_gc_init() {
}


// Process-wide CLI args. Set once at startup by the emitted `main()` shim
// (see compiler/codegen/gen.py) before `thread_start(__entrypoint__)`.
EXPORT int     _yafl_argc = 0;
EXPORT char**  _yafl_argv = NULL;

EXPORT object_t* sys_argc(object_t* self) {
    (void)self;
    return integer_from_int32(_yafl_argc);
}

// Read a process environment variable, returning `String|None`. Unset AND
// set-to-empty are both None: the result is never the empty string, so a YAFL
// caller supplies a default with `env("A") ?? "B"` and needs no separate
// empty check.
//
// String|None shares the String value's representation, with None as word 0 =
// NULL (str_word(NULL)). That is a property of THIS union's representation,
// not a general rule: a union with a member that is not a String, a one-word
// member or a packable scalar is a tagged struct instead. Check the
// representation before copying this pattern.
//
// Added for the library search path, which the self-hosted compiler could not
// read at all: the runtime called getenv for its own knobs but exposed nothing
// to YAFL.
EXPORT str_t sys_getenv(object_t* self, str_t name) {
    (void)self;
    char buffer[256];
    const char* value = getenv(str_cstr(name, buffer, (int32_t)sizeof buffer));
    return value == NULL || *value == 0 ? str_word(NULL) : str_from_cstr(value);
}

// System::abort: the program has found itself in a state it cannot continue
// from. The message goes to stderr and the process ends at once with exit
// code 1 — no signal, no core. Nothing returns, so the None the signature
// promises is never produced.
EXPORT object_t* sys_abort(object_t* self, str_t message) {
    (void)self;
    char buffer[1024];
    fflush(stdout);   // what the program had already said comes first
    fprintf(stderr, "%s\n", str_cstr(message, buffer, (int32_t)sizeof buffer));
    fflush(stderr);
    // _exit skips atexit, so the process temp folder is removed here.
    yafl_tempdir_cleanup();
    _exit(1);
}

// The terminal, for a command line that formats its help as Python's argparse
// does: whether stdout, or stderr, is one (argparse colours only what it
// writes to a terminal), and stdout's width in columns, 0 when stdout is not
// a terminal or reports no size (argparse then falls back to 80).
EXPORT object_t* sys_stdout_is_terminal(object_t* self) {
    (void)self;
    return integer_from_int32(isatty(STDOUT_FILENO) ? 1 : 0);
}

EXPORT object_t* sys_stderr_is_terminal(object_t* self) {
    (void)self;
    return integer_from_int32(isatty(STDERR_FILENO) ? 1 : 0);
}

EXPORT object_t* sys_terminal_columns(object_t* self) {
    (void)self;
    struct winsize ws;
    return integer_from_int32(ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) == 0 ? ws.ws_col : 0);
}

EXPORT str_t sys_argv_at(object_t* self, object_t* o_index) {
    (void)self;
    int overflow = 0;
    int32_t idx = int32_from_integer_with_overflow(o_index, &overflow);
    if (overflow || idx < 0 || idx >= _yafl_argc) __abort_on_overflow();
    return str_from_cstr(_yafl_argv[idx]);
}




