
#include "yafl.h"
#include "io_internal.h"
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include <pthread.h>


// io_t vtable.  is_mutable=1 means the page is never compacted, so the
// buffer's address is stable for the lifetime of the handle — that is what
// allows IO threads to hold a raw `&io->buf[0]` across blocking syscalls.
HIDDEN struct io_vtable IO_VTABLE = {
    .object_size                = sizeof(io_t),
    .array_el_size              = 0,
    .object_pointer_locations   = 0,
    .array_el_pointer_locations = 0,
    .functions_mask             = 0,
    .array_len_offset           = 0,
    .is_mutable                 = 1,
    .name                       = "io",
    .implements_array           = VTABLE_IMPLEMENTS(0),
};


// FileInfo holds only scalar fields and has no pointer slots, so the GC
// mask is empty.  is_mutable=1 keeps the page stable for the brief window
// between worker-side allocation and the IO thread filling in the fields.
HIDDEN struct fs_file_info_vtable FS_FILE_INFO_VTABLE = {
    .object_size                = sizeof(fs_file_info_t),
    .array_el_size              = 0,
    .object_pointer_locations   = 0,
    .array_el_pointer_locations = 0,
    .functions_mask             = 0,
    .array_len_offset           = 0,
    .is_mutable                 = 1,
    .name                       = "_FileInfo",
    .implements_array           = VTABLE_IMPLEMENTS(0),
};


// Dir cursor vtable.  is_mutable=1 keeps the page stable so the IO thread
// can hold a raw pointer into `entry_buf` across syscalls.
HIDDEN struct dir_vtable DIR_VTABLE = {
    .object_size                = sizeof(dir_t),
    .array_el_size              = 0,
    .object_pointer_locations   = 0,
    .array_el_pointer_locations = 0,
    .functions_mask             = 0,
    .array_len_offset           = 0,
    .is_mutable                 = 1,
    .name                       = "_Dir",
    .implements_array           = VTABLE_IMPLEMENTS(0),
};


// --- construction helpers -------------------------------------------------

static io_t* _io_alloc(FILE* file, bool owned, bool is_write) {
    io_t* io = (io_t*)object_create((vtable_t*)&IO_VTABLE);
    io->file     = file;
    io->owned    = owned;
    io->is_write = is_write;
    io->buf_head = 0;
    io->buf_tail = 0;
    return io;
}


// --- synchronous wrappers for standard streams ----------------------------
//
// stdin/stdout/stderr are already open and don't block on setup.  Their
// buffering is owned by the terminal / libc stdio; we don't disable it
// because the caller didn't open them.  Closing one flushes libc's buffer
// (see IO_OP_CLOSE), so a failed write is reported by close rather than
// lost at process exit.

EXPORT object_t* io_stdin (object_t* self) { (void)self; return (object_t*)_io_alloc(stdin,  false, false); }
EXPORT object_t* io_stdout(object_t* self) { (void)self; return (object_t*)_io_alloc(stdout, false, true ); }
EXPORT object_t* io_stderr(object_t* self) { (void)self; return (object_t*)_io_alloc(stderr, false, true ); }


// --- async dispatch -------------------------------------------------------
//
// Every byte the IO thread reads or writes flows through `io->buf` or the job's
// `path`, which live inside `is_mutable=1` objects whose pages are not eligible
// for compaction.  The job carries no external-data pointers, so the IO thread
// never dereferences GC memory that could move under it.
//
// A job is the LEAF of the chain of calls that comes to await it (yafl.h): it
// is handed to the IO threads once they have all suspended, or are about to go
// on with other work. By then the callers are registered, so its completion
// goes straight on with them.

static io_job_t* _io_finish_refill      (io_job_t* job);
static io_job_t* _io_finish_flush_write (io_job_t* job);
static io_job_t* _io_finish_open        (io_job_t* job);
static io_job_t* _io_finish_close       (io_job_t* job);


// The rest of a job, on a worker, once the IO is done: the op-specific finisher
// (which may allocate), and then whoever awaits the result.
HIDDEN void _io_finish(object_t* self, object_t* unused) {
    (void)unused;
    io_job_t* job = (io_job_t*)self;
    io_job_t* resolved = job->finisher(job);
    _io_finished(job);
    if (resolved != NULL)
        task_finish(NULL, (object_t*)resolved);
}


// `path_size` is 0 for an operation that names no path, and otherwise counts
// the terminating NUL.
static io_job_t* _io_job_alloc(io_op_t op,
                               io_t* io,
                               io_job_t* (*finisher)(io_job_t*),
                               int32_t path_size) {
    uint16_t slots;
    io_job_t* job = (io_job_t*)frame_memory(offsetof(io_job_t, path) + (size_t)path_size, &slots);
    // Every field is zero, so what the stores below overwrite is NULL and they
    // need no barrier.
    job->length = path_size;
    job->task.type = vtable_tag((vtable_t*)&IO_JOB_VTABLE);
    task_init((object_t*)&job->task);
    job->task.frame_slots = slots;   // reused like a frame, once the result has been read
    job->task.result = str_word(NULL);
    job->io          = io;
    job->finisher    = finisher;
    job->op          = op;
    return job;
}

static int32_t _io_path_size(str_t path) {
    return str_length(path) + 1;
}


// The chain of calls about to suspend awaits `job`: the task it is given back
// as, tagged.
static object_t* _io_dispatch(io_job_t* job) {
    task_await_job(job);
    return (object_t*)(((uintptr_t)&job->task) | PTR_TAG_TASK);
}


// `job`'s task has its result. The task is a task_str_t: a String result fills
// it whole; any other result (an Int, an object, None) is a one-word union
// member in word 0 — where task_obj_t readers find it.
static io_job_t* _io_resolve(io_job_t* job, str_t result) {
    // Publishes: once the finisher returns, task.result is the only reference
    // to a freshly-allocated result.
    GC_STORE_PUBLISH_IN(job, job->task.result, 1, result);
    return job;
}


static object_t* _io_dispatch_refill(io_t* io, int32_t caller_length) {
    io_job_t* job = _io_job_alloc(IO_OP_REFILL, io, _io_finish_refill, 0);
    job->caller_length = caller_length;
    return _io_dispatch(job);
}


// Dispatch a buffer flush.  The job carries no caller-supplied data
// pointer: the IO thread only ever touches `io->buf`, which lives on
// an `is_mutable=1` page that the GC will not compact.  The finisher
// resets `buf_tail` and resolves the task to 0 — caller loops back to
// io_write with whatever bytes were not yet accepted.
static object_t* _io_dispatch_flush(io_t* io) {
    return _io_dispatch(_io_job_alloc(IO_OP_FLUSH_WRITE, io, _io_finish_flush_write, 0));
}


static object_t* _io_dispatch_open(str_t path, const char* mode, bool is_write) {
    // Allocate the io_t now (file=NULL until the IO thread fills it in).
    io_t* io = _io_alloc(NULL, true, is_write);

    // Copy the path bytes into the job so the IO thread reads from a
    // stable, non-compactable location (NUL-terminated for fopen). The path
    // string itself is eligible for GC compaction — we don't keep a
    // reference to it past this point.
    io_job_t* job = _io_job_alloc(IO_OP_OPEN, io, _io_finish_open, _io_path_size(path));
    str_copy_cstr(path, job->path, job->length);
    job->open_mode[0] = mode[0];
    job->open_mode[1] = mode[1];
    job->open_mode[2] = 0;
    return _io_dispatch(job);
}


static object_t* _io_dispatch_close_with_flush(io_t* io) {
    return _io_dispatch(_io_job_alloc(IO_OP_CLOSE, io, _io_finish_close, 0));
}


// --- finishers (run on a worker after the IO thread posts) ----------------

static io_job_t* _io_finish_refill(io_job_t* job) {
    io_t* io = job->io;
    str_t result;
    if (job->eof) {
        result = str_word(NULL);
    } else if (job->raw_result < 0) {
        result = str_word(integer_from_int32_noalloc(job->raw_result));
    } else {
        io->buf_head = 0;
        io->buf_tail = job->raw_result;
        int32_t k = job->caller_length < io->buf_tail ? job->caller_length : io->buf_tail;
        result = str_from_bytes(io->buf, k);
        io->buf_head = k;
    }
    return _io_resolve(job, result);
}


// Like _io_finish_refill, but resolves to the refilled byte count rather than
// consuming bytes into a string: the buffer is left full (buf_head = 0) for a
// following io_take_line. None = EOF (0 bytes); a negative Int = errno.
static io_job_t* _io_finish_refill_status(io_job_t* job) {
    io_t* io = job->io;
    object_t* result;
    if (job->eof) {
        result = NULL;
    } else if (job->raw_result < 0) {
        result = integer_from_int32_noalloc(job->raw_result);
    } else {
        io->buf_head = 0;
        io->buf_tail = job->raw_result;
        result = integer_from_int32(job->raw_result);
    }
    return _io_resolve(job, str_word(result));
}


static io_job_t* _io_finish_flush_write(io_job_t* job) {
    io_t* io = job->io;
    object_t* result;
    if (job->raw_result < 0) {
        result = integer_from_int32_noalloc(job->raw_result);
    } else {
        // Buffer drained.  The task resolves to 0 — the caller loops
        // back to io_write, which now finds an empty buffer.
        io->buf_tail = 0;
        result = integer_from_int32_noalloc(0);
    }
    return _io_resolve(job, str_word(result));
}


static io_job_t* _io_finish_open(io_job_t* job) {
    io_t* io = job->io;
    object_t* result;
    if (job->raw_result < 0) {
        result = integer_from_int32_noalloc(job->raw_result);
    } else {
        // io->file was set by the IO thread; reset the buf state for the
        // first read or write.
        io->buf_head = 0;
        io->buf_tail = 0;
        result = (object_t*)io;
    }
    return _io_resolve(job, str_word(result));
}


static io_job_t* _io_finish_close(io_job_t* job) {
    io_t* io = job->io;
    io->file = NULL;          // handle is now closed whether or not there was an error
    io->buf_tail = 0;
    io->buf_head = 0;
    object_t* result = (job->raw_result < 0)
        ? integer_from_int32_noalloc(job->raw_result)
        : NULL;
    return _io_resolve(job, str_word(result));
}


// --- public IO entry points -----------------------------------------------

EXPORT object_t* io_create    (object_t* self, str_t path)                 { (void)self; return _io_dispatch_open(path, "w", true);  }
EXPORT object_t* io_open_read (object_t* self, str_t path)                 { (void)self; return _io_dispatch_open(path, "r", false); }
EXPORT object_t* io_open_write(object_t* self, str_t path, int8_t truncate)  { (void)self; return _io_dispatch_open(path, truncate ? "w" : "a", true); }


// Buffer-first read of an OPEN handle: return whatever is already buffered
// (clamped to IO_READ_MAX, like OS read()), or dispatch an async refill when the
// buffer is empty.  The caller checks the handle is usable first.
static str_t _io_read_open(io_t* io, object_t* o_length) {
    int overflow = 0;
    int32_t length = int32_from_integer_with_overflow(o_length, &overflow);
    if (overflow || length > IO_READ_MAX)
        length = IO_READ_MAX;
    if (length < 0)
        length = 0;

    int32_t avail = io->buf_tail - io->buf_head;
    if (avail > 0 || length == 0) {
        int32_t k = length < avail ? length : avail;
        str_t s = str_from_bytes(io->buf + io->buf_head, k);
        io->buf_head += k;
        return s;
    }

    return str_word(_io_dispatch_refill(io, length));
}


EXPORT str_t io_read(object_t* self, object_t* o_length) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL)
        return str_word(NULL);
    return _io_read_open(io, o_length);
}


// Pull the next line out of the handle's buffer, synchronously (no refill). Scans
// for '\n' within the first min(avail, max) bytes; returns the bytes up to AND
// INCLUDING the '\n' when found, otherwise the whole window (a buffer-end partial
// line, or a max-length cap). Bytes are returned verbatim — the '\n'/'\r' are
// kept — and consumed from the buffer. Returns "" when the buffer is empty (the
// caller then refills via io_refill). The line accumulation across refills, and
// the max-length budget, live in the YAFL `readLine` loop.
EXPORT str_t io_take_line(object_t* self, object_t* o_max) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL) return str_from_bytes(NULL, 0);

    int overflow = 0;
    int32_t max = int32_from_integer_with_overflow(o_max, &overflow);
    if (overflow || max > IO_READ_MAX) max = IO_READ_MAX;

    int32_t avail = io->buf_tail - io->buf_head;
    if (max <= 0 || avail <= 0) return str_from_bytes(NULL, 0);

    int32_t window = max < avail ? max : avail;
    void* nl = memchr(io->buf + io->buf_head, '\n', (size_t)window);
    int32_t take = (nl != NULL)
        ? (int32_t)((char*)nl - (char*)(io->buf + io->buf_head)) + 1   // include the '\n'
        : window;
    str_t s = str_from_bytes(io->buf + io->buf_head, take);
    io->buf_head += take;
    return s;
}


// Refill the handle's buffer for io_take_line. Returns the new byte count (Int),
// None on EOF, or a negative Int on error. Async (dispatched to the IO thread)
// unless bytes are already buffered, in which case it reports them immediately.
EXPORT object_t* io_refill(object_t* self) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL) return NULL;

    int32_t avail = io->buf_tail - io->buf_head;
    if (avail > 0) return integer_from_int32(avail);

    return _io_dispatch(_io_job_alloc(IO_OP_REFILL, io, _io_finish_refill_status, 0));
}


// io_write copies as much of `data` as fits into the handle's buffer and
// returns the byte count it accepted (synchronously).  When the buffer
// is already full it dispatches a flush and returns a task that resolves
// to 0 once the flush completes — callers loop, calling io_write again
// with the unwritten suffix until the byte count returned reaches the
// payload length.  The IO thread never touches anything beyond `io->buf`.
EXPORT object_t* io_write(object_t* self, str_t data) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL) return NULL;

    int32_t len = str_length(data);

    int32_t space = IO_BUFFER_SIZE - io->buf_tail;
    if (space > 0) {
        int32_t n = (len < space) ? len : space;
        str_copy_range(data, 0, n, io->buf + io->buf_tail);
        io->buf_tail += n;
        return integer_from_int32_noalloc(n);
    }

    // Buffer is full — flush it.  When the task completes, the buffer
    // is empty and the caller's next io_write call will copy in.
    return _io_dispatch_flush(io);
}

// io_flush sends everything written so far on its way, as far as the OS: a
// reader at the other end (a pipe's, or another handle on the same file) sees
// it without waiting for the buffer to fill or the handle to close. Always
// dispatched, even with nothing in the handle's own buffer, since stdout and
// stderr may hold bytes in libc's. Resolves to 0, or a negative errno.
EXPORT object_t* io_flush(object_t* self) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL) return NULL;
    if (!io->is_write) return integer_from_int32_noalloc(0);
    return _io_dispatch_flush(io);
}

// Write a sub-range `data[offset .. offset+length)` without allocating a slice.
// Same protocol as io_write: copies as many bytes as fit and returns that count
// (0 + a flush task when the buffer is full); the caller advances `offset` by the
// returned count and retries. `offset`/`length` are clamped to the string bounds.
EXPORT object_t* io_write_range(object_t* self, str_t data, object_t* o_offset, object_t* o_length) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL) return NULL;

    int32_t total = str_length(data);

    int overflow = 0;
    int32_t offset = int32_from_integer_with_overflow(o_offset, &overflow);
    int32_t length = int32_from_integer_with_overflow(o_length, &overflow);
    if (overflow) return integer_from_int32_noalloc(0);
    if (offset < 0) offset = 0;
    if (offset > total) offset = total;
    if (length < 0) length = 0;
    if (length > total - offset) length = total - offset;

    int32_t space = IO_BUFFER_SIZE - io->buf_tail;
    if (space > 0) {
        int32_t n = (length < space) ? length : space;
        str_copy_range(data, offset, n, io->buf + io->buf_tail);
        io->buf_tail += n;
        return integer_from_int32_noalloc(n);
    }

    return _io_dispatch_flush(io);
}


// --- filesystem metadata ----------------------------------------------------
//
// These dispatch through the IO threadpool, and carry their path in the job.

static io_job_t* _fs_finish_exists(io_job_t* job);
static io_job_t* _fs_finish_remove(io_job_t* job);
static io_job_t* _fs_finish_stat   (io_job_t* job);


static object_t* _fs_dispatch_meta(str_t path, io_op_t op,
                                   io_job_t* (*finisher)(io_job_t*),
                                   fs_file_info_t* aux) {
    io_job_t* job = _io_job_alloc(op, NULL, finisher, _io_path_size(path));
    str_copy_cstr(path, job->path, job->length);
    job->fs_aux = aux;
    return _io_dispatch(job);
}


static io_job_t* _fs_finish_exists(io_job_t* job) {
    // raw_result is 0 or 1 — collapsed in the IO thread; never -errno on
    // this path (exists swallows all errors as `false`).
    return _io_resolve(job, str_word(integer_from_int32_noalloc(job->raw_result)));
}


static io_job_t* _fs_finish_remove(io_job_t* job) {
    // raw_result is 0 (deleted) or -errno — post it as the task's Int result.
    return _io_resolve(job, str_word(integer_from_int32_noalloc(job->raw_result)));
}


static io_job_t* _fs_finish_stat(io_job_t* job) {
    object_t* result = (job->raw_result < 0)
        ? integer_from_int32_noalloc(job->raw_result)
        : (object_t*)job->fs_aux;
    return _io_resolve(job, str_word(result));
}


EXPORT object_t* fs_exists(object_t* self, str_t path) {
    (void)self;
    return _fs_dispatch_meta(path, IO_OP_FS_EXISTS, _fs_finish_exists, NULL);
}


EXPORT object_t* fs_remove(object_t* self, str_t path) {
    (void)self;
    return _fs_dispatch_meta(path, IO_OP_FS_REMOVE, _fs_finish_remove, NULL);
}


// Create ONE directory; an existing one is success.  Shares the remove
// finisher because the result shape is the same: 0 or -errno.  Recursive
// creation is the caller's loop over the path components, which keeps this a
// single syscall and keeps the "which parent failed" question answerable in
// YAFL rather than inside the runtime.
EXPORT object_t* fs_mkdir(object_t* self, str_t path) {
    (void)self;
    return _fs_dispatch_meta(path, IO_OP_FS_MKDIR, _fs_finish_remove, NULL);
}


EXPORT object_t* fs_stat(object_t* self, str_t path) {
    (void)self;
    // Pre-allocate the FileInfo so the IO thread can write its scalar
    // fields without touching the allocator.  Zero-initialised by
    // object_create; the IO thread fills it on success, leaves the
    // zero-bytes alone on failure (caller will not see the object).
    fs_file_info_t* fi = (fs_file_info_t*)object_create((vtable_t*)&FS_FILE_INFO_VTABLE);
    return _fs_dispatch_meta(path, IO_OP_FS_STAT, _fs_finish_stat, fi);
}


// Sync accessors — called via [foreign, sync] from the public stat()
// wrapper after the task resolves to a successful _FileInfo.

EXPORT object_t* fs_fi_size  (object_t* self) { return integer_from_int32(((fs_file_info_t*)self)->size);  }
EXPORT object_t* fs_fi_mtime (object_t* self) { return integer_from_int32(((fs_file_info_t*)self)->mtime); }
EXPORT object_t* fs_fi_mode  (object_t* self) { return integer_from_int32(((fs_file_info_t*)self)->mode);  }
EXPORT object_t* fs_fi_isdir (object_t* self) { return integer_from_int24(((fs_file_info_t*)self)->is_dir     ? 1 : 0); }
EXPORT object_t* fs_fi_isreg (object_t* self) { return integer_from_int24(((fs_file_info_t*)self)->is_regular ? 1 : 0); }


EXPORT object_t* io_close(object_t* self) {
    io_t* io = (io_t*)self;
    if (io == NULL || io->file == NULL)
        return NULL;

    // A write handle always closes on the IO thread, even with nothing left in
    // its own buffer: stdout/stderr may still hold data in libc's buffer, and
    // flushing it is where a write error (full disk, closed pipe) shows up.
    if (io->is_write)
        return _io_dispatch_close_with_flush(io);

    errno = 0;
    int32_t rc = (io->owned && fclose(io->file) != 0) ? -errno : 0;
    io->file = NULL;          // handle is now closed whether or not there was an error
    io->buf_tail = 0;
    io->buf_head = 0;
    return rc < 0 ? integer_from_int32_noalloc(rc) : NULL;
}


// --- directory cursor ------------------------------------------------------

static io_job_t* _fs_finish_dir_open (io_job_t* job);
static io_job_t* _fs_finish_dir_next (io_job_t* job);
static io_job_t* _fs_finish_dir_close(io_job_t* job);


EXPORT object_t* fs_open_dir(object_t* self, str_t path) {
    (void)self;
    dir_t* dir = (dir_t*)object_create((vtable_t*)&DIR_VTABLE);
    // dirp=NULL by object_create zero-fill.
    io_job_t* job = _io_job_alloc(IO_OP_DIR_OPEN, NULL, _fs_finish_dir_open, _io_path_size(path));
    str_copy_cstr(path, job->path, job->length);
    job->dir = dir;
    return _io_dispatch(job);
}


EXPORT str_t fs_dir_next(object_t* self) {
    dir_t* dir = (dir_t*)self;
    if (dir == NULL || dir->dirp == NULL) return str_word(NULL);

    io_job_t* job = _io_job_alloc(IO_OP_DIR_NEXT, NULL, _fs_finish_dir_next, 0);
    job->dir = dir;
    return str_word(_io_dispatch(job));
}


EXPORT object_t* fs_dir_close(object_t* self) {
    dir_t* dir = (dir_t*)self;
    if (dir == NULL || dir->dirp == NULL) return NULL;

    io_job_t* job = _io_job_alloc(IO_OP_DIR_CLOSE, NULL, _fs_finish_dir_close, 0);
    job->dir = dir;
    return _io_dispatch(job);
}


static io_job_t* _fs_finish_dir_open(io_job_t* job) {
    object_t* result = (job->raw_result < 0)
        ? integer_from_int32_noalloc(job->raw_result)
        : (object_t*)job->dir;
    return _io_resolve(job, str_word(result));
}


static io_job_t* _fs_finish_dir_next(io_job_t* job) {
    dir_t* dir = job->dir;
    str_t result;
    if (dir->entry_eof) {
        result = str_word(NULL);                // None = end of stream
    } else if (job->raw_result < 0) {
        result = str_word(integer_from_int32_noalloc(job->raw_result));
    } else {
        result = str_from_bytes((uint8_t*)dir->entry_buf, job->raw_result);
    }
    return _io_resolve(job, result);
}


static io_job_t* _fs_finish_dir_close(io_job_t* job) {
    object_t* result = (job->raw_result < 0)
        ? integer_from_int32_noalloc(job->raw_result)
        : NULL;
    return _io_resolve(job, str_word(result));
}


// --- subprocess (run an external program, capture stdout/stderr/exit) ------

// _SpawnResult holds two String values, so the GC mask covers their heads; the
// exit code is a scalar.  Built on a worker (in the finisher), never touched
// by the IO thread, so it does not need is_mutable pinning.
HIDDEN struct spawn_result_vtable SPAWN_RESULT_VTABLE = {
    .object_size                = sizeof(spawn_result_t),
    .array_el_size              = 0,
    .object_pointer_locations   = maskof(spawn_result_t, .out.head)
                                | maskof(spawn_result_t, .err.head),
    .array_el_pointer_locations = 0,
    .functions_mask             = 0,
    .array_len_offset           = 0,
    .is_mutable                 = 0,
    .name                       = "_SpawnResult",
    .implements_array           = VTABLE_IMPLEMENTS(0),
};


// The running subprocess (io_internal.h). is_mutable=1: the IO thread holds
// raw pointers into it across syscalls, so its page must not be compacted.
// The mask covers the first job and the two captured Strings.
HIDDEN struct spawn_vtable SPAWN_VTABLE = {
    .object_size                = offsetof(spawn_t, arguments),
    .array_el_size              = sizeof(char),
    .object_pointer_locations   = maskof(spawn_t, .origin)
                                | maskof(spawn_t, .output.head)
                                | maskof(spawn_t, .error_output.head),
    .array_el_pointer_locations = 0,
    .functions_mask             = 0,
    .array_len_offset           = offsetof(spawn_t, length),
    .is_mutable                 = 1,
    .name                       = "spawn",
    .implements_array           = VTABLE_IMPLEMENTS(0),
};


// Finisher (worker), once per IO_OP_SPAWN round: append the round's chunks to
// the captured Strings, then either dispatch the next round or, once the
// child has been reaped, resolve the first job's task — the one the caller
// awaits — with the result.
static io_job_t* _spawn_finish(io_job_t* job) {
    spawn_t* spawn = job->spawn;
    if (job->raw_result < 0) {
        return _io_resolve(spawn->origin, str_word(integer_from_int32_noalloc(job->raw_result)));
    }
    // The chunks sit in `spawn`, on a page that never moves: appended in place.
    str_t output = str_append_bytes(spawn->output,
        (uint8_t*)spawn->output_chunk, spawn->output_chunk_length);
    GC_STORE_MUTABLE_IN(spawn, spawn->output, 1, output);
    str_t error_output = str_append_bytes(spawn->error_output,
        (uint8_t*)spawn->error_chunk, spawn->error_chunk_length);
    GC_STORE_MUTABLE_IN(spawn, spawn->error_output, 1, error_output);

    if (!spawn->finished) {
        io_job_t* next = _io_job_alloc(IO_OP_SPAWN, NULL, _spawn_finish, 0);
        next->spawn = spawn;
        _io_enqueue(next);
        return NULL;
    }
    spawn_result_t* result = (spawn_result_t*)object_create((vtable_t*)&SPAWN_RESULT_VTABLE);
    result->exit_code = spawn->exit_code;
    // Publish: result is marked-seen but not necessarily WALKED this cycle.
    GC_STORE_PUBLISH_IN(result, result->out, 1, spawn->output);
    GC_STORE_PUBLISH_IN(result, result->err, 1, spawn->error_output);
    return _io_resolve(spawn->origin, str_word((object_t*)result));
}


// The number of NUL-separated elements in `packed`: its NUL count plus one (a
// NUL never appears inside an element, so the count is exact). Read through a
// stack buffer, a chunk at a time.
static int32_t _count_arguments(str_t packed) {
    uint8_t chunk[256];
    int32_t length = str_length(packed);
    int32_t count = 1;
    for (int32_t from = 0; from < length; from += (int32_t)sizeof chunk) {
        int32_t taken = length - from < (int32_t)sizeof chunk ? length - from : (int32_t)sizeof chunk;
        str_copy_range(packed, from, taken, chunk);
        for (int32_t index = 0; index < taken; index++) if (chunk[index] == 0) count++;
    }
    return count;
}

// Worker entry.  `packed` is program + arguments joined by NUL bytes (the YAFL
// side builds it).  The bytes are copied into the spawn object after its argv
// table, and the table points into them — the NUL separators double as the
// C-string terminators each element needs.  Counting the elements here spares
// the YAFL side an O(n) list length.  Returns the task of the first job;
// spawn/exec failure resolves it to a negative errno (→ IOError), while a
// non-zero child exit is a *success* carried in the result.
EXPORT object_t* process_run(object_t* self, str_t packed) {
    (void)self;

    int32_t length = str_length(packed);
    int32_t argument_count = _count_arguments(packed);
    size_t  table_size = ((size_t)argument_count + 1) * sizeof(char*);
    spawn_t* spawn = (spawn_t*)array_create((vtable_t*)&SPAWN_VTABLE,
                                            (int32_t)(table_size + (size_t)length + 1), false);
    // array_create zeroes the header (every field but `arguments`); these
    // are the fields whose start is not zero. The Strings are inline values,
    // so the stores need no barrier.
    spawn->output         = str_from_bytes(NULL, 0);
    spawn->error_output   = str_from_bytes(NULL, 0);
    spawn->argument_count = argument_count;
    spawn->output_pipe    = -1;
    spawn->error_pipe     = -1;

    char** argv  = (char**)spawn->arguments;
    char*  bytes = spawn->arguments + table_size;
    str_copy_bytes(packed, (uint8_t*)bytes);
    bytes[length] = 0;

    // Split on NUL: argv[0] is the program, each following element starts one
    // byte after the next separator.  Stop once we have argument_count entries.
    int32_t index = 0;
    argv[index++] = bytes;
    for (int32_t position = 0; position < length && index < argument_count; position++) {
        if (bytes[position] == 0) argv[index++] = &bytes[position + 1];
    }
    argv[argument_count] = NULL;

    io_job_t* job = _io_job_alloc(IO_OP_SPAWN, NULL, _spawn_finish, 0);
    job->spawn = spawn;
    GC_STORE_MUTABLE_IN(spawn, spawn->origin, 1, job);
    return _io_dispatch(job);
}


// Sync accessors on a resolved _SpawnResult.
EXPORT object_t* spawn_exit_code(object_t* self) { return integer_from_int32(((spawn_result_t*)self)->exit_code); }
EXPORT str_t     spawn_out      (object_t* self) { return ((spawn_result_t*)self)->out; }
EXPORT str_t     spawn_err      (object_t* self) { return ((spawn_result_t*)self)->err; }
