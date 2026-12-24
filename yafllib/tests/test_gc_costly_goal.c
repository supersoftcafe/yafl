// The heap goal must give more room to a program whose collections are costly
// (object.c, gc_goal_percent_for). A goal a quarter above what is live saves
// memory for a little more tracing. That suits a program that traces little for
// what it allocates; one whose live data is large and keeps changing traces a
// lot, and paid for the tight goal with half as much tracing again (#242).
//
// The program is a table of small objects, LIVE_PAGES of them, one after another
// replaced at random (from a fixed seed) by a new one. Nearly all it allocates is
// traced, and its pages go sparse as the objects on them are replaced, so the
// collector is for ever moving what is left. In a roomy heap it must stay within
// its goal, and so have the whole dwell before each collection: no more of them
// than one for each DWELL pages. Past the goal the dwell is a quarter as long,
// and there were more.
//
// Run with YAFL_THREADS=1, so that no other worker steps the collector: the
// count then follows from the rule and not from time.

#include "../yafl.h"
#include "../gc_stage.h"
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

extern int gc_debug_stage(void);
extern _Atomic(uint64_t) gc_alloc_clock;
extern _Atomic(uint64_t) gc_cycle_count;

enum {
    LIVE_PAGES   = 2048,             // 32 MiB
    DWELL        = 1024,             // YAFL_GC_IDLE_PAGES
    WARM_PAGES   = 4 * LIVE_PAGES,   // allocated before the count starts
    TEST_PAGES   = 8 * LIVE_PAGES,   // allocated while it runs
    OBJECT_SIZE  = 64,
    BLOCK_SLOTS  = 1024,             // the table is in blocks, each half a page
    BLOCKS       = LIVE_PAGES * (SLOTS_PER_PAGE * GC_SLOT_SIZE / OBJECT_SIZE) / BLOCK_SLOTS,
};

struct small { object_t parent; char pad[OBJECT_SIZE - sizeof(object_t)]; };
static vtable_t small_vt = {
    .object_size = sizeof(struct small), .array_el_size = 0,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0, .functions_mask = 0, .array_len_offset = 0,
    .is_mutable = 0, .name = "costly_goal_small", .implements_array = VTABLE_IMPLEMENTS(0),
};
struct block { object_t parent; int32_t length; object_t* slot[]; };
static vtable_t block_vt = {
    .object_size = offsetof(struct block, slot[0]), .array_el_size = sizeof(object_t*),
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 1, .functions_mask = 0,
    .array_len_offset = offsetof(struct block, length),
    .is_mutable = 1, .name = "costly_goal_block", .implements_array = VTABLE_IMPLEMENTS(0),
};

static object_t* _blocks[BLOCKS];
static roots_declaration_func_t _prev;
static void _decl(void(*declare)(object_t**)) {
    _prev(declare);
    for (int i = 0; i < BLOCKS; ++i) declare(&_blocks[i]);
}
static fun_t _exit_cont;

// Replace the table's objects, at random, until `pages` more have been allocated.
static void replace(uint64_t pages) {
    static uint64_t random = 88172645463325252ull;
    uint64_t until = atomic_load(&gc_alloc_clock) + pages;
    while (atomic_load(&gc_alloc_clock) < until) {
        GC_SAFE_POINT();
        object_t* small = object_create(&small_vt);
        random ^= random << 13; random ^= random >> 7; random ^= random << 17;
        int at = (int)(random % (BLOCKS * BLOCK_SLOTS));
        struct block* block = (struct block*)_blocks[at / BLOCK_SLOTS];
        GC_STORE_MUTABLE_IN(block, block->slot[at % BLOCK_SLOTS], 1, small);
    }
}

static void _entrypoint(object_t* self, fun_t cont) {
    (void)self; _exit_cont = cont;
    while (gc_debug_stage() == GC_STAGE_NOT_STARTED) usleep(1000);   // wait for the collector

    for (int i = 0; i < BLOCKS; ++i) {
        GC_SAFE_POINT();
        GC_ROOT_STORE(_blocks[i], 1, (object_t*)array_create(&block_vt, BLOCK_SLOTS, false));
    }
    replace(LIVE_PAGES + WARM_PAGES);

    uint64_t before = atomic_load(&gc_cycle_count);
    replace(TEST_PAGES);
    size_t cycles = (size_t)(atomic_load(&gc_cycle_count) - before), most = TEST_PAGES / DWELL + 1;
    printf("test_gc_costly_goal: %zu collections, at most %zu with the whole dwell before each\n",
           cycles, most);
    fflush(stdout);
    if (cycles > most) {
        fprintf(stderr, "test_gc_costly_goal: FAIL a costly program was held to a tight goal\n");
        fflush(stderr);
        abort();
    }
    printf("test_gc_costly_goal: OK\n");
    fflush(stdout);
    ((void(*)(object_t*,object_t*))_exit_cont.f)(_exit_cont.o, integer_from_int32(0));
}

int main(void) {
    setenv("YAFL_HEAP_SIZE", "1g", 0);
    setenv("YAFL_GC_HEAP_GOAL_FLOOR", "256", 0);   // far below what is live, so the goal follows that
    setenv("YAFL_GC_IDLE_PAGES", "1024", 0);       // DWELL
    setenv("YAFL_GC_STEP_PAGES", "24", 0);         // quick collections, so that the dwell is most of what is
                                                   // allocated from one to the next
    _prev = add_roots_declaration_func(_decl);
    thread_start(_entrypoint);
    return 0;
}
