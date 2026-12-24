// Large arrays in a tight heap must not wait for a dwell (object.c,
// gc_dwell_for). An array of many pages needs them together and never moves, and
// the garbage a dwell lets lie takes up the runs it needs: such programs ran out
// of memory more often (#242). So past the goal, a tight heap collects back to
// back while the program allocates arrays that are large against what is free,
// and dwells again once it has long stopped.
//
// Over half of a small heap is held throughout, and the same garbage is dropped
// in each of three phases. What is counted is collections:
//
//   1. no arrays: the dwell past the goal, so few of them
//   2. one array of RUN_PAGES at a time: no dwell, so many more
//   3. no arrays for longer than they are remembered: few again
//
// Run with YAFL_THREADS=1, so that no other worker steps the collector: the
// counts then follow from the rule and not from time.

#include "../yafl.h"
#include "../gc_stage.h"
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

extern int gc_debug_stage(void);
extern size_t memory_total_pages(void);
extern _Atomic(uint64_t) gc_cycle_count;

enum {
    HEAP_PAGES  = 4096,             // 64 MiB
    LIVE_PAGES  = 2300,             // past the goal, half the heap
    CHURN_PAGES = 4 * HEAP_PAGES,   // garbage in each phase
    RUN_PAGES   = 64,               // 1 MiB: large against the 28 MiB free
    ARRAYS      = 32,               // of them, one at a time, in phase 2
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
    .is_mutable = 0, .name = "tight_runs_node", .implements_array = VTABLE_IMPLEMENTS(0),
};
struct bytes { object_t parent; int32_t length; char data[]; };
static vtable_t bytes_vt = {
    .object_size = sizeof(struct bytes), .array_el_size = 1,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0, .functions_mask = 0,
    .array_len_offset = offsetof(struct bytes, length),
    .is_mutable = 0, .name = "tight_runs_bytes", .implements_array = VTABLE_IMPLEMENTS(0),
};

static object_t *_chain, *_array;
static roots_declaration_func_t _prev;
static void _decl(void(*declare)(object_t**)) { _prev(declare); declare(&_chain); declare(&_array); }
static fun_t _exit_cont;

static void hold(int pages) {
    for (int i = 0; i < 2 * pages; ++i) {
        GC_SAFE_POINT();
        struct node* node = (struct node*)object_create(&node_vt);
        GC_STORE_IN(node, node->next, 1, (struct node*)_chain);
        GC_ROOT_STORE(_chain, 1, (object_t*)node);
    }
}

// Drop `pages` of garbage, replacing the array `arrays` times along the way.
static size_t cycles_to_churn(int pages, int arrays) {
    uint64_t before = atomic_load(&gc_cycle_count);
    for (int i = 0; i < 2 * pages; ++i) {
        GC_SAFE_POINT();
        (void)object_create(&node_vt);
        if (arrays != 0 && i % (2 * pages / arrays) == 0) {
            GC_ROOT_STORE(_array, 1, (object_t*)NULL);
            GC_ROOT_STORE(_array, 1, (object_t*)array_create(&bytes_vt, RUN_PAGES * GC_PAGE_SIZE - 1024, false));
        }
    }
    return (size_t)(atomic_load(&gc_cycle_count) - before);
}

static void _entrypoint(object_t* self, fun_t cont) {
    (void)self; _exit_cont = cont;
    while (gc_debug_stage() == GC_STAGE_NOT_STARTED) usleep(1000);   // wait for the collector

    hold(LIVE_PAGES);
    size_t without = cycles_to_churn(CHURN_PAGES, 0);
    size_t with    = cycles_to_churn(CHURN_PAGES, ARRAYS);
    GC_ROOT_STORE(_array, 1, (object_t*)NULL);
    (void)cycles_to_churn(17 * HEAP_PAGES, 0);      // past the 16 heapfuls a run is remembered
    size_t after   = cycles_to_churn(CHURN_PAGES, 0);

    printf("test_gc_tight_runs: %zu collections without arrays, %zu with, %zu long after\n",
           without, with, after);
    fflush(stdout);
    if (with < 2 * without || after * 2 > with) {
        fprintf(stderr, "test_gc_tight_runs: FAIL %s\n",
                with < 2 * without ? "a tight heap dwelt while large arrays were allocated"
                                   : "the arrays were never forgotten");
        fflush(stderr);
        abort();
    }
    printf("test_gc_tight_runs: OK\n");
    fflush(stdout);
    ((void(*)(object_t*,object_t*))_exit_cont.f)(_exit_cont.o, integer_from_int32(0));
}

int main(void) {
    setenv("YAFL_HEAP_SIZE", "64m", 0);
    _prev = add_roots_declaration_func(_decl);
    thread_start(_entrypoint);
    return 0;
}
