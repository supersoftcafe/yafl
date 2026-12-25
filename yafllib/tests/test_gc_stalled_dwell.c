// An allocator stalled in the reserve gate opens the next cycle itself: it does
// not wait for the dwell (#242).
//
// The dwell counts pages allocated, and a stalled allocator allocates none, so
// a dwell that held it would never end. The gate gave up instead, after four
// million steps, and handed out the reserve with the heap full of garbage.
//
//   1. Allocate GARBAGE_PERCENT of the heap and drop it: too little for the
//      collector to have started a cycle of its own.
//   2. Ask for one array of nearly all that is left. There is room for it, but
//      only in the reserve, so the allocator must stall until garbage has been
//      collected in its place.
//
// The dwell is set beyond the ceiling, so no count of pages ends it. Run with
// YAFL_THREADS=1: there is no other thread to open the cycle.

#include "../yafl.h"
#include "../gc_stage.h"
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

extern int    gc_debug_stage(void);
extern size_t memory_count(void);
extern size_t memory_total_pages(void);

enum {
    GARBAGE_PERCENT = 40,
    RESERVE = 256,   // pages the gate keeps back in this heap (gc_page_alloc)
};

// Over half a page, so each has a page of its own.
struct fill { object_t parent; char pad[12 * 1024 - sizeof(object_t)]; };
static vtable_t fill_vt = {
    .object_size = sizeof(struct fill), .array_el_size = 0,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0, .functions_mask = 0, .array_len_offset = 0,
    .is_mutable = 0, .name = "stalled_dwell_fill", .implements_array = VTABLE_IMPLEMENTS(0),
};
struct bytes { object_t parent; int32_t length; char data[]; };
static vtable_t bytes_vt = {
    .object_size = sizeof(struct bytes), .array_el_size = 1,
    .object_pointer_locations = 0,
    .array_el_pointer_locations = 0, .functions_mask = 0,
    .array_len_offset = offsetof(struct bytes, length),
    .is_mutable = 0, .name = "stalled_dwell_bytes", .implements_array = VTABLE_IMPLEMENTS(0),
};

static void __attribute__((noinline)) drop(size_t pages) {
    for (size_t i = 0; i < pages; ++i) {
        volatile object_t* garbage = object_create(&fill_vt);
        (void)garbage;
    }
}

static void _entrypoint(object_t* self, fun_t cont) {
    (void)self;
    while (gc_debug_stage() == GC_STAGE_NOT_STARTED) usleep(1000);   // wait for the collector

    size_t total = memory_total_pages();
    drop(total * GARBAGE_PERCENT / 100);
    size_t before = memory_count(), array_pages = total - before - RESERVE / 4;

    int32_t length = (int32_t)((array_pages - 1) * GC_PAGE_SIZE);
    struct bytes* array = (struct bytes*)array_create(&bytes_vt, length, false);
    array->data[length - 1] = 1;

    size_t after = memory_count();
    printf("test_gc_stalled_dwell: %zu pages in use of %zu, all garbage; then an array of %zu: %zu in use\n",
           before, total, array_pages, after);
    if (after > total - RESERVE) {
        fprintf(stderr, "test_gc_stalled_dwell: FAIL the array came out of the reserve, "
                        "with no garbage collected for it\n");
        abort();
    }
    printf("test_gc_stalled_dwell: OK\n");
    fflush(stdout);
    ((void(*)(object_t*,object_t*))cont.f)(cont.o, integer_from_int32(0));
}

int main(void) {
    setenv("YAFL_HEAP_SIZE", "64m", 1);
    setenv("YAFL_GC_IDLE_PAGES", "1000000000", 1);
    thread_start(_entrypoint);
    return 0;
}
