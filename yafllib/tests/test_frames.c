// How a suspended function is kept, and goes on (yafl.h, "Suspending, and going
// on"): what a frame is, when it can be used again, and the order in which a
// chain of frames comes back. The frames are made as the compiler's code makes
// them; only their functions are written by hand.

#include "test_framework.h"

typedef struct {
    task_obj_t task;
    int32_t    number;
    int32_t    length;
    object_t*  array[];
} frame_t;

VTABLE_DECLARE_STRUCT(frame_vtable, 16);
static struct frame_vtable _frame_vtable = {
    .object_size              = offsetof(frame_t, array),
    .array_el_size            = sizeof(object_t*),
    .object_pointer_locations = maskof(frame_t, .task.callback.o)
                              | maskof(frame_t, .task.next)
                              | maskof(frame_t, .task.result),
    .array_el_pointer_locations = maskof(object_t*, ),
    .functions_mask           = 0,
    .array_len_offset         = offsetof(frame_t, length),
    .is_mutable               = 1,
    .name                     = "frame",
    .implements_array         = VTABLE_IMPLEMENTS(2, obj_task_obj, obj_task),
};

static frame_t* _new_frame(int32_t length) {
    return frame_new((vtable_t*)&_frame_vtable, length);
}

static int32_t _state(object_t* task) {
    return atomic_load(&((task_t*)task)->state);
}


TEST(a_released_frame_is_the_next_one_made)
    frame_t* first = _new_frame(2);
    first->array[0] = first->array[1] = integer_from_int32(7);
    first->number = 3;
    task_release((object_t*)first);
    frame_t* second = _new_frame(2);
    ASSERT(second == first);
    ASSERT(second->array[0] == NULL && second->array[1] == NULL);
    ASSERT_EQ_I32(second->number, 0);
    ASSERT_EQ_I32(_state((object_t*)second), TASK_PRIVATE);
TEST_END()

TEST(a_frame_of_another_size_does_not_get_it)
    frame_t* small = _new_frame(0);
    task_release((object_t*)small);
    frame_t* large = _new_frame(20);
    ASSERT(large != small);
    ASSERT(_new_frame(0) == small);
TEST_END()

TEST(a_task_that_is_no_frame_is_not_kept)
    object_t* task = task_obj_create(NULL);
    task_release(task);
    ASSERT(object_get_vtable(task) == (vtable_t*)&TASK_OBJ_VTABLE);
TEST_END()

// Then what a frame held may be part of the snapshot, and has to be marked.
TEST(no_frame_is_used_again_while_a_cycle_marks)
    frame_t* frame = _new_frame(1);
    frame_t* kept  = _new_frame(1);
    task_release((object_t*)kept);
    gc_write_barrier_requested = true;
    task_release((object_t*)frame);
    frame_t* made = _new_frame(1);
    gc_write_barrier_requested = false;
    ASSERT(object_get_vtable((object_t*)frame) == (vtable_t*)&_frame_vtable);
    ASSERT(made != frame && made != kept);
    ASSERT(_new_frame(1) == kept);
TEST_END()

// What a function captured must not live as long as its result.
TEST(a_result_nobody_awaits_yet_lets_go_of_the_rest)
    frame_t* frame = _new_frame(1);
    frame->array[0]    = (object_t*)_new_frame(0);
    frame->task.result = integer_from_int32(5);
    atomic_store(&frame->task.state, TASK_PENDING);
    task_finish(NULL, (object_t*)frame);
    ASSERT_EQ_I32(_state((object_t*)frame), TASK_COMPLETE);
    ASSERT(object_get_vtable((object_t*)frame) == (vtable_t*)&TASK_OBJ_VTABLE);
    ASSERT_INT_EQ_I32(frame->task.result, 5);
TEST_END()


// ── a chain, from its leaf ───────────────────────────────────────────────────
//
// Each function adds its number to the result of the one it awaits, and checks
// that it comes back after that one and before the next. A million of them have
// to come back without the C stack growing with them.

enum { DEPTH = 1000000 };

static struct test_results _results;
static fun_t               _continuation;
static int32_t             _came_back;
static bool                _in_order = true;

static object_t* _chain_done(object_t* self, object_t* last) {
    (void)self;
    struct test_results* _r = &_results;
    int64_t sum = 0;
    int overflow;
    sum = int32_from_integer_with_overflow(((task_obj_t*)last)->result, &overflow);
    bool ok = _came_back == DEPTH && _in_order && sum == DEPTH;
    printf("  %-50s %s\n", "a_chain_comes_back_innermost_first", ok ? "OK" : "FAIL");
    ok ? _r->passed++ : _r->failed++;
    PRINT_RESULTS("frames", _r);
    ((void(*)(object_t*, object_t*))_continuation.f)(_continuation.o, integer_from_int32(_r->failed ? 1 : 0));
    return NULL;
}

static void _go_on(object_t* self, object_t* awaited) {
    frame_t* frame = (frame_t*)self;
    _in_order = _in_order && frame->number == _came_back;
    ++_came_back;
    int32_t below = frame->number == 0 ? 0 : int32_from_integer(((task_obj_t*)awaited)->result);
    if (frame->number != 0)
        task_release(awaited);
    GC_STORE_IN(frame, frame->task.result, 1, integer_from_int32(below + 1));
    task_finish(NULL, self);
}

static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self;
    _continuation = continuation;
    struct test_results* _r = &_results;
    test_a_released_frame_is_the_next_one_made(_r);
    test_a_frame_of_another_size_does_not_get_it(_r);
    test_a_task_that_is_no_frame_is_not_kept(_r);
    test_no_frame_is_used_again_while_a_cycle_marks(_r);
    test_a_result_nobody_awaits_yet_lets_go_of_the_rest(_r);

    object_t* awaited = TASK_UNTAG(future_yield(NULL));
    for (int32_t number = 0; number < DEPTH; ++number) {
        frame_t* frame = _new_frame(1);
        frame->number = number;
        task_suspend(awaited, (fun_t){ .f = (void*)_go_on, .o = (object_t*)frame });
        awaited = (object_t*)frame;
    }
    task_on_complete(awaited, (fun_t){ .f = (void*)_chain_done, .o = NULL });
}

int main(void) {
    thread_start(_entrypoint);
    return 0;
}
