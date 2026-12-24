#ifndef YAFLLIB_IO_INTERNAL_H
#define YAFLLIB_IO_INTERNAL_H

#include "yafl.h"
#include <stdio.h>
#include <dirent.h>
#include <limits.h>
#include <sys/types.h>

// Per-handle buffer size.  Sized so that one buffer comfortably holds the bulk
// of typical line-oriented IO without a syscall.  IO threads only ever read
// and write into this buffer — never into any other GC-managed memory —
// because the buffer lives inside an `is_mutable=1` object whose page is
// not eligible for compaction.
#define IO_BUFFER_SIZE  8192

// Upper bound on a single io_read request.  Requests larger than this are
// truncated (we mirror OS read() semantics: returning fewer bytes than
// requested is allowed).
#define IO_READ_MAX     1024

// Forward decl — defined below.
struct io_job;

// The public YAFL io handle.  One task per handle at a time (single-
// threaded use; linear types will enforce that eventually).
typedef struct {
    object_t        parent;          // GC vtable
    FILE*           file;            // owned libc handle (NULL until OPEN succeeds)
    bool            owned;           // do we fclose on io_close?
    bool            is_write;        // direction fixed at open (no seek)
    int32_t         buf_head;        // read: first unconsumed byte; write: 0
    int32_t         buf_tail;        // read: one past last valid; write: next free slot
    uint8_t         buf[IO_BUFFER_SIZE];
} io_t;

typedef enum {
    IO_OP_REFILL,       // fread into io->buf
    IO_OP_FLUSH_WRITE,  // fwrite io->buf
    IO_OP_OPEN,         // fopen(path) + setvbuf
    IO_OP_CLOSE,        // fwrite io->buf (if any) then fclose
    IO_OP_FS_EXISTS,    // access(path, F_OK); result is rc in raw_result
    IO_OP_FS_STAT,      // stat(path, &st); writes fields into fs_aux (fs_file_info_t)
    IO_OP_FS_REMOVE,    // remove(path); raw_result is 0 or -errno
    IO_OP_FS_MKDIR,     // mkdir(path, 0777); EEXIST is success, as mkdir -p
    IO_OP_DIR_OPEN,     // opendir(path); writes dir->dirp
    IO_OP_DIR_NEXT,     // readdir(dir->dirp); writes dir->entry_buf or dir->entry_eof
    IO_OP_DIR_CLOSE,    // closedir(dir->dirp); clears dir->dirp
    IO_OP_SPAWN,        // posix_spawnp(job->spawn) if not yet launched; one chunk of out/err; reap at EOF
} io_op_t;

// FileInfo struct exposed to YAFL via the [foreign,final] _FileInfo class
// and the fs_fi_* accessors.  Allocated on a worker before STAT dispatch
// so the IO thread can write into the int32 fields without touching the
// GC.  is_mutable=1 keeps the pointer stable across the IO thread call.
typedef struct {
    object_t parent;
    int32_t  size;
    int32_t  mtime;
    int32_t  mode;
    bool     is_dir;
    bool     is_regular;
} fs_file_info_t;

VTABLE_DECLARE_STRUCT(fs_file_info_vtable, 0);
HIDDEN extern struct fs_file_info_vtable FS_FILE_INFO_VTABLE;


// Directory cursor.  Mirror of io_t but for opendir/readdir/closedir.
// is_mutable=1 keeps the page from being compacted so the IO thread can
// hold a raw `&dir->entry_buf[0]` across syscalls.
typedef struct {
    object_t       parent;
    DIR*           dirp;
    bool           entry_ready;     // NEXT: an entry name was written to entry_buf
    bool           entry_eof;       // NEXT: end of directory stream
    char           entry_buf[NAME_MAX + 2];
} dir_t;

VTABLE_DECLARE_STRUCT(dir_vtable, 0);
HIDDEN extern struct dir_vtable DIR_VTABLE;


// A running subprocess: the state the IO thread and the workers share, from
// launch to the result. A GC object on an is_mutable page, so it never moves:
// the IO thread holds raw pointers into it (the argument table, the chunk
// buffers) across syscalls, like io_t.buf. The IO thread must not touch the
// GC, and #231 took the runtime's own calls to libc's allocator away, so the
// child's output is drained a chunk at a time: each IO_OP_SPAWN job launches
// the child if it has not started, fills the two chunks from one poll, and
// posts back; its finisher, on a worker, appends the chunks to `output` and
// `error_output` and dispatches the next job, until both pipes are closed and
// the child has been reaped.
//
// Variable length: `arguments` holds argument_count+1 pointers (the
// NULL-terminated argv), then the NUL-separated program and arguments they
// point into. GC pointer fields come first, within the 64 words the pointer
// mask covers.
enum { SPAWN_CHUNK = 4096 };   // bytes per stream per round trip
typedef struct spawn {
    object_t        parent;
    struct io_job*  origin;           // GC: the first job, whose task the caller awaits
    str_t           output;           // GC: stdout captured so far (workers only)
    str_t           error_output;     // GC: stderr captured so far (workers only)
    int32_t         length;           // bytes in `arguments` (array_len_offset)
    int32_t         argument_count;   // program included
    int32_t         exit_code;        // child exit status, or -signal if signalled
    bool            launched;         // IO thread: the child has been spawned
    bool            finished;         // IO thread: both pipes closed, child reaped
    pid_t           process_id;
    int             output_pipe;      // read end of the child's stdout, -1 once closed
    int             error_pipe;       // read end of the child's stderr, -1 once closed
    int32_t         output_chunk_length;   // bytes the IO thread put in output_chunk this round
    int32_t         error_chunk_length;
    char            output_chunk[SPAWN_CHUNK];
    char            error_chunk[SPAWN_CHUNK];
    _Alignas(char*) char arguments[];
} spawn_t;

VTABLE_DECLARE_STRUCT(spawn_vtable, 0);
HIDDEN extern struct spawn_vtable SPAWN_VTABLE;


// Result of a finished subprocess, exposed to YAFL via the [foreign,final]
// _SpawnResult class.  Built entirely on a worker in the finisher, so unlike
// the IO-thread-written structs it needs no is_mutable pinning.
typedef struct {
    object_t  parent;
    str_t     out;
    str_t     err;
    int32_t   exit_code;
} spawn_result_t;

VTABLE_DECLARE_STRUCT(spawn_result_vtable, 0);
HIDDEN extern struct spawn_result_vtable SPAWN_RESULT_VTABLE;

// IO job.  Embeds task_obj_t as first field so (task_obj_t*)job is the
// task the caller holds.  Allocated on a worker before suspension.
//
// All bytes the IO thread reads or writes flow through `io->buf` or the job's
// own `path`, which live on `is_mutable=1` pages that the GC will not compact.
// The job itself carries no caller-supplied pointers: there is nothing else
// for the IO thread to dereference.  Every GC-managed field is grouped at
// the start of the struct so the vtable's pointer mask stays compact and
// the GC has all reachable references in one cache line.
typedef struct io_job {
    task_str_t              task;              // GC: callback.o, result.head (see _io_resolve)
    io_t*                   io;                // GC: IO target handle (NULL for dir ops)
    fs_file_info_t*         fs_aux;            // GC: pre-allocated FileInfo for STAT, NULL otherwise
    dir_t*                  dir;               // GC: dir target handle (NULL for io ops)
    struct spawn*           spawn;             // GC: SPAWN state, NULL otherwise

    // Runs on a worker after the IO. Returns the job whose task now has its
    // result, or NULL when there is more to do first.
    struct io_job*          (*finisher)(struct io_job*);
    io_op_t                 op;
    int32_t                 length;            // bytes in `path` (array_len_offset)
    int32_t                 caller_length;     // REFILL: caller's requested length
    int32_t                 raw_result;        // bytes moved, 0 for EOF, -errno on failure
    char                    open_mode[4];      // "r", "w", "a"
    bool                    eof;               // REFILL: 0 bytes + feof()

    // Non-GC links, under _io_lock except where said. A job handed to the IO
    // threads is a root until its finisher has run: `root_next`, `root_prev`.
    // `next` is its place in the queue to them and then, pushed without a lock,
    // in the list of jobs done.
    struct io_job*          next;
    struct io_job*          root_next;
    struct io_job*          root_prev;

    char                    path[];            // the path an operation names, NUL-terminated
} io_job_t;

VTABLE_DECLARE_STRUCT(io_vtable, 16);
VTABLE_DECLARE_STRUCT(io_job_vtable, 0);

HIDDEN extern struct io_vtable IO_VTABLE;
HIDDEN extern struct io_job_vtable IO_JOB_VTABLE;

// Private threadpool lifecycle and submission.
HIDDEN void _io_threadpool_init(void);
HIDDEN void _io_enqueue(io_job_t* job);        // hand a job to the IO threads
HIDDEN void _io_finished(io_job_t* job);       // its finisher has run
HIDDEN void _io_finish(object_t* job, object_t* unused);   // on a worker, once the IO is done
HIDDEN extern _Atomic(int32_t) io_jobs_in_flight;

#endif
