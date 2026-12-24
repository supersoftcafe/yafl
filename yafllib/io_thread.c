#include "yafl.h"
#include "io_internal.h"

#include <pthread.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <spawn.h>
#include <poll.h>
#include <fcntl.h>

extern char** environ;

#define IO_THREAD_COUNT 4


// IO_JOB_VTABLE.  is_mutable=1 keeps the page from being compacted, and
// every GC-pointer field on the job is listed in the mask. Its links to other
// jobs are not: each job is a root in its own right while it is linked.
HIDDEN struct io_job_vtable IO_JOB_VTABLE = {
    .object_size              = offsetof(io_job_t, path),
    .array_el_size            = 1,
    .object_pointer_locations = maskof(io_job_t, .task.callback.o)
                              | maskof(io_job_t, .task.next)
                              | maskof(io_job_t, .task.result.head)
                              | maskof(io_job_t, .io)
                              | maskof(io_job_t, .fs_aux)
                              | maskof(io_job_t, .dir)
                              | maskof(io_job_t, .spawn),
    .array_el_pointer_locations = 0,
    .functions_mask           = 0,
    .array_len_offset         = offsetof(io_job_t, length),
    .is_mutable               = 1,
    .name                     = "io_job",
    .implements_array         = VTABLE_IMPLEMENTS(0),
};


// ── the queue ────────────────────────────────────────────────────────────────
//
// One lock covers the queue to the IO threads and the list of jobs in flight.
//
// A job handed over must stay reachable, but its references otherwise leave the
// GC's view: the queue, the list of jobs done and the IO threads' stacks are
// not scanned. So every job is held in a doubly-linked list until its finisher
// has run, and the list is a GC root. Only worker threads change that list, so
// the collector's worker-thread-only invariants hold; the lock serialises them
// and the root walk. The IO threads, which must not touch GC state, only ever
// move plain pointers around here.
//
// An IO thread that runs out of jobs LOOKS for another for a moment before it
// sleeps, as a worker does (_rest, thread.c), so that a program which asks one
// thing after another need not wake a thread for each. One of them looks at a
// time. A thread that is woken counts as looking from the moment it is told to
// wake, so that the jobs which arrive meanwhile wake nobody else; it wakes the
// next one itself if it finds more than it can take.
//
// The one that fell asleep last is woken first. What it needs is likely to be in
// the cache still, and it alone can learn from what came of its looking
// (thread_slept).
static pthread_mutex_t _io_lock = PTHREAD_MUTEX_INITIALIZER;
static io_job_t*       _io_queue_head = NULL;   // also read without the lock, by a thread that looks
static io_job_t*       _io_queue_tail = NULL;
static io_job_t*       _io_in_flight_head = NULL;
static bool            _io_looking = false;

typedef struct {
    pthread_cond_t cond;
    bool           woken;
} io_thread_t;

static io_thread_t  _io_threads[IO_THREAD_COUNT];
static io_thread_t* _io_asleep[IO_THREAD_COUNT];   // a stack
static int32_t      _io_asleep_count = 0;

HIDDEN _Atomic(int32_t) io_jobs_in_flight = 0;

// Under the lock: the thread to signal once the caller has let go of it, or NULL.
static io_thread_t* _io_wake_one(void) {
    if (_io_queue_head == NULL || _io_asleep_count == 0 || _io_looking)
        return NULL;
    io_thread_t* thread = _io_asleep[--_io_asleep_count];
    _io_looking = thread->woken = true;
    return thread;
}

HIDDEN void _io_enqueue(io_job_t* job) {
    job->next      = NULL;
    job->root_prev = NULL;
    atomic_fetch_add_explicit(&io_jobs_in_flight, 1, memory_order_relaxed);
    pthread_mutex_lock(&_io_lock);
    job->root_next = _io_in_flight_head;
    if (_io_in_flight_head) _io_in_flight_head->root_prev = job;
    _io_in_flight_head = job;
    if (_io_queue_tail) _io_queue_tail->next = job;
    else __atomic_store_n(&_io_queue_head, job, __ATOMIC_RELAXED);
    _io_queue_tail = job;
    io_thread_t* wake = _io_wake_one();
    pthread_mutex_unlock(&_io_lock);
    if (wake) pthread_cond_signal(&wake->cond);
}

HIDDEN void _io_finished(io_job_t* job) {
    pthread_mutex_lock(&_io_lock);
    if (job->root_prev) job->root_prev->root_next = job->root_next;
    else                _io_in_flight_head        = job->root_next;
    if (job->root_next) job->root_next->root_prev = job->root_prev;
    pthread_mutex_unlock(&_io_lock);
    // Only this thread's stack holds it now, which may have been scanned before
    // the list, a root, is.
    GC_MARK_SEEN((object_t*)job);
    atomic_fetch_sub_explicit(&io_jobs_in_flight, 1, memory_order_relaxed);
}

static roots_declaration_func_t _io_prev_roots;
static void _io_declare_roots(void(*declare)(object_t**)) {
    _io_prev_roots(declare);
    // Mark each job directly (rather than chaining through root_next, which is
    // not GC-traced) so a job removed mid-cycle by another worker stays marked
    // for this cycle and newly added ones are simply caught next cycle.
    pthread_mutex_lock(&_io_lock);
    for (io_job_t* j = _io_in_flight_head; j != NULL; j = j->root_next) {
        io_job_t* t = j;
        declare((object_t**)&t);
    }
    pthread_mutex_unlock(&_io_lock);
}

// Look for a job for a moment.
static bool _io_look(void) {
    int64_t began = thread_now();
    for (int64_t now = began; now < began + thread_look_ns; now = thread_look(began, true, NULL))
        if (__atomic_load_n(&_io_queue_head, __ATOMIC_RELAXED) != NULL)
            return true;
    return false;
}

static io_job_t* _io_dequeue(io_thread_t* self) {
    bool looking = false;   // this thread is the one that _io_looking says there is
    pthread_mutex_lock(&_io_lock);
    while (_io_queue_head == NULL) {
        bool looked = looking || !_io_looking;
        if (looked) {
            looking = _io_looking = true;
            pthread_mutex_unlock(&_io_lock);
            bool found = _io_look();
            pthread_mutex_lock(&_io_lock);
            if (found || _io_queue_head != NULL) continue;
            looking = _io_looking = false;
        }
        int64_t slept_at = thread_now();
        _io_asleep[_io_asleep_count++] = self;
        while (!self->woken)
            pthread_cond_wait(&self->cond, &_io_lock);
        self->woken = false;
        looking = true;
        if (looked)
            thread_slept(slept_at, thread_now());
    }
    io_job_t* job = _io_queue_head;
    __atomic_store_n(&_io_queue_head, job->next, __ATOMIC_RELAXED);
    if (job->next == NULL) _io_queue_tail = NULL;
    if (looking) _io_looking = false;
    io_thread_t* wake = _io_wake_one();
    pthread_mutex_unlock(&_io_lock);
    if (wake) pthread_cond_signal(&wake->cond);
    return job;
}


// Create a pipe whose ends are CLOSE-ON-EXEC.
//
// Without this, a child spawned CONCURRENTLY by another IO thread inherits this
// pipe's write end, and the reader below then never sees EOF when its own child
// exits — it blocks until the unrelated child exits too. posix_spawn's file
// actions close only the fds they NAME, and exec preserves every other
// descriptor, so close-on-exec is the only thing that scopes an fd to its owner.
// With IO_THREAD_COUNT spawns able to overlap, this is reachable today and
// becomes routine under one-subprocess-per-test.
//
// The dup2 in the file actions is unaffected: dup2 clears close-on-exec on the
// NEW descriptor, so the child's fds 0/1/2 still survive its exec.
// pipe2(..., O_CLOEXEC) would set the flag atomically, but it is a GNU/BSD
// extension and this runtime is strict ISO C with POSIX-only feature macros
// (see yafl.h). pipe() + fcntl() is POSIX and behaves identically on every
// platform, at the cost of a window between the two calls in which a
// concurrent spawn could still inherit the fds. _spawn_launch_lock below
// closes that window, so the pair is race-free without the extension.
static int _pipe_cloexec(int fds[2]) {
    if (pipe(fds) != 0) return -1;
    if (fcntl(fds[0], F_SETFD, FD_CLOEXEC) < 0 ||
        fcntl(fds[1], F_SETFD, FD_CLOEXEC) < 0) {
        int saved = errno;
        close(fds[0]); close(fds[1]);
        fds[0] = fds[1] = -1;
        errno = saved;
        return -1;
    }
    return 0;
}

// Held across pipe creation AND posix_spawn, so no child is ever created while
// another thread's descriptors sit briefly un-flagged. It serialises the
// LAUNCH only — microseconds — not the child's lifetime, which the drain
// rounds below wait out with the lock released.
static pthread_mutex_t _spawn_launch_lock = PTHREAD_MUTEX_INITIALIZER;

// Launch the child with its stdout and stderr on pipes, stdin /dev/null.
// Returns 0, or a negative errno with nothing left open.
static int32_t _spawn_launch(spawn_t* spawn) {
    int output_pipe[2] = { -1, -1 };
    int error_pipe[2]  = { -1, -1 };
    pthread_mutex_lock(&_spawn_launch_lock);
    if (_pipe_cloexec(output_pipe) != 0 || _pipe_cloexec(error_pipe) != 0) {
        int32_t result = -errno;
        if (output_pipe[0] >= 0) { close(output_pipe[0]); close(output_pipe[1]); }
        if (error_pipe[0] >= 0)  { close(error_pipe[0]);  close(error_pipe[1]); }
        pthread_mutex_unlock(&_spawn_launch_lock);
        return result;
    }

    posix_spawn_file_actions_t actions;
    posix_spawn_file_actions_init(&actions);
    posix_spawn_file_actions_addopen(&actions, 0, "/dev/null", O_RDONLY, 0);
    posix_spawn_file_actions_adddup2(&actions, output_pipe[1], 1);
    posix_spawn_file_actions_adddup2(&actions, error_pipe[1], 2);
    posix_spawn_file_actions_addclose(&actions, output_pipe[0]);
    posix_spawn_file_actions_addclose(&actions, output_pipe[1]);
    posix_spawn_file_actions_addclose(&actions, error_pipe[0]);
    posix_spawn_file_actions_addclose(&actions, error_pipe[1]);

    char** argv = (char**)spawn->arguments;
    int spawn_error = posix_spawnp(&spawn->process_id, argv[0], &actions, NULL, argv, environ);
    posix_spawn_file_actions_destroy(&actions);
    close(output_pipe[1]);
    close(error_pipe[1]);
    // Launch done: everything this thread created is now either close-on-exec
    // or closed, so another thread may safely spawn. The child's LIFETIME is
    // drained a chunk per job with the lock released.
    pthread_mutex_unlock(&_spawn_launch_lock);
    if (spawn_error != 0) {
        close(output_pipe[0]);
        close(error_pipe[0]);
        return -spawn_error;   // posix_spawnp returns an errno value
    }
    spawn->output_pipe = output_pipe[0];
    spawn->error_pipe  = error_pipe[0];
    spawn->launched    = true;
    return 0;
}

// One round of draining: poll both open pipes (poll, not one read after the
// other, so a child that fills one pipe while we wait on the other cannot
// deadlock) and read once from each that is ready into its chunk. A pipe at
// EOF or in error is closed; once both are, the child is reaped. One read
// takes all the pipe holds, up to a chunk, so a round collects every line
// written since the last: 3000 lines on each stream measured 900 to 1800
// rounds, not 6000, and reading on until the pipes were empty changed nothing.
static void _spawn_drain(spawn_t* spawn) {
    spawn->output_chunk_length = 0;
    spawn->error_chunk_length  = 0;
    struct pollfd watched[2] = {
        { .fd = spawn->output_pipe, .events = POLLIN },   // a negative fd is skipped
        { .fd = spawn->error_pipe,  .events = POLLIN },
    };
    char*    chunks[2]  = { spawn->output_chunk, spawn->error_chunk };
    int32_t* lengths[2] = { &spawn->output_chunk_length, &spawn->error_chunk_length };
    int*     pipes[2]   = { &spawn->output_pipe, &spawn->error_pipe };
    int ready;
    do ready = poll(watched, 2, -1); while (ready < 0 && errno == EINTR);
    for (int stream = 0; stream < 2; stream++) {
        if (watched[stream].fd < 0 || (ready > 0 && watched[stream].revents == 0)) continue;
        ssize_t taken = -1;                // poll failed: both pipes are done
        if (ready > 0) {
            do taken = read(watched[stream].fd, chunks[stream], SPAWN_CHUNK); while (taken < 0 && errno == EINTR);
        }
        if (taken > 0) {
            *lengths[stream] = (int32_t)taken;
        } else {                       // EOF (0) or hard error: this pipe is done
            close(watched[stream].fd);
            *pipes[stream] = -1;
        }
    }
    if (spawn->output_pipe >= 0 || spawn->error_pipe >= 0) return;

    int status = 0;
    while (waitpid(spawn->process_id, &status, 0) < 0 && errno == EINTR) { }
    if (WIFEXITED(status))        spawn->exit_code = WEXITSTATUS(status);
    else if (WIFSIGNALED(status)) spawn->exit_code = -WTERMSIG(status);
    else                          spawn->exit_code = -1;
    spawn->finished = true;
}

static void _io_run_spawn(io_job_t* job) {
    spawn_t* spawn = job->spawn;
    job->raw_result = spawn->launched ? 0 : _spawn_launch(spawn);
    if (job->raw_result == 0) _spawn_drain(spawn);
}


static void* _io_thread_main(void* arg) {
    for (;;) {
        io_job_t* job = _io_dequeue(arg);
        io_t*     io  = job->io;

        switch (job->op) {
        case IO_OP_REFILL: {
            // A single read() returns as soon as ANY input is available, unlike
            // fread() which loops until the whole buffer is full — so interactive
            // (TTY/pipe) reads come back with what's there instead of blocking for
            // 8 KB or EOF. Regular files still get one large read, preserving the
            // read-ahead that serves byte-at-a-time callers (e.g. readLine) from
            // the buffer. The handle is unbuffered (setvbuf _IONBF on open; stdin
            // is only ever read here), so bypassing stdio hides no data. 0 bytes
            // is EOF; EINTR is retried.
            ssize_t n;
            do {
                errno = 0;
                n = read(fileno(io->file), io->buf, IO_BUFFER_SIZE);
            } while (n < 0 && errno == EINTR);
            if (n > 0) {
                job->raw_result = (int32_t)n;
            } else if (n == 0) {
                job->raw_result = 0;
                job->eof = true;
            } else {
                job->raw_result = -errno;
            }
        } break;

        case IO_OP_FLUSH_WRITE: {
            errno = 0;
            size_t n = fwrite(io->buf, 1, (size_t)io->buf_tail, io->file);
            job->raw_result = (n < (size_t)io->buf_tail) ? -errno : (int32_t)n;
            // A stream we opened is unbuffered. One we didn't (stdout/stderr)
            // keeps libc's buffer, which must be emptied too, or what was
            // flushed sits there until close.
            if (job->raw_result >= 0 && !io->owned && fflush(io->file) != 0)
                job->raw_result = -errno;
        } break;

        case IO_OP_OPEN: {
            // The path is null-terminated by the worker.
            errno = 0;
            FILE* f = fopen(job->path, job->open_mode);
            if (f) {
                setvbuf(f, NULL, _IONBF, 0);   // we buffer in io_t, not stdio
                // CLOSE-ON-EXEC for the same reason as the spawn pipes: without
                // it every open handle is inherited by any child spawned while
                // it is open, which both hands the child access to the parent's
                // files and keeps them open for as long as the child lives.
                // fopen's "e" mode would be atomic but is a glibc extension,
                // absent on macOS; fcntl is portable at the cost of a small
                // window.
                (void)fcntl(fileno(f), F_SETFD, FD_CLOEXEC);
            }
            io->file = f;                          // non-GC field; safe to write
            job->raw_result = f ? 0 : -errno;
        } break;

        case IO_OP_CLOSE: {
            errno = 0;
            int32_t rc = 0;
            if (io->buf_tail > 0) {
                size_t n = fwrite(io->buf, 1, (size_t)io->buf_tail, io->file);
                if (n < (size_t)io->buf_tail) rc = -errno;
            }
            // A stream we opened is unbuffered, and fclose reports its errors.
            // One we didn't (stdout/stderr) stays open but has libc buffering:
            // flush it, or data written just before close fails unreported.
            if (io->owned ? fclose(io->file) != 0 : fflush(io->file) != 0) {
                if (rc == 0) rc = -errno;
            }
            job->raw_result = rc;
        } break;

        case IO_OP_FS_EXISTS: {
            // access() with F_OK distinguishes "exists" from "doesn't exist"
            // and from "exists but isn't readable" (the latter still counts
            // as existing).  Any non-zero return collapses to false.
            job->raw_result = (access(job->path, F_OK) == 0) ? 1 : 0;
        } break;

        case IO_OP_FS_STAT: {
            // stat() writes a struct stat; we extract just the five fields
            // YAFL cares about into the pre-allocated fs_aux.  No allocation,
            // no GC interaction — fs_aux is on an is_mutable=1 page.
            struct stat st;
            errno = 0;
            if (stat(job->path, &st) == 0) {
                fs_file_info_t* fi = job->fs_aux;
                // off_t / time_t can exceed int32; we truncate.  Source files
                // up to 2 GiB and mtime through 2038 fit; extending the
                // integer API to int64 is a separate change.
                fi->size       = (int32_t)st.st_size;
                fi->mtime      = (int32_t)st.st_mtime;
                fi->mode       = (int32_t)st.st_mode;
                fi->is_dir     = S_ISDIR(st.st_mode);
                fi->is_regular = S_ISREG(st.st_mode);
                job->raw_result = 0;
            } else {
                job->raw_result = -errno;
            }
        } break;

        case IO_OP_FS_REMOVE: {
            // remove() deletes a file or an empty directory; the caller sees
            // 0 or -errno.  No allocation, no GC interaction.
            errno = 0;
            job->raw_result = (remove(job->path) == 0) ? 0 : -errno;
        } break;

        case IO_OP_FS_MKDIR: {
            // ONE level, and an ALREADY-EXISTING directory is success — the
            // caller walks the path components, so `mkdir -p` semantics live
            // in YAFL and this stays a single syscall.  EEXIST on a plain file
            // is still success here; the caller finds out when it opens it.
            // 0777 is deliberate: the process umask decides the real mode,
            // exactly as Path.mkdir() leaves it.
            errno = 0;
            int rc = mkdir(job->path, 0777);
            job->raw_result = (rc == 0 || errno == EEXIST) ? 0 : -errno;
        } break;

        case IO_OP_DIR_OPEN: {
            dir_t* dir = job->dir;
            errno = 0;
            DIR* dp = opendir(job->path);
            dir->dirp = dp;             // non-GC field; safe to write
            job->raw_result = dp ? 0 : -errno;
        } break;

        case IO_OP_DIR_NEXT: {
            dir_t* dir = job->dir;
            dir->entry_ready = false;
            dir->entry_eof   = false;
            errno = 0;
            struct dirent* de = readdir(dir->dirp);
            if (de != NULL) {
                // Copy name (NAME_MAX is the libc cap; entry_buf is NAME_MAX+2).
                size_t n = strlen(de->d_name);
                if (n > NAME_MAX) n = NAME_MAX;
                memcpy(dir->entry_buf, de->d_name, n);
                dir->entry_buf[n] = 0;
                dir->entry_ready = true;
                job->raw_result = (int32_t)n;
            } else if (errno == 0) {
                dir->entry_eof = true;
                job->raw_result = 0;
            } else {
                job->raw_result = -errno;
            }
        } break;

        case IO_OP_DIR_CLOSE: {
            dir_t* dir = job->dir;
            errno = 0;
            int32_t rc = 0;
            if (dir->dirp != NULL) {
                if (closedir(dir->dirp) != 0) rc = -errno;
                dir->dirp = NULL;
            }
            job->raw_result = rc;
        } break;

        case IO_OP_SPAWN: {
            _io_run_spawn(job);
        } break;
        }

        // Any worker can finish it. No allocation and no GC writes here.
        thread_job_done(job);
    }
    return NULL;
}


HIDDEN void _io_threadpool_init(void) {
    _io_prev_roots = add_roots_declaration_func(_io_declare_roots);
    for (int32_t i = 0; i < IO_THREAD_COUNT; ++i) {
        pthread_t t;
        pthread_cond_init(&_io_threads[i].cond, NULL);
        pthread_create(&t, NULL, _io_thread_main, &_io_threads[i]);
    }
}
