// The order one worker runs its tasks in (YAFL_THREADS=1, set by CMake, so that
// nothing is stolen): the newest first, and before any of them the caller a
// finished task resumes. Enough tasks are posted that the queue has to grow.

#include "test_framework.h"

#define TASKS 1000   // more than a queue starts with room for

static struct test_results _results;
static fun_t               _continuation;
static int32_t             _next = TASKS;   // the task expected to run next
static bool                _resumed = false;

static void _expect(const char* name, bool holds) {
    printf("  %-50s %s\n", name, holds ? "OK" : "FAIL");
    if (holds) _results.passed++; else _results.failed++;
}

static void _post(object_t* number, void* callback) {
    object_t* task = task_create(NULL);
    task_on_complete(task, (fun_t){ .f = callback, .o = number });
    thread_work_post(task);
}

static object_t* _resume(object_t* self, object_t* completed) {
    (void)self; (void)completed;
    _resumed = true;
    return NULL;
}

static object_t* _run(object_t* number, object_t* completed) {
    (void)completed;
    int32_t ran = int32_from_integer(number);
    if (ran != _next - 1) {
        printf("  FAIL: task %d ran where %d was due\n", ran, _next - 1);
        _results.failed++;
    }
    _next = ran;
    if (ran == TASKS - 1) {
        // Completed, its caller goes ahead of the tasks waiting.
        object_t* task = task_create(NULL);
        task_on_complete(task, (fun_t){ .f = (void*)_resume, .o = NULL });
        task_complete(task);
    } else if (ran == TASKS - 2) {
        _expect("resumed_caller_runs_next", _resumed);
    } else if (ran == 0) {
        _expect("newest_task_runs_first", _results.failed == 0);
        PRINT_RESULTS("task order", &_results);
        ((void(*)(object_t*,object_t*))_continuation.f)(_continuation.o, integer_from_int32(_results.failed ? 1 : 0));
    }
    return NULL;
}

static void _entrypoint(object_t* self, fun_t continuation) {
    (void)self;
    _continuation = continuation;
    for (int32_t number = 0; number < TASKS; ++number)
        _post(integer_from_int32(number), (void*)_run);
}

int main(void) {
    thread_start(_entrypoint);
}
