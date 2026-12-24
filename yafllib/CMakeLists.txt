cmake_minimum_required(VERSION 3.19)
project(yafl LANGUAGES C)

set(CMAKE_C_STANDARD 11)
set(CMAKE_C_STANDARD_REQUIRED ON)
set(CMAKE_C_EXTENSIONS OFF)   # strict ISO C (-std=c11), not gnu11; POSIX via feature-test macros in yafl.h

# Source files excluding main.c
set(SRC_FILES
    hash.c
    integer.c
    log.c
    float.c
    io.c
    io_thread.c
    object.c
    gc_stats.c
    gc_debug.c
    primitive.c
    prof.c
    heapprof.c
    stackguard.c
    str.c
    task.c
    exepath.c
    tempdir.c
    thread.c
    yafl.c
    lazy.c
    mmap.c
    version.c
)

# The diagnostics — the profiler, the heap profiler and the heap hunt — take
# their memory from libc's allocator, which the rest of the runtime does not
# call directly (#231). OFF builds the runtime for a target without a libc heap (an
# embedded system): they become stubs (see YAFL_DIAGNOSTICS in yafl.h).
option(YAFL_DIAGNOSTICS "Build the profiler, heap profiler and heap hunt (they use libc's allocator)" ON)
# Every target that compiles the runtime's sources gets it, tests included.
set(YAFL_DIAGNOSTICS_DEFINITION YAFL_DIAGNOSTICS=$<BOOL:${YAFL_DIAGNOSTICS}>)

# The YAFL version (#228), from git: version.cmake writes it into
# yafl_version.h for version.c, and into yafl_version.txt for the installer's
# name (the top-level CMakeLists). It runs on every build (a custom target is
# always out of date) and rewrites the header only when the version changed,
# so a new commit is never missed and an unchanged one rebuilds nothing.
set(YAFL_VERSION_DIR ${CMAKE_CURRENT_BINARY_DIR}/version)
add_custom_target(yafl_version
    COMMAND ${CMAKE_COMMAND} -DSOURCE_DIR=${CMAKE_CURRENT_SOURCE_DIR}
            -DOUTPUT_DIR=${YAFL_VERSION_DIR}
            -P ${CMAKE_CURRENT_SOURCE_DIR}/version.cmake
    BYPRODUCTS ${YAFL_VERSION_DIR}/yafl_version.h ${YAFL_VERSION_DIR}/yafl_version.txt
    COMMENT "Reading the YAFL version from git")

# Static library only — programs link the runtime statically, so there is no
# shared libyafl.so. The shipped runtime is held to a clean -Wall -Wextra -Werror
# bar under strict ISO C. main.c and the C test harnesses are held to the SAME
# bar: leaving them ungated let warnings accumulate silently, and each one that
# did turned out to mark a real defect (a discarded assertion, a main that never
# published argv, a `^` mis-parsed inside a `|`).
#
# add_yafl_runtime: the runtime archive as it ships, with `diagnostics` as
# YAFL_DIAGNOSTICS. One definition, so the archive test_no_libc_allocator
# checks is built exactly like the shipped one.
function(add_yafl_runtime name diagnostics)
    add_library(${name} STATIC ${SRC_FILES})
    add_dependencies(${name} yafl_version)
    target_include_directories(${name} PRIVATE ${YAFL_VERSION_DIR})
    target_link_libraries(${name} PRIVATE m)
    target_compile_options(${name} PRIVATE -Wall -Wextra -Werror)
    target_compile_definitions(${name} PRIVATE YAFL_DIAGNOSTICS=${diagnostics})
    # The shipped runtime is optimised (-O3) so every program that links it is fast
    # and small, regardless of build type.
    target_compile_options(${name} PRIVATE -O3)
    # Optimised, so NDEBUG too: no asserts ship. A Debug configuration keeps them.
    target_compile_definitions(${name} PRIVATE $<$<NOT:$<CONFIG:Debug>>:NDEBUG>)
    # Per-function/data sections so a program linking the archive can drop the
    # runtime functions it never reaches (clang -Wl,--gc-sections at link time).
    target_compile_options(${name} PRIVATE -ffunction-sections -fdata-sections)
    # Position-independent code: gcc on Ubuntu and Debian builds PIE executables
    # by default, and a non-PIC archive fails to link into one (R_X86_64_32
    # relocations "can not be used when making a PIE object"). The archive ships
    # inside system.yl, so it has to link everywhere the installer goes.
    target_compile_options(${name} PRIVATE -fPIC)
endfunction()

add_yafl_runtime(yafl_static $<BOOL:${YAFL_DIAGNOSTICS}>)
set_target_properties(yafl_static PROPERTIES OUTPUT_NAME yafl)

# Create executable with main.c
add_executable(yafl_exec main.c ${SRC_FILES})
add_dependencies(yafl_exec yafl_version)
target_include_directories(yafl_exec PRIVATE ${YAFL_VERSION_DIR})
target_link_libraries(yafl_exec PRIVATE m)
target_compile_options(yafl_exec PRIVATE -Wall -Wextra -Werror)
target_compile_definitions(yafl_exec PRIVATE ${YAFL_DIAGNOSTICS_DEFINITION})

# The runtime is NOT installed to the C standard locations (lib/, include/).
# It ships only inside the System library at ${prefix}/lib/yafl/system.yl, which the
# top-level CMakeLists stages from the build-tree yafl_static archive + yafl.h.
# Programs are statically linked, so nothing yafl lands on clang's default paths.


# ---- Tests ----
enable_testing()

# Source files excluding main.c
set(TEST_SRC_FILES
    hash.c
    integer.c
    log.c
    float.c
    io.c
    io_thread.c
    object.c
    gc_stats.c
    gc_debug.c
    primitive.c
    prof.c
    heapprof.c
    stackguard.c
    str.c
    task.c
    exepath.c
    tempdir.c
    thread.c
    yafl.c
    lazy.c
    mmap.c
)

function(add_yafl_test name)
    add_executable(${name} tests/${name}.c ${TEST_SRC_FILES})
    target_include_directories(${name} PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
    target_link_libraries(${name} PRIVATE m)
    target_compile_options(${name} PRIVATE -Wall -Wextra -Werror)
    target_compile_definitions(${name} PRIVATE ${YAFL_DIAGNOSTICS_DEFINITION})
    add_test(NAME ${name} COMMAND ${name})
    # Run every C test with heap poisoning on: reclaimed objects are wiped with
    # 0x42 and the scanner aborts on any live->reclaimed edge, so a GC
    # use-after-free fails the suite deterministically instead of silently
    # reading stale memory. Production default is off (YAFL_GC_POISON unset).
    set_tests_properties(${name} PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1")
endfunction()

# test_no_libc_allocator: the runtime as an embedded build has it — without
# diagnostics — calls none of libc's allocator (#231). nm lists each object's
# undefined symbols; any allocator entry point among them fails the test.
# ctest never builds, so the archive is part of the default build.
add_yafl_runtime(yafl_no_diagnostics 0)
add_test(NAME test_no_libc_allocator
         COMMAND ${CMAKE_COMMAND} -DNM=${CMAKE_NM} -DARCHIVE=$<TARGET_FILE:yafl_no_diagnostics>
                 -P ${CMAKE_CURRENT_SOURCE_DIR}/tests/no_libc_allocator.cmake)

add_yafl_test(test_integer)
add_yafl_test(test_str)
add_yafl_test(test_gc)
add_yafl_test(test_io)
add_yafl_test(test_task)
# test_backlog_zero: YAFL_TASK_BACKLOG=0 closes the pool to new work — the
# compilers' run-in-place / degrade-to-lazy tests rely on it.
add_yafl_test(test_backlog_zero)
set_tests_properties(test_backlog_zero PROPERTIES ENVIRONMENT "YAFL_TASK_BACKLOG=0")
add_yafl_test(test_io_stress)
add_yafl_test(test_gc_stress)
add_yafl_test(test_gc_min)
add_yafl_test(test_gc_step)
add_yafl_test(test_gc_ring)
# test_gc_min2: raw-pthread repro of the snapshot-smear window (a thread's
# allocations between cycle start and its own root scan land on pages taken
# into the current cycle, with no birth protection). Closed by the allocate-
# black-in-window guard in _object_alloc — this test is its regression test.
add_yafl_test(test_gc_min2)
# test_gc_min2_window: the same, with a 20 us sleep between a root store's
# barrier and the store, so collections open inside that window. One opening
# there must wait for the store (THE OPENING HANDSHAKE, object.c): a cycle
# that scanned a thread before it landed could lose the slot's previous
# occupant, loaded by that thread after its scan.
add_executable(test_gc_min2_window tests/test_gc_min2.c ${TEST_SRC_FILES})
target_include_directories(test_gc_min2_window PRIVATE ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(test_gc_min2_window PRIVATE m)
target_compile_options(test_gc_min2_window PRIVATE -Wall -Wextra -Werror)
target_compile_definitions(test_gc_min2_window PRIVATE BARRIER_WINDOW_NS=20000)
add_test(NAME test_gc_min2_window COMMAND test_gc_min2_window)
set_tests_properties(test_gc_min2_window PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1")
# test_gc_publish_step: stepped by hand. An object allocated before the cycle
# opens is stored into a root after it opens and dropped before this thread's
# scan; only the root read that follows every stack marks it. (test_gc_step's
# object is allocated inside the opening window, so allocate-black marks it.)
add_yafl_test(test_gc_publish_step)
# test_gc_lazy_step: the same for a waiter CASed into a global lazy stub's
# flag root by lazy_enqueue_waiter, before and after this thread's scan.
add_yafl_test(test_gc_lazy_step)
# test_gc_tagged_task: a task referenced only by a TASK-tagged word — a pending
# result, in a heap field or a stack slot — survives a cycle.
add_yafl_test(test_gc_tagged_task)
# All three drive the collector by hand on one thread.
set_tests_properties(test_gc_publish_step test_gc_lazy_step test_gc_tagged_task PROPERTIES ENVIRONMENT
    "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_gen: stepped test of immutability-based generations — promotion after
# GC_PROMOTE_AFTER prunes, exemption from minors, reclamation by a major.
add_yafl_test(test_gc_gen)
# test_gc_old_late_write: stepped. A late write into an old page between the
# cycle's START and the writer's own root scan is traced only because the end
# of SCAN_ROOTS demotes the pages late writes touched; without that the value
# is reclaimed while the old object points at it.
add_yafl_test(test_gc_old_late_write)
set_tests_properties(test_gc_old_late_write PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_cards: stepped. Old stays old: a page whose objects point at young
# ones promotes with those objects carded, minors trace the cards, and a
# major keeps old pages old.
add_yafl_test(test_gc_cards)
set_tests_properties(test_gc_cards PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_old_compact: stepped. A major compacts a sparse old page into a page
# born old: the copy keeps its stamp and card, old referrers reach it through
# the forwarder until the next major rewrites them.
add_yafl_test(test_gc_old_compact)
set_tests_properties(test_gc_old_compact PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_sparse_compact: stepped. Once the bands meet, compaction empties a
# half-full page in a nearly-free block, and leaves one in a busy block (#134).
add_yafl_test(test_gc_sparse_compact)
set_tests_properties(test_gc_sparse_compact PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_old_stub_card: stepped. An old forwarding stub keeps its card, so a
# minor rewrites its body when a young referent moves: a reader that reaches
# the stub through an old referrer, before the next major, reads live data.
add_yafl_test(test_gc_old_stub_card)
set_tests_properties(test_gc_old_stub_card PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_pin_set: stepped. object_pin_set (the runtime half of
# `__builtin_pin_set__`) on each path: a fill before this thread's root scan,
# a taken slot, a peer's pin, a moved object (through the stale pointer) and
# an old object (carded).
add_yafl_test(test_gc_pin_set)
set_tests_properties(test_gc_pin_set PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_object_same: stepped. object_same (reference identity for library
# code, issue #73) is true across forwarding stubs and chains — hand-built and
# from a real compaction — and false for distinct objects.
add_yafl_test(test_gc_object_same)
set_tests_properties(test_gc_object_same PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_card_compact: stepped. A young page that a carded old object points
# into is compacted in a minor, and the card's trace rewrites the old object's
# field to the copy before the forwarder's slot can be reclaimed.
add_yafl_test(test_gc_card_compact)
set_tests_properties(test_gc_card_compact PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_dwell: once a cycle ends, the next opens only after the dwell's
# pages have been allocated (natural pacing, one worker).
add_yafl_test(test_gc_dwell)
set_tests_properties(test_gc_dwell PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_heap_goal: how far the heap grows before the collector works harder
# follows what is live, not YAFL_HEAP_SIZE (#242). _small: live data past the
# goal of a small ceiling still leaves a dwell between cycles.
add_yafl_test(test_gc_heap_goal)
set_tests_properties(test_gc_heap_goal PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
add_test(NAME test_gc_heap_goal_small COMMAND test_gc_heap_goal)
set_tests_properties(test_gc_heap_goal_small PROPERTIES ENVIRONMENT
    "YAFL_GC_POISON=1;YAFL_THREADS=1;YAFL_HEAP_SIZE=48m")
# test_gc_costly_goal: a program whose collections are costly is given more room
# before the collector works harder, not held to the goal of a cheap one (#242).
add_yafl_test(test_gc_costly_goal)
set_tests_properties(test_gc_costly_goal PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_tight_runs: a tight heap collects back to back while arrays that are
# large against its free pages are allocated, and dwells again long after.
add_yafl_test(test_gc_tight_runs)
set_tests_properties(test_gc_tight_runs PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_stalled_dwell: an allocator stalled in the reserve gate opens the next
# cycle itself, dwell or no dwell: it allocates nothing, so none would end.
add_yafl_test(test_gc_stalled_dwell)
set_tests_properties(test_gc_stalled_dwell PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_write_once_step: stepped. While a cycle marks, a store that
# overwrites nothing stays inline only once its thread's root scan is done;
# before it, the store owes the insertion half and calls out.
add_yafl_test(test_gc_write_once_step)
set_tests_properties(test_gc_write_once_step PROPERTIES ENVIRONMENT
    "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_misaligned_root: stepped. An object referenced only by a pointer at
# a misaligned stack address (an optimiser's aggregate slice can put one at
# 4 mod 8) survives full cycles: the conservative stack scan looks at every
# byte offset, not only word-aligned ones.
add_yafl_test(test_gc_misaligned_root)
set_tests_properties(test_gc_misaligned_root PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_pressure: a ratcheting live set plus churn whose objects live a few
# cycles before dying, in a deliberately small heap. Guards the near-full
# machinery: the pressure backstop in gc_page_alloc, the relocation reserve,
# and majors demoting DIRTY old pages (whose force-mark otherwise retains
# their garbage forever — the bug that made yspell abort in any heap < 1 GiB).
add_yafl_test(test_gc_pressure)
# test_gc_stale_mark: remote conservative marks from stale stack words, aimed
# at objects that die and are pruned in between. A mark must never bring a
# dead slot back, nor lead the marker into one.
add_yafl_test(test_gc_stale_mark)
add_test(NAME test_gc_stale_mark_poison COMMAND test_gc_stale_mark)
set_tests_properties(test_gc_stale_mark_poison PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1")
# The collector dwells between cycles (YAFL_GC_IDLE_PAGES), so a small test
# sees few cycles. The _eager variants run cycles back to back, poisoned, so
# the GC tests keep crossing as many cycle boundaries as their work allows.
foreach(t test_gc test_gc_stress test_gc_ring test_gc_min test_gc_min2 test_gc_pressure test_gc_gen test_gc_late_pin_race test_pin test_large_objects test_str test_io_stress)
    add_test(NAME ${t}_eager COMMAND ${t})
    set_tests_properties(${t}_eager PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_GC_IDLE_PAGES=0")
endforeach()
# test_gc_mesh: every worker mutates and reads one shared graph within the
# sharing contract — mutable cells under their pin, immutable mailboxes read
# lock-free and filled write-once (object_pin_set) — trading young chains
# between workers. Aimed at weakly-ordered machines; the soak script
# (tests/gc_soak.py) runs it long.
add_yafl_test(test_gc_mesh)
set_tests_properties(test_gc_mesh PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;MESH_STEPS=50000")
add_test(NAME test_gc_mesh_eager COMMAND test_gc_mesh)
set_tests_properties(test_gc_mesh_eager PROPERTIES ENVIRONMENT
    "YAFL_GC_POISON=1;YAFL_GC_IDLE_PAGES=0;MESH_STEPS=50000")
# test_gc_fwd_chain: compaction forwarding chains (A -> B -> C via a head stub
# pinned by a conservative stack slot) must path-compress when scanned — the
# head's forward word snaps to the tail and the bypassed middle stub's page
# is reclaimed.
add_yafl_test(test_gc_fwd_chain)
# test_gc_step2: single-stepped transitive (root->holder->child) scenario; it
# PASSES, but only because the conservative stack/register scan leaks the
# child's address — it cannot demonstrate the hazard it describes. Kept in
# tests/ as documentation, not registered.
add_yafl_test(test_parallel)
add_yafl_test(test_prof)
add_yafl_test(test_heapprof)
add_yafl_test(test_heapprof2)
add_yafl_test(test_heapprof3)
# test_heapprof_chain: stepped. The census counts objects first marked from
# the page their marker is scanning (#134).
add_yafl_test(test_heapprof_chain)
set_tests_properties(test_heapprof_chain PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
add_yafl_test(test_tempdir)
add_yafl_test(test_exe_path)
add_yafl_test(test_mmap)
# test_mmap_blocks: once the bands meet, single pages fill busy blocks before
# nearly-free ones (#134). Own binary: it fills a small heap.
add_yafl_test(test_mmap_blocks)
# test_mmap_heap_end: a full heap whose last block is only partly real aborts
# out of memory instead of handing out a page past its end (#134).
add_yafl_test(test_mmap_heap_end)
add_yafl_test(test_large_objects)
add_yafl_test(test_pin)
add_yafl_test(test_vtable_lookup)
# test_gc_late_pin_race: a late pin racing its object's page into the old
# generation. Builds its own object.c with YAFL_GC_RACE_PROBE, which hooks the
# two windows of the promotion — before the OLD stamps (the pin's fast path,
# caught by the stamp's re-check) and after them (the pin reports the write) —
# so the test can land a late write in either deterministically. Without the
# protocol the page promotes holding an untraced young edge and the next minor
# reclaims the referent.
add_yafl_test(test_gc_late_pin_race)
target_compile_definitions(test_gc_late_pin_race PRIVATE YAFL_GC_RACE_PROBE=1)
set_tests_properties(test_gc_late_pin_race PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;RACE_WINDOW=1")
add_test(NAME test_gc_late_pin_race_unstamped COMMAND test_gc_late_pin_race)
set_tests_properties(test_gc_late_pin_race_unstamped PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;RACE_WINDOW=0")
# test_lazy_runner: exactly one caller of lazy_acquire holds the gate, and
# every waiter is completed, even when the holder releases between a waiter's
# enqueue and its return. Builds its own lazy.c with YAFL_LAZY_RACE_PROBE,
# which hooks that window.
add_yafl_test(test_lazy_runner)
target_compile_definitions(test_lazy_runner PRIVATE YAFL_LAZY_RACE_PROBE=1)
# test_gc_start_handshake: stepped, with a declared peer thread. The cycle
# opens only once every thread has acknowledged it at a safe point, so a
# store whose barrier read the flag down cannot land after a scan.
add_yafl_test(test_gc_start_handshake)
set_tests_properties(test_gc_start_handshake PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_static_store: stepped. A store into a static object (a global's lazy
# stub) whose barrier ran before the cycle opened, landing after, is seen by
# the declared-roots read that follows every stack.
add_yafl_test(test_gc_static_store)
set_tests_properties(test_gc_static_store PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_late_requeue: stepped. A rescan request that arrives after marking
# has retired must not take its page out of the cycle's prune. Builds its own
# object.c with YAFL_GC_RETIRE_PROBE, which hooks the moment marking retires.
add_yafl_test(test_gc_late_requeue)
target_compile_definitions(test_gc_late_requeue PRIVATE YAFL_GC_RETIRE_PROBE=1)
set_tests_properties(test_gc_late_requeue PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_pump_window: stepped. A rescan request a pump has taken off the
# reprocess ring, but not yet delivered, must keep marking from retiring.
# Builds its own object.c with YAFL_GC_PUMP_PROBE, which hooks that window.
add_yafl_test(test_gc_pump_window)
target_compile_definitions(test_gc_pump_window PRIVATE YAFL_GC_PUMP_PROBE=1)
set_tests_properties(test_gc_pump_window PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_overflow_window: stepped. A mark the full reprocess ring drops after
# the tail has read the overflow flag must keep marking from retiring. Builds
# its own object.c with YAFL_GC_OVERFLOW_PROBE, which hooks that window.
add_yafl_test(test_gc_overflow_window)
target_compile_definitions(test_gc_overflow_window PRIVATE YAFL_GC_OVERFLOW_PROBE=1)
set_tests_properties(test_gc_overflow_window PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_reset_window: stepped. The overflow re-scan must not empty a
# reprocess-ring slot a pump has already claimed (issue #132). Builds its own
# object.c with YAFL_GC_RESET_PROBE, which hooks the re-scan's ring reset.
add_yafl_test(test_gc_reset_window)
target_compile_definitions(test_gc_reset_window PRIVATE YAFL_GC_RESET_PROBE=1)
set_tests_properties(test_gc_reset_window PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_claim_epoch: stepped. The overflow re-scan must not bump the epoch
# while a page is claimed (#148). Builds its own object.c with
# YAFL_GC_RESET_PROBE and YAFL_GC_PUBLISH_PROBE, which hook the re-scan's
# decision and a claim's publication.
add_yafl_test(test_gc_claim_epoch)
target_compile_definitions(test_gc_claim_epoch PRIVATE YAFL_GC_RESET_PROBE=1 YAFL_GC_PUBLISH_PROBE=1)
set_tests_properties(test_gc_claim_epoch PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_pace_rate: the pacing rates' definition (scan and prune alike) —
# base while the heap is at most half full, doubling each time the free heap
# halves, capped.
add_yafl_test(test_gc_pace_rate)
# test_gc_ring_lap_window: stepped. A reprocess-ring push must not overwrite an
# entry a pump has claimed but not yet taken (issue #132). Builds its own
# object.c with YAFL_GC_LAP_PROBE, which hooks the pump between claim and take.
add_yafl_test(test_gc_ring_lap_window)
target_compile_definitions(test_gc_ring_lap_window PRIVATE YAFL_GC_LAP_PROBE=1)
set_tests_properties(test_gc_ring_lap_window PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_writer_window: stepped. A mutator between setting a mark bit and
# pushing the page on the reprocess ring must keep marking from retiring.
# Builds its own object.c with YAFL_GC_WRITER_PROBE, which hooks that window.
add_yafl_test(test_gc_writer_window)
target_compile_definitions(test_gc_writer_window PRIVATE YAFL_GC_WRITER_PROBE=1)
set_tests_properties(test_gc_writer_window PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_late_handoff: stepped. A page handed over after the mark tail's
# final check must not stay on the hand-off stack into the next cycle (#134).
# Builds its own object.c with YAFL_GC_HANDOFF_PROBE, which hooks that check.
add_yafl_test(test_gc_late_handoff)
target_compile_definitions(test_gc_late_handoff PRIVATE YAFL_GC_HANDOFF_PROBE=1)
set_tests_properties(test_gc_late_handoff PROPERTIES TIMEOUT 120 ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_late_mark: stepped. A mutator's mark landing after marking closed
# must not hide its page from the next cycle (#134). Builds its own object.c
# with YAFL_GC_HANDOFF_PROBE, for the test helpers.
add_yafl_test(test_gc_late_mark)
target_compile_definitions(test_gc_late_mark PRIVATE YAFL_GC_HANDOFF_PROBE=1)
set_tests_properties(test_gc_late_mark PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_late_old_mark: stepped. A mutator's mark held over into the next
# cycle must not hand an old page over to a minor (#134). Builds its own
# object.c with YAFL_GC_HANDOFF_PROBE, for the test helpers.
add_yafl_test(test_gc_late_old_mark)
target_compile_definitions(test_gc_late_old_mark PRIVATE YAFL_GC_HANDOFF_PROBE=1)
set_tests_properties(test_gc_late_old_mark PROPERTIES ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")
# test_gc_old_garbage: old data dropped without the old generation growing, then
# the heap filled with data that never promotes: the reserve gate must have a
# major free the old garbage rather than give up (#134).
add_yafl_test(test_gc_old_garbage)
set_tests_properties(test_gc_old_garbage PROPERTIES TIMEOUT 300 ENVIRONMENT "YAFL_GC_POISON=1;YAFL_THREADS=1")

