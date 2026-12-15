// Deterministic test of the deadlock check (lazy.c, lazy_deadlock_check) over
// tasks and frames built by hand, shaped as the compiled code leaves them.
//
// A frame is an async state object (a type named `...$state`) whose second
// word is its own task; the frame of a stub's initialiser is told by the
// function that resumes it, registered as a holder. A stub's waiters are
// parked by the real lazy_acquire.
//
//   cycle        a waiter's frame awaits the very task whose holder will
//                complete the waiter: found
//   across       two stubs, each held by a flow that waits on the other:
//                found, through the waiters of both
//   waiting      the same waiter, but the task its frame awaits depends on
//                nothing: not found
//   not a holder a frame that merely holds the stub does not release it: not
//                found
//   bounded      completed waiters do not stay on the registry
//   lost race    a waiter the holder's release beat to the gate is never
//                registered, so it cannot stay there pending for good

#include "../yafl.h"
#include <stdio.h>
#include <stdlib.h>

typedef struct {
    object_t parent;
    object_t* my_task;
    object_t* stub;      // the stub a holder frame holds
} frame_t;

VTABLE_DECLARE_STRUCT(frame_vtable, 0);
static struct frame_vtable FRAME_VTABLE = {
    .object_size              = sizeof(frame_t),
    .object_pointer_locations = maskof(frame_t, .my_task) | maskof(frame_t, .stub),
    .is_mutable               = 1,
    .name                     = "fake$state",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

VTABLE_DECLARE_STRUCT(stub_vtable, 0);
static struct stub_vtable STUB_VTABLE = {
    .object_size              = sizeof(lazy_thunk_t),
    .object_pointer_locations = maskof(lazy_thunk_t, .flag) | maskof(lazy_thunk_t, .closure.o),
    .is_mutable               = 1,
    .name                     = "Lazy$fake",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};

static void holder_resume(object_t* frame, object_t* task) { (void)frame; (void)task; }
static void other_resume(object_t* frame, object_t* task)  { (void)frame; (void)task; }
static const void* const HOLDERS[1] = { (const void*)holder_resume };

static int cycles_found;
static int cycle_length;
void lazy_test_deadlock_probe(int length) { cycles_found++; cycle_length = length; }

// Armed by a test: release this gate in the window before the waiter is queued.
static object_t* release_before_enqueue;
void lazy_test_before_enqueue(object_t* flag_field) {
    if (release_before_enqueue != flag_field) return;
    release_before_enqueue = NULL;
    lazy_release(NULL, flag_field);
}

static roots_declaration_func_t previous_roots;
static object_t* _roots[64];
static int       _root_count;
static void declare_test_roots(void(*declare)(object_t**)) {
    previous_roots(declare);
    for (int index = 0; index < _root_count; ++index) declare(&_roots[index]);
}
static object_t* keep(object_t* object) { _roots[_root_count++] = object; return object; }

static void fail(const char* what) {
    fprintf(stderr, "test_lazy_deadlock: FAIL %s\n", what);
    fflush(stderr);
    abort();
}

static lazy_thunk_t* new_stub(void)    { return (lazy_thunk_t*)keep(object_create((vtable_t*)&STUB_VTABLE)); }
static frame_t* new_frame(void)        { return (frame_t*)keep(object_create((vtable_t*)&FRAME_VTABLE)); }
static task_t* new_task(void)          { return (task_t*)keep(task_create(NULL)); }

// A waiter on `stub`, held by someone else, whose continuation is `frame`.
static task_t* park(lazy_thunk_t* stub, frame_t* frame, void(*resume)(object_t*, object_t*)) {
    object_t* waiter = lazy_acquire(NULL, (object_t*)&stub->flag);
    if (!PTR_IS_TASK(waiter)) fail("the stub was not held");
    task_t* task = (task_t*)TASK_UNTAG(waiter);
    task_on_complete((object_t*)task, (fun_t){ .f = resume, .o = (object_t*)frame });
    return task;
}

// `holder` holds `stub` and is waiting on `closure`'s task.
static void hold(lazy_thunk_t* stub, frame_t* holder, task_t* closure) {
    if (lazy_acquire(NULL, (object_t*)&stub->flag) != NULL) fail("the stub was held already");
    holder->stub = (object_t*)stub;
    task_on_complete((object_t*)closure, (fun_t){ .f = holder_resume, .o = (object_t*)holder });
}

// Free every task the scenario parked, so the next check does not see them.
static void finish(task_t** tasks, int count) {
    for (int index = 0; index < count; ++index) task_complete((object_t*)tasks[index]);
}

static int cycles_a_check_finds(void) {
    cycles_found = 0;
    lazy_deadlock_check();
    return cycles_found;
}

static void test_cycle(void) {
    lazy_thunk_t* stub = new_stub();
    frame_t* holder = new_frame();
    task_t* closure = new_task();
    hold(stub, holder, closure);
    // The closure's frame forces the stub: it awaits the waiter, and is the
    // frame whose task (`closure`) the holder awaits.
    frame_t* forcing = new_frame();
    forcing->my_task = (object_t*)closure;
    task_t* waiter = park(stub, forcing, other_resume);
    if (cycles_a_check_finds() == 0) fail("cycle: a stub that waits for itself was not found");
    if (cycle_length != 1) fail("cycle: the cycle is not the one stub");
    finish(&waiter, 1);
}

static void test_across(void) {
    lazy_thunk_t* first = new_stub();
    lazy_thunk_t* second = new_stub();
    frame_t* first_holder = new_frame();
    frame_t* second_holder = new_frame();
    task_t* first_closure = new_task();
    task_t* second_closure = new_task();
    hold(first, first_holder, first_closure);
    hold(second, second_holder, second_closure);
    // The first's closure forces the second, and the second's the first.
    frame_t* inside_first = new_frame();  inside_first->my_task = (object_t*)first_closure;
    frame_t* inside_second = new_frame();  inside_second->my_task = (object_t*)second_closure;
    task_t* waiting_on_second = park(second, inside_first, other_resume);
    if (cycles_a_check_finds() != 0) fail("across: found before the cycle was closed");
    task_t* waiting_on_first = park(first, inside_second, other_resume);
    if (cycles_a_check_finds() == 0) fail("across: two stubs that wait for each other were not found");
    if (cycle_length != 2) fail("across: the cycle is not the two stubs");
    task_t* both[2] = { waiting_on_first, waiting_on_second };
    finish(both, 2);
}

static void test_waiting(void) {
    lazy_thunk_t* stub = new_stub();
    frame_t* holder = new_frame();
    task_t* closure = new_task();
    hold(stub, holder, closure);
    // The forcing frame awaits a task nothing depends on the stub for.
    frame_t* unrelated = new_frame();
    unrelated->my_task = (object_t*)new_task();
    task_t* waiter = park(stub, unrelated, other_resume);
    if (cycles_a_check_finds() != 0) fail("waiting: a wait on a slow stub was reported");
    finish(&waiter, 1);
}

static void test_not_a_holder(void) {
    lazy_thunk_t* stub = new_stub();
    frame_t* holder = new_frame();
    task_t* closure = new_task();
    hold(stub, holder, closure);
    // A frame that holds the stub, as a caller does, but is not its holder:
    // it awaits the closure's task all the same.
    frame_t* caller = new_frame();
    caller->stub = (object_t*)stub;
    caller->my_task = (object_t*)new_task();
    task_t* other = new_task();
    task_on_complete((object_t*)other, (fun_t){ .f = other_resume, .o = (object_t*)caller });
    frame_t* forcing = new_frame();
    forcing->my_task = (object_t*)other;
    task_t* waiter = park(stub, forcing, other_resume);
    if (cycles_a_check_finds() != 0) fail("not a holder: a frame that merely holds the stub was taken for its holder");
    finish(&waiter, 1);
}

// A program whose workers never go idle never runs a check: the registry must
// not keep every waiter that ever parked.
extern int lazy_test_registry_size(void);
static void test_registry_is_bounded(void) {
    lazy_thunk_t* stub = new_stub();
    frame_t* holder = new_frame();
    hold(stub, holder, new_task());
    for (int count = 0; count < 5000; ++count) {
        object_t* waiter = lazy_acquire(NULL, (object_t*)&stub->flag);
        if (!PTR_IS_TASK(waiter)) fail("registry: the stub was not held");
        task_complete(TASK_UNTAG(waiter));
    }
    if (lazy_test_registry_size() > 2 * 1024) fail("registry: completed waiters were never unlinked");
}

static void test_lost_race(void) {
    lazy_thunk_t* stub = new_stub();
    hold(stub, new_frame(), new_task());
    int before = lazy_test_registry_size();
    release_before_enqueue = (object_t*)&stub->flag;
    if (lazy_acquire(NULL, (object_t*)&stub->flag) != NULL) fail("lost race: a released gate did not let the caller on");
    if (lazy_test_registry_size() != before) fail("lost race: a waiter never queued was registered");
}

static fun_t exit_continuation;
static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self; exit_continuation = continuation;
    lazy_register_holders(HOLDERS, 1);
    test_cycle();
    test_across();
    test_waiting();
    test_not_a_holder();
    test_registry_is_bounded();
    test_lost_race();
    printf("test_lazy_deadlock: OK\n");
    fflush(stdout);
    ((void(*)(object_t*,object_t*))exit_continuation.f)(exit_continuation.o, integer_from_int32(0));
}

int main(void) {
    previous_roots = add_roots_declaration_func(declare_test_roots);
    thread_start(_entrypoint);
    return 0;
}
