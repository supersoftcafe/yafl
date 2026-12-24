// The heap goal and the dwell (object.c, THE HEAP GOAL): how far the heap
// grows before the collector works harder follows what is live, whatever
// YAFL_HEAP_SIZE allows (#242).
//
//   1. The rules as arithmetic: gc_heap_goal_for, gc_goal_percent_for and
//      gc_dwell_for. And what they promise together: a bigger ceiling never
//      means more collecting.
//   2. A program holds LIVE_PAGES and allocates garbage without end, under a
//      ceiling of sixteen times that. Its pages in use must stay under twice
//      the goal. The goal was half the ceiling, and it grew to that.
//   3. The same program under a ceiling of one and a half times what it holds
//      (test_gc_heap_goal_small: YAFL_HEAP_SIZE=48m), so its live data alone is
//      past the goal. It must not be collected without pause: there is still a
//      dwell. There was none.
//
// The dwell within the goal is set beyond any ceiling, so what opens each
// cycle is the goal and nothing else, and the outcome rests on counts of pages
// and cycles, not on time. Run with YAFL_THREADS=1, so that no other worker
// steps the collector.

#include "../yafl.h"
#include "../gc_stage.h"
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

extern size_t   gc_heap_goal_for(size_t live, size_t floor, size_t ceiling, unsigned percent);
extern unsigned gc_goal_percent_for(uint64_t traced, uint64_t allocated, unsigned least, unsigned most);
extern uint64_t gc_dwell_for(size_t used, size_t goal, size_t ceiling, size_t run, uint64_t longest);
extern unsigned gc_pace_rate_for(size_t used, size_t total, unsigned base);
extern int      gc_debug_stage(void);
extern size_t   memory_count(void);
extern size_t   memory_total_pages(void);
extern _Atomic(uint64_t) gc_cycle_count;

static void fail(const char* what, size_t got, size_t want) {
    fprintf(stderr, "test_gc_heap_goal: FAIL %s: %zu, want %zu\n", what, got, want);
    fflush(stderr);
    abort();
}

// ── 1. The arithmetic ────────────────────────────────────────────────────────

static void expect_goal(size_t live, size_t floor, size_t ceiling, unsigned percent, size_t want) {
    size_t got = gc_heap_goal_for(live, floor, ceiling, percent);
    if (got != want) {
        fprintf(stderr, "goal(live=%zu, floor=%zu, ceiling=%zu, percent=%u)\n",
                live, floor, ceiling, percent);
        fail("the goal", got, want);
    }
}
static void expect_percent(uint64_t traced, uint64_t allocated, unsigned least, unsigned most, unsigned want) {
    unsigned got = gc_goal_percent_for(traced, allocated, least, most);
    if (got != want) {
        fprintf(stderr, "percent(traced=%zu, allocated=%zu, least=%u, most=%u)\n",
                (size_t)traced, (size_t)allocated, least, most);
        fail("the goal's percentage", got, want);
    }
}
static void expect_dwell(size_t used, size_t goal, size_t ceiling, size_t run, uint64_t longest, uint64_t want) {
    uint64_t got = gc_dwell_for(used, goal, ceiling, run, longest);
    if (got != want) {
        fprintf(stderr, "dwell(used=%zu, goal=%zu, ceiling=%zu, run=%zu, longest=%zu)\n",
                used, goal, ceiling, run, (size_t)longest);
        fail("the dwell", (size_t)got, (size_t)want);
    }
}

static void check_arithmetic(void) {
    const size_t floor = 32768, big = 1u << 20;   // 512 MiB and 16 GiB of 16 KiB pages

    // The floor, for a program with little live, and where it gives way.
    expect_goal(0, floor, big, 125, floor);
    expect_goal(26214, floor, big, 125, floor);
    expect_goal(26216, floor, big, 125, floor + 2);
    // Past it, the percentage of what is live, the same under any ceiling.
    expect_goal(80000, floor, big, 125, 100000);
    expect_goal(80000, floor, 2 * big, 125, 100000);
    expect_goal(80000, floor, big, 150, 120000);
    // Never past half the ceiling: a large live set, a small heap, none yet.
    expect_goal(80000, floor, 131072, 125, 65536);
    expect_goal(0, floor, 4096, 125, 2048);
    expect_goal(0, floor, 0, 125, 0);
    // 0 is half the ceiling whatever is live.
    expect_goal(80000, floor, big, 0, big / 2);
    expect_goal(0, floor, big, 0, big / 2);

    // The percentage: one more than 100 for each object traced per page allocated.
    expect_percent(60999, 1000, 125, 200, 160);
    // Not under the least, for a program that traces little, nor before the first cycle.
    expect_percent(0, 1000, 125, 200, 125);
    expect_percent(25999, 1000, 125, 200, 125);
    expect_percent(26000, 1000, 125, 200, 126);
    expect_percent(0, 0, 125, 200, 125);
    // Nor over the most, for one that traces a lot.
    expect_percent(100000, 1000, 125, 200, 200);
    expect_percent(UINT64_MAX, 1, 125, 200, 200);
    // YAFL_GC_HEAP_GOAL sets both, 0 included.
    expect_percent(60000, 1000, 150, 150, 150);
    expect_percent(60000, 1000, 0, 0, 0);

    // The whole dwell up to the goal, whatever the arrays.
    const size_t goal = 32768, tight = 65536;   // a goal that is half the ceiling
    expect_dwell(0, goal, big, 0, 4096, 4096);
    expect_dwell(32767, goal, tight, 8192, 4096, 4096);
    // A quarter of it past the goal, while an eighth of the room covers that.
    expect_dwell(32768, goal, big, 0, 4096, 1024);
    expect_dwell(65536 - 8192, goal, big, 0, 4096, 1024);
    // Then less as the room goes, and none at twice the goal or past it.
    expect_dwell(65536 - 4096, goal, big, 0, 4096, 512);
    expect_dwell(65535, goal, big, 0, 4096, 0);
    expect_dwell(65536, goal, big, 0, 4096, 0);
    expect_dwell(90000, goal, big, 0, 4096, 0);
    // A tight heap dwells too, until an array is over 1/128 of the free pages.
    expect_dwell(40000, goal, tight, 0, 4096, 1024);
    expect_dwell(40000, goal, tight, 199, 4096, 1024);
    expect_dwell(40000, goal, tight, 200, 4096, 0);
    // A roomy one has room for its arrays.
    expect_dwell(40000, goal, big, 8192, 4096, 1024);
    // No goal yet (no heap): no dwell to work out.
    expect_dwell(0, 0, 0, 0, 4096, 0);
}

// For the same live data and the same pages in use, raise the ceiling step by
// step from 16 MiB to 1 TiB. The goal must never fall, the dwell never shorten
// and the rate never rise. Otherwise a program could be given more memory and
// spend more time collecting it.
static void check_a_bigger_heap_is_never_collected_harder(unsigned percent, size_t run) {
    const size_t floor = 32768, first = 1024, last = (size_t)1 << 26;
    for (size_t live = 0; live <= last; live += live / 2 + 1)
        for (size_t used = 0; used <= last; used += used / 4 + 1) {
            size_t   goal  = 0;
            uint64_t dwell = 0;
            unsigned rate  = UINT_MAX;
            for (size_t ceiling = first; ceiling <= last; ceiling += ceiling / 8) {
                size_t   next_goal  = gc_heap_goal_for(live, floor, ceiling, percent);
                uint64_t next_dwell = gc_dwell_for(used, next_goal, ceiling, run, 4096);
                unsigned next_rate  = gc_pace_rate_for(used, 2 * next_goal, 6);
                if (next_goal < goal || next_dwell < dwell || next_rate > rate) {
                    fprintf(stderr, "test_gc_heap_goal: FAIL a ceiling of %zu is collected harder than a smaller one\n"
                            "live=%zu, used=%zu, percent=%u, run=%zu: goal %zu to %zu, dwell %zu to %zu, rate %u to %u\n",
                            ceiling, live, used, percent, run, goal, next_goal, (size_t)dwell, (size_t)next_dwell,
                            rate, next_rate);
                    abort();
                }
                goal = next_goal; dwell = next_dwell; rate = next_rate;
            }
        }
}

// ── 2, 3. A heap that stays near what it holds ───────────────────────────────

enum {
    LIVE_PAGES  = 2048,    // 32 MiB, held throughout
    CHURN_PAGES = 24576,   // 384 MiB, allocated and dropped
    GOAL_FLOOR  = 256,     // well below what is live, so the goal follows that
};

// Two to a page (a page holds SLOTS_PER_PAGE slots), so a page of them is
// full and never compacted.
struct node {
    object_t parent;
    struct node* next;
    char pad[SLOTS_PER_PAGE / 2 * GC_SLOT_SIZE - sizeof(object_t) - sizeof(struct node*)];
};
static vtable_t node_vt = {
    .object_size = sizeof(struct node), .array_el_size = 0,
    .object_pointer_locations = maskof(struct node, .next),
    .array_el_pointer_locations = 0, .functions_mask = 0, .array_len_offset = 0,
    .is_mutable = 0, .name = "heap_goal_node", .implements_array = VTABLE_IMPLEMENTS(0),
};

static object_t*                _live;
static roots_declaration_func_t _prev;
static void _decl(void(*declare)(object_t**)) { _prev(declare); declare(&_live); }
static fun_t _exit_cont;

static void _entrypoint(object_t* self, fun_t cont) {
    (void)self; _exit_cont = cont;
    while (gc_debug_stage() == GC_STAGE_NOT_STARTED) usleep(1000);   // wait for the collector

    for (int i = 0; i < 2 * LIVE_PAGES; ++i) {
        GC_SAFE_POINT();
        struct node* node = (struct node*)object_create(&node_vt);
        GC_STORE_IN(node, node->next, 1, (struct node*)_live);
        GC_ROOT_STORE(_live, 1, (object_t*)node);
    }

    size_t peak = 0;
    uint64_t cycles = atomic_load(&gc_cycle_count);
    for (int i = 0; i < 2 * CHURN_PAGES; ++i) {
        GC_SAFE_POINT();
        (void)object_create(&node_vt);
        size_t used = memory_count();
        if (used > peak) peak = used;
    }
    cycles = atomic_load(&gc_cycle_count) - cycles;

    size_t ceiling = memory_total_pages(), most = CHURN_PAGES / 64;
    size_t goal = gc_heap_goal_for(LIVE_PAGES, GOAL_FLOOR, ceiling, 125);
    printf("test_gc_heap_goal: %d pages live, a ceiling of %zu, a goal of %zu: peak in use %zu, %zu cycles\n",
           LIVE_PAGES, ceiling, goal, peak, (size_t)cycles);
    if (peak < LIVE_PAGES) fail("live data was freed: peak in use", peak, LIVE_PAGES);
    if (peak > 2 * goal) fail("the heap outgrew twice its goal: peak in use", peak, 2 * goal);
    if (cycles > most) fail("no dwell between cycles: cycles", (size_t)cycles, most);
    printf("test_gc_heap_goal: OK\n");
    fflush(stdout);
    ((void(*)(object_t*,object_t*))_exit_cont.f)(_exit_cont.o, integer_from_int32(0));
}

int main(void) {
    char floor[16];
    snprintf(floor, sizeof floor, "%d", GOAL_FLOOR);
    check_arithmetic();
    for (unsigned percent = 125; percent <= 200; percent += 75)
        for (size_t run = 0; run <= 16384; run = run * 32 + 16)
            check_a_bigger_heap_is_never_collected_harder(percent, run);
    setenv("YAFL_HEAP_SIZE", "512m", 0);
    setenv("YAFL_GC_HEAP_GOAL_FLOOR", floor, 1);
    setenv("YAFL_GC_IDLE_PAGES", "1000000000", 1);   // only the goal opens a cycle
    _prev = add_roots_declaration_func(_decl);
    thread_start(_entrypoint);
    return 0;
}
