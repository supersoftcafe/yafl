// Deterministic, single-stepped test: the reprocess ring from one cycle to the
// next (#258).
//
// A mark executor's pump reads the ring's head and tail, sees an entry, and
// claims it by advancing head with a compare-and-swap. Until it goes to claim
// it is counted nowhere, so a pump that loses its core there does not hold the
// cycle: another pump takes the entry, marking retires, prune finishes, and the
// next cycle starts. Each start used to rewind head and tail to 0. A pump that
// had seen entry 0 of the old cycle then found head at 0 again: its swap
// succeeded, with no entry behind it. It spun on the empty slot for good, in
// flight and at no safe point, so the new cycle waited for it for ever and every
// allocator stalled. (Seen on aarch64 as a hang of test_fork_once: head 1, tail
// 0, the cycle starting.) So the indices only ever grow, and what a late mark
// leaves on the ring is dropped when marking closes instead.
//
//   1. H is not rooted, so it is not marked; but its page also holds a rooted
//      anchor, so the page is scanned.
//   2. A cycle runs. When its tail finds the page processed, H is marked as a
//      mutator's barrier marks it, which puts the page on the ring. A second
//      thread pumps the ring, sees that entry, and holds before claiming it
//      (gc_test_claim_probe, compiled into this target alone:
//      YAFL_GC_CLAIM_PROBE). The cycle finishes without it, and H survives.
//   3. The next cycle starts, and the second thread runs on. It must find
//      nothing to claim, and return.
//   4. At that cycle's final check (YAFL_GC_HANDOFF_PROBE) H is marked again,
//      which puts the page on the ring too late to be scanned. Once marking has
//      closed the ring must be empty: prune may free the page of an entry left
//      there.
//   5. That cycle and one more must finish.
//
// Run with YAFL_THREADS=1; uses gc_debug_manual_mode.

#include "../yafl.h"
#include "../gc_stage.h"
#include <stdio.h>
#include <stdlib.h>
#include <threads.h>
#include <unistd.h>

extern bool   gc_debug_manual_mode;
extern int    gc_debug_stage(void);
extern void   gc_debug_step(void);
extern int    gc_debug_object_state(object_t* o);   // 0 not-heap, 1 live, 2 reclaimed
extern void   gc_test_mutator_mark(object_t* o);
extern void   gc_test_pump_ring(void);
extern size_t gc_test_ring_entries(void);
extern bool   gc_test_page_done(void* page);
extern bool   gc_test_object_seen(object_t* o);

// Mutable: never relocated, so the address stays stable.
struct holder { object_t parent; char pad[9000]; };
static vtable_t holder_vt = {
    .object_size = sizeof(struct holder), .array_el_size = 0,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0, .functions_mask = 0, .array_len_offset = 0,
    .is_mutable = 1, .name = "ring_holder", .implements_array = VTABLE_IMPLEMENTS(0),
};
struct anchor { object_t parent; char pad[64]; };
static vtable_t anchor_vt = {
    .object_size = sizeof(struct anchor), .array_el_size = 0,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0, .functions_mask = 0, .array_len_offset = 0,
    .is_mutable = 1, .name = "ring_anchor", .implements_array = VTABLE_IMPLEMENTS(0),
};

static volatile uintptr_t g_H;   // where the collector does not look
static object_t* g_anchor;       // the rooted object on H's page
static roots_declaration_func_t _prev;
static void _decl(void(*declare)(object_t**)) { _prev(declare); declare(&g_anchor); }
static fun_t _exit_cont;

enum { FIRST_CYCLE, HOLDING, SECOND_CYCLE, LATE_MARKED };
static int g_step;
static _Atomic bool g_seen, g_release, g_pump_done;
static thread_local bool t_is_pumper;
static thrd_t g_pumper;

static void fail(const char* what, int got) {
    fprintf(stderr, "test_gc_ring_across_cycles: FAIL %s (got %d)\n", what, got);
    fflush(stderr);
    abort();
}

static void* page_of(uintptr_t a) { return (void*)(a & ~(uintptr_t)(GC_PAGE_SIZE - 1)); }

static bool wait_for(_Atomic bool* flag, int ms) {
    for (int i = 0; i < ms; ++i) {
        if (atomic_load(flag)) return true;
        usleep(1000);
    }
    return atomic_load(flag);
}

// A mutator's mark of H, its page processed: onto the ring.
static void mark_h(void) {
    if (gc_test_object_seen((object_t*)g_H))
        fail("setup: H was marked before the probe (a stale copy of its address reached the scan)", g_step);
    gc_test_mutator_mark((object_t*)g_H);
    if (gc_test_ring_entries() != 1) fail("setup: the mark did not put H's page on the ring", (int)gc_test_ring_entries());
}

static int pumper_main(void* arg) {
    (void)arg;
    t_is_pumper = true;
    gc_test_pump_ring();
    atomic_store(&g_pump_done, true);
    return 0;
}

// Step 2, on the second thread: an entry seen, and not yet claimed.
void gc_test_claim_probe(void);
void gc_test_claim_probe(void) {
    if (!t_is_pumper || atomic_load(&g_seen)) return;
    atomic_store(&g_seen, true);
    while (!atomic_load(&g_release)) usleep(1000);
}

// Step 2, in the tail.
void gc_test_tail_probe(void);
void gc_test_tail_probe(void) {
    if (g_step != FIRST_CYCLE || !gc_test_page_done(page_of(g_H))) return;
    mark_h();
    g_step = HOLDING;
    if (thrd_create(&g_pumper, pumper_main, NULL) != thrd_success) fail("setup: thrd_create", 0);
    if (!wait_for(&g_seen, 10000)) fail("setup: the second thread never saw the ring's entry", 0);
}

// Step 4, under the pool lock.
void gc_test_handoff_probe(void);
void gc_test_handoff_probe(void) {
    if (g_step != SECOND_CYCLE) return;
    mark_h();
    g_step = LATE_MARKED;
}

static void step(void) {
    int before = g_step;
    gc_debug_step();
    if (before != LATE_MARKED && g_step == LATE_MARKED && gc_test_ring_entries() != 0)
        fail("an entry was left on the ring when marking closed", (int)gc_test_ring_entries());
}

static void start_cycle(void) {
    for (int guard = 0; gc_debug_stage() <= GC_STAGE_START; step())
        if (++guard > 100000) fail("cycle did not start", gc_debug_stage());
}
static void finish_cycle(void) {
    for (int guard = 0; gc_debug_stage() != GC_STAGE_IDLE; step())
        if (++guard > 1000000) fail("cycle did not finish", gc_debug_stage());
}

// Whatever handles H's address does it in a frame of its own, never in
// _entrypoint's, so no copy lingers for the conservative stack scan; scrub()
// overwrites what the frame left, before each cycle that must not find H. Built
// below a gap, as test_gc_pump_window explains.
static void __attribute__((noinline)) build(void) {
    g_H = (uintptr_t)object_create(&holder_vt);
    g_anchor = object_create(&anchor_vt);   // the bump fills H's page first
    if (page_of((uintptr_t)g_anchor) != page_of(g_H)) fail("setup: the anchor is not on H's page", 0);
}

static void __attribute__((noinline)) check_h_survived(void) {
    if (gc_debug_object_state((object_t*)g_H) != 1) fail("H was marked, and reclaimed", 0);
}

static void __attribute__((noinline)) build_below(void) {
    volatile char gap[1024];
    gap[0] = 0;
    build();
    __asm__ volatile("" :: "r"(gap) : "memory");
}

static void __attribute__((noinline)) scrub(void) {
    volatile uintptr_t junk[2048];
    for (int i = 0; i < 2048; ++i) junk[i] = (uintptr_t)(i * 2 + 1);
    __asm__ volatile("" :: "r"(junk[0]), "r"(junk[2047]) : ARCH_CALLEE_SAVED_CLOBBERS);
}

static void _entrypoint(object_t* self, fun_t cont) {
    (void)self; _exit_cont = cont;
    gc_debug_manual_mode = true;
    _prev = add_roots_declaration_func(_decl);
    while (gc_debug_stage() == GC_STAGE_NOT_STARTED) usleep(1000);   // wait for the collector
    while (gc_debug_stage() != GC_STAGE_IDLE) gc_debug_step();

    build_below();
    scrub();

    start_cycle();
    finish_cycle();
    if (g_step != HOLDING) fail("the first cycle's probe did not run", g_step);
    check_h_survived();
    scrub();

    start_cycle();
    g_step = SECOND_CYCLE;
    atomic_store(&g_release, true);
    if (!wait_for(&g_pump_done, 5000))
        fail("a pump from the last cycle claimed an entry that this cycle's ring does not have", 0);
    thrd_join(g_pumper, NULL);
    finish_cycle();
    if (g_step != LATE_MARKED) fail("the second cycle's probe did not run", g_step);

    start_cycle();
    finish_cycle();
    printf("test_gc_ring_across_cycles: OK\n");
    fflush(stdout);
    ((void(*)(object_t*,object_t*))_exit_cont.f)(_exit_cont.o, integer_from_int32(0));
}

int main(void) {
    setenv("YAFL_HEAP_SIZE", "64m", 0);
    thread_start(_entrypoint);
    return 0;
}
