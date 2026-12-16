cmake_minimum_required(VERSION 3.19)
project(yafl_meta LANGUAGES C)

# Top-level driver.  Build and install with:
#   cmake -B build -DCMAKE_INSTALL_PREFIX=/usr/local
#   cmake --build build -j$(nproc)
#   cmake --build build --target yaflc
#   cmake --install build
#
# This builds:
#   - yafllib       → libyafl.so / libyafl.a / yafl.h
#   - System lib    → lib/yafl/system.yl  (.yl zip: yafl.toml + stdlib sources + yafl.h + libyafl.a)
#   - yaflc         → the YAFL compiler, written in YAFL (on request: see below)
#   - compiler/     → the Python compiler, which builds yaflc. Local use only:
#                     it is NOT installed.
# and installs yaflc, System and System::Test under ${CMAKE_INSTALL_PREFIX}.
# yaflc finds libraries under ${CMAKE_INSTALL_PREFIX}/lib/yafl (override with
# the YAFL_PATH env var).
#
# `examples/` is deliberately NOT built here: it is a standalone sample project
# that consumes the *installed* `yaflc`, so build it separately after installing
# (cd examples && cmake -B build && cmake --build build).

add_subdirectory(yafllib)
add_subdirectory(compiler)

# ── System library staging & install ──────────────────────────────────────────
# Assemble a self-contained System library: the stdlib YAFL sources, a generated
# manifest, and copies of yafl.h + libyafl.a beside them. Identical in the build
# tree and once installed, so the compiler resolves `System` the same way in both.
find_package(Python3 REQUIRED COMPONENTS Interpreter)

set(YAFL_SYSTEM_YL ${CMAKE_BINARY_DIR}/stage/system.yl)
add_custom_target(package_system_library ALL
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_SOURCE_DIR}/compiler/libraries.py package-system
            ${YAFL_SYSTEM_YL}
            ${CMAKE_SOURCE_DIR}/compiler/stdlib
            ${CMAKE_SOURCE_DIR}/yafllib/yafl.h
            $<TARGET_FILE:yafl_static>
    DEPENDS yafl_static
    COMMENT "Packaging the System library (system.yl)")

# Installed as a single .yl zip: ${prefix}/lib/yafl/system.yl
install(FILES ${YAFL_SYSTEM_YL} DESTINATION lib/yafl)

# System::Test — the `--test` runner — ships beside System, staged and installed
# the same way. Before this an installed compiler could not build a test binary
# at all: only the from-source Python compiler found it, through its dev
# fallback into compiler/libs/.
set(YAFL_STAGE_DIR ${CMAKE_BINARY_DIR}/stage)
add_custom_target(stage_system_test ALL
    COMMAND ${CMAKE_COMMAND} -E copy_directory
            ${CMAKE_SOURCE_DIR}/compiler/libs/system-test ${YAFL_STAGE_DIR}/system-test
    COMMENT "Staging the System::Test library")
install(DIRECTORY ${CMAKE_SOURCE_DIR}/compiler/libs/system-test DESTINATION lib/yafl)

# ── The compiler ──────────────────────────────────────────────────────────────
# yaflc, the YAFL compiler, built by the Python compiler exactly as the test
# gate builds its -O3 fixture (build_bootstrap.py, reusing a verified cached
# build when it can). Only on request, not part of ALL: a Python build takes
# ~20 minutes, and the test gate builds its own copy anyway.
#   cmake --build build --target yaflc
# `cmake --install` fails, naming the file, if it has not been built.
set(YAFLC_BIN ${CMAKE_BINARY_DIR}/yaflc)
add_custom_target(yaflc
    COMMAND ${CMAKE_COMMAND} -E env YAFL_LIBYAFL_A=$<TARGET_FILE:yafl_static> PYTHONHASHSEED=0
            ${Python3_EXECUTABLE} build_bootstrap.py -O 3 -o ${YAFLC_BIN} --c-output ${YAFLC_BIN}.c
            --reuse -L ${YAFL_STAGE_DIR}
    WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/compiler
    COMMENT "Building yaflc")
add_dependencies(yaflc yafl_static package_system_library stage_system_test)
install(PROGRAMS ${YAFLC_BIN} DESTINATION bin)

# ── The self-installing script ─────────────────────────────────────────────────
# One relocatable file for Linux users: a shell script with the tarball —
# yaflc and the self-contained System library (system.yl bundles yafl.h and
# libyafl.a) — embedded after it. Only on request, not part of ALL: it depends
# on yaflc, a ~20-minute build:
#   cmake --build build --target installer    ->  build/package/yafl-<version>-linux-<arch>.sh
# Run the script with --install to install (default prefix ~/.local); the
# installed yaflc finds the System library under its own prefix. --add-path
# puts the prefix's bin on the PATH in the shell config; --with-skills
# installs the YAFL skill (packaging/skills) for the agent harnesses found
# (~/.claude, ~/.config/opencode, ~/.agents); --with-vscode installs the VS
# Code extension (vscode-yafl/) when ~/.vscode is present.
set(YAFL_PACKAGE_DIR ${CMAKE_BINARY_DIR}/package)
# The folder the archive is staged in; the script itself is named by make_installer.sh.
set(YAFL_PACKAGE_STAGING yafl-linux-${CMAKE_SYSTEM_PROCESSOR})
add_custom_target(installer
    COMMAND ${CMAKE_COMMAND} -E rm -rf ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}
    COMMAND ${CMAKE_COMMAND} -E make_directory ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}
    COMMAND ${CMAKE_COMMAND} --install ${CMAKE_BINARY_DIR}
            --prefix ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}
    # The YAFL skill travels in the archive for --with-skills; it is not part
    # of the from-source install, so it is staged here rather than by an
    # install() rule. The VS Code extension travels likewise for
    # --with-vscode, as a .vsix with YAFL's version (#228); stage_vscode.sh
    # packages it with its npm dependencies, so the target machine needs no
    # Node.js.
    COMMAND ${CMAKE_COMMAND} -E copy_directory
            ${CMAKE_SOURCE_DIR}/packaging/skills
            ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}/share/yafl/skills
    COMMAND sh ${CMAKE_SOURCE_DIR}/packaging/stage_vscode.sh
            ${CMAKE_SOURCE_DIR}/vscode-yafl
            ${CMAKE_BINARY_DIR}/yafllib/version/yafl_version.txt
            ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}/share/yafl
    # The archive ships the STRIPPED yaflc (#229): the port is linked with -g
    # so the copy in the build tree stays debuggable — CI reads core dumps
    # against it — but the debug info describes the port's own generated C, and
    # the YAFL sources it came from are in the repository anyway; it made the
    # packaged binary nearly five times the size it needs to be (30.7 MB
    # against 6.6 MB). Only the staged copy is stripped; the build tree's keeps
    # its -g.
    COMMAND sh ${CMAKE_SOURCE_DIR}/packaging/strip_for_package.sh
            ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}/bin/yaflc
    # The archive holds bin/, lib/ and share/ at its root, packed from inside
    # the staging dir. chdir rather than WORKING_DIRECTORY: the package dir
    # may not exist when the shell starts, and `cd` into a missing directory
    # fails before the tar command (which creates it) ever runs.
    COMMAND ${CMAKE_COMMAND} -E chdir ${YAFL_PACKAGE_DIR}/${YAFL_PACKAGE_STAGING}
            ${CMAKE_COMMAND} -E tar czf ${YAFL_PACKAGE_DIR}/payload.tar.gz bin lib share
    # The script is named with the version (#228), read from the file the
    # runtime's build wrote it to: yafl-<version>-linux-<arch>.sh.
    COMMAND sh ${CMAKE_SOURCE_DIR}/packaging/make_installer.sh
            ${CMAKE_SOURCE_DIR}/packaging/installer-header.sh
            ${YAFL_PACKAGE_DIR}/payload.tar.gz
            ${CMAKE_BINARY_DIR}/yafllib/version/yafl_version.txt
            ${YAFL_PACKAGE_DIR} ${CMAKE_SYSTEM_PROCESSOR}
    DEPENDS yaflc package_system_library stage_system_test
    COMMENT "Packaging the self-installing script")

# ── Tests ─────────────────────────────────────────────────────────────────────
# The Python compiler suite is registered as a CTest test, run against the
# runtime archive THIS build produced (via YAFL_LIBYAFL_A) so it never picks up a
# stale libyafl.a. Prefer unittest-parallel if present; fall back to stdlib
# unittest. `ctest` also runs the yafllib C unit tests registered in yafllib/.
enable_testing()
find_program(UNITTEST_PARALLEL unittest-parallel)
# Discovery is pinned to `-s tests -t .` (the suite lives in compiler/tests) so
# it never depends on the runner's default start directory or the cwd.
if(UNITTEST_PARALLEL)
    # -j 0 = all cores. Never a fixed number: it was -j 3 on a 5-core box,
    # which under-subscribed here and would over-subscribe a smaller one.
    set(YAFL_SUITE_CMD ${UNITTEST_PARALLEL} -j 0 -s tests -t .)
else()
    set(YAFL_SUITE_CMD ${Python3_EXECUTABLE} -m unittest discover -s tests -t .)
endif()

# TWO SPEEDS, the slow one opt-in. The port is built — by the Python compiler,
# through the pipeline at that level — at each level the [test] folders run at,
# and each level ends with its own self-compile.
#
#   fast  (default) for PRs and the middle of a sequence of changes: -O3 only,
#         no Python suite, and the port's Python build is reused while the
#         Python compiler is unchanged (build_bootstrap.py --reuse).
#   full  the regression: -O0 to -O3, the Python suite, fresh Python builds.
#
#   cmake -B build -DYAFL_TEST_SPEED=full
set(YAFL_TEST_SPEED fast CACHE STRING "Test path: fast, or full (the regression)")
set_property(CACHE YAFL_TEST_SPEED PROPERTY STRINGS fast full)
if(YAFL_TEST_SPEED STREQUAL "full")
    set(YAFL_PATH_LEVELS 0 1 2 3)
    set(YAFL_BOOTSTRAP_REUSE)
elseif(YAFL_TEST_SPEED STREQUAL "fast")
    set(YAFL_PATH_LEVELS 3)
    set(YAFL_BOOTSTRAP_REUSE --reuse -L ${YAFL_STAGE_DIR})
else()
    message(FATAL_ERROR "YAFL_TEST_SPEED must be full or fast, not '${YAFL_TEST_SPEED}'")
endif()

# A SLICE of the path, so CI can spread the full regression over several
# runners (.github/workflows/full-gate.yml). The slices of a CI run together
# make up the whole path; the defaults are the whole path on one machine.
#
#   YAFL_TEST_LEVELS  the levels whose port build, [test] folders and
#                     self-compile this slice runs: "default" (the path's),
#                     "none", or a list such as "0;1;2". The -O3 level also
#                     owns the collector stress test.
#   YAFL_SUITE_SHARD  on the full path, the part of the Python suite this
#                     slice runs: "1/1" (all of it), "I/N"
#                     (compiler/tests/suite_shard.py), or "off". The suite
#                     drives the -O3 port, so a slice running any of it builds
#                     that port whatever its levels.
#
#   cmake -B build -DYAFL_TEST_SPEED=full -DYAFL_TEST_LEVELS="0;1;2" -DYAFL_SUITE_SHARD=off
set(YAFL_TEST_LEVELS default CACHE STRING
    "Levels this slice runs: default (the path's), none, or a list like 0;1;2")
set(YAFL_SUITE_SHARD 1/1 CACHE STRING
    "Full path: the Python suite shard this slice runs, I/N, or off")
if(YAFL_TEST_LEVELS STREQUAL "default")
    set(YAFL_SLICE_LEVELS ${YAFL_PATH_LEVELS})
elseif(YAFL_TEST_LEVELS STREQUAL "none")
    set(YAFL_SLICE_LEVELS)
else()
    set(YAFL_SLICE_LEVELS ${YAFL_TEST_LEVELS})
    foreach(opt ${YAFL_SLICE_LEVELS})
        if(NOT opt MATCHES "^[0-3]$")
            message(FATAL_ERROR "YAFL_TEST_LEVELS: '${opt}' is not a level 0-3")
        endif()
    endforeach()
endif()
if(NOT YAFL_SUITE_SHARD MATCHES "^(off|[1-9][0-9]*/[1-9][0-9]*)$")
    message(FATAL_ERROR "YAFL_SUITE_SHARD must be I/N or off, not '${YAFL_SUITE_SHARD}'")
endif()
set(YAFL_RUN_SUITE OFF)
if(YAFL_TEST_SPEED STREQUAL "full" AND NOT YAFL_SUITE_SHARD STREQUAL "off")
    set(YAFL_RUN_SUITE ON)
endif()
# The ports this slice builds: one per level it runs, and -O3 for the suite.
set(YAFL_PORT_LEVELS ${YAFL_SLICE_LEVELS})
if(YAFL_RUN_SUITE)
    list(APPEND YAFL_PORT_LEVELS 3)
    list(REMOVE_DUPLICATES YAFL_PORT_LEVELS)
endif()

# The port binary is an INPUT to the suite, not something the tests build: ~25
# modules execute it, and having the first one to ask for it compile the port
# (~10 minutes) while the rest blocked on a lock serialised the parallel run.
# Each is produced once here, as a fixture the tests depend on.
#
# The -O3 port is build/yaflc — the compiler the Python suite, the
# examples and a user run, on either path. The full path's other levels are
# build/yaflc_o<N>. Each keeps the C it was linked from beside it
# (<binary>.c), which its self-compile at the end must reproduce byte for byte.
set(YAFL_BOOTSTRAP_BIN ${YAFLC_BIN})
function(yafl_port_binary opt out)
    if(opt EQUAL 3)
        set(${out} ${YAFL_BOOTSTRAP_BIN} PARENT_SCOPE)
    else()
        set(${out} ${CMAKE_BINARY_DIR}/yaflc_o${opt} PARENT_SCOPE)
    endif()
endfunction()

foreach(opt ${YAFL_PORT_LEVELS})
    yafl_port_binary(${opt} bin)
    add_test(NAME bootstrap_binary_o${opt}
        COMMAND ${CMAKE_COMMAND} -E env YAFL_LIBYAFL_A=$<TARGET_FILE:yafl_static>
                PYTHONHASHSEED=0
                ${Python3_EXECUTABLE} build_bootstrap.py -O ${opt} -o ${bin}
                --c-output ${bin}.c ${YAFL_BOOTSTRAP_REUSE}
        WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/compiler)
    set_tests_properties(bootstrap_binary_o${opt} PROPERTIES
        TIMEOUT 7200
        # One Python build of the port at a time: each takes ~3 GB, and four at
        # once (a hand-run `ctest -j` on the full path) run out of memory.
        RESOURCE_LOCK bootstrap_build
        FIXTURES_SETUP bootstrap_bin_o${opt})
endforeach()

# THE COMPILER UNDER TEST. The port and the Python compiler have parity, so
# either is a drop-in replacement for the other: every behaviour test — the
# Python suite's compile-and-run tests and the YAFL `[test]` folders — runs
# against the one chosen here, through its command line.
#
#   cmake -B build -DYAFL_TEST_COMPILER=python
set(YAFL_TEST_COMPILER port CACHE STRING
    "Compiler the behaviour tests drive: port (build/yaflc) or python (main.py)")
set_property(CACHE YAFL_TEST_COMPILER PROPERTY STRINGS port python)
if(NOT YAFL_TEST_COMPILER MATCHES "^(port|python)$")
    message(FATAL_ERROR "YAFL_TEST_COMPILER must be port or python, not '${YAFL_TEST_COMPILER}'")
endif()
# The compiler under test at one level: the port built at that level, or
# main.py.
function(yafl_test_compiler opt out)
    if(YAFL_TEST_COMPILER STREQUAL "port")
        yafl_port_binary(${opt} bin)
        set(${out} ${bin} PARENT_SCOPE)
    else()
        set(${out} ${CMAKE_COMMAND} -E env PYTHONHASHSEED=0
                   ${Python3_EXECUTABLE} ${CMAKE_SOURCE_DIR}/compiler/main.py PARENT_SCOPE)
    endif()
endfunction()

if(YAFL_RUN_SUITE)
    # PYTHONHASHSEED=0 is REQUIRED, not a nicety: the seven test_bootstrap_c_*
    # modules assert it in setUpClass and error out without it. Because that is a
    # setUpClass failure rather than a test failure, the suite still reported a
    # result — so the byte-parity C comparison across -O0..-O3, the compiler's core
    # contract, silently never ran under ctest at all. It only ever ran when the
    # suite was invoked by hand from a shell that already exported the variable.
    add_test(NAME compiler_suite
        COMMAND ${CMAKE_COMMAND} -E env YAFL_LIBYAFL_A=$<TARGET_FILE:yafl_static>
                YAFL_BOOTSTRAP_BIN=${YAFL_BOOTSTRAP_BIN}
                YAFL_COMPILER=${YAFL_TEST_COMPILER}
                PYTHONHASHSEED=0 ${Python3_EXECUTABLE} tests/suite_shard.py
                ${YAFL_SUITE_SHARD} ${YAFL_SUITE_CMD}
        WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/compiler)
    # `unittest-parallel` exits 0 even when it discovers *zero* tests (printing
    # "(0 total tests)" / "Ran 0 test"), which would silently report success if the
    # suite ever failed to be found. Treat an empty run as a failure regardless of
    # exit code — this is what makes a misdiscovered suite show up as a failure.
    set_tests_properties(compiler_suite PROPERTIES
        # 6h, comfortably above the real duration even on a slow 2-vCPU CI runner.
        # It was 1800s, which is LESS than the suite takes (~112 min at -j 3),
        # so the gate reported a timeout rather than a result — a red run that says
        # nothing about the code. Keep this comfortably above the real duration.
        TIMEOUT 21600
        FAIL_REGULAR_EXPRESSION "Ran 0 test;NO TESTS RAN;\\(0 total tests\\)")

    set_tests_properties(compiler_suite PROPERTIES FIXTURES_REQUIRED bootstrap_bin_o3)
    set(YAFL_SUITE_TEST compiler_suite)
endif()


# ── unit tests written in YAFL ───────────────────────────────────────────────
# A folder of `.yafl` files holding `[test]` functions becomes ONE test binary
# (`--test`), built by the compiler under test against the staged libraries.
# Each file is its own unit with its own namespace: a compile error names its
# file, and the runner runs — and can select — each test on its own.
#
#   compiler/stdlib_tests/  the stdlib. OUTSIDE compiler/stdlib/ deliberately:
#                           the System library is every file in that directory,
#                           so a test there would be carried by every program.
#   compiler/yafl_tests/    the compiler: behaviour checked by running code.
#
# Two steps, because building the binary and running it fail for different
# reasons and should be told apart: a compile error in the tests is not the
# same event as a regression.
function(yafl_test_folder name folder opt)
    set(bin ${CMAKE_BINARY_DIR}/${name})
    yafl_test_compiler(${opt} compiler)
    add_test(NAME ${name}_build
        COMMAND ${compiler} -O${opt} -L ${YAFL_STAGE_DIR} --test
                -o ${bin} ${folder}
        WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/compiler)
    set_tests_properties(${name}_build PROPERTIES
        TIMEOUT 3600
        FIXTURES_REQUIRED bootstrap_bin_o${opt}
        FIXTURES_SETUP ${name}_bin)
    add_test(NAME ${name} COMMAND ${bin})
    set_tests_properties(${name} PROPERTIES
        TIMEOUT 600
        # The runner's exit code is the verdict: 0 only when no test failed AND
        # at least one passed (test.yafl `report`), so a binary that ran nothing
        # is red. No PASS_REGULAR_EXPRESSION: setting one makes ctest IGNORE the
        # exit code, so a runner that printed its summary and then crashed would
        # pass, as would a failure whose captured output quoted a passing summary.
        FIXTURES_REQUIRED ${name}_bin)
endfunction()

# Each folder runs at every level of the slice's YAFL_SLICE_LEVELS, built by the
# port built at that level: each level switches passes on (inliner,
# small-function inlining, [inline(always)] fusion). (Every level links the same
# runtime archive, the one packaged into the stage's System library: the
# runtime's asserts and poisoning are the C tests' business, not these.) The
# fast path's one level is -O3, the level that transforms the most.
set(YAFL_FOLDER_TESTS)
foreach(folder stdlib_tests yafl_tests)
    foreach(opt ${YAFL_SLICE_LEVELS})
        yafl_test_folder(${folder}_o${opt} ${folder} ${opt})
        list(APPEND YAFL_FOLDER_TESTS ${folder}_o${opt})
    endforeach()
endforeach()

# ── the collector under compiled YAFL ────────────────────────────────────────
# yafllib/tests/gc_stress.yafl: list appends and array builders, futures forced
# from two workers, a memoize cache every worker fills, a long-lived shared
# list — the collector driven through what the compiler emits, which the C
# tests cannot reach.
# A short run here, under poison, with the dwell between cycles and without
# it; the soak (yafllib/tests/gc_soak.py) runs it long.
# The -O3 level's: a slice without it has no -O3 port to build it with.
set(YAFL_GC_STRESS_TESTS)
if(3 IN_LIST YAFL_SLICE_LEVELS)
    yafl_test_compiler(3 compiler)
    add_test(NAME gc_stress_build
        COMMAND ${compiler} -O3 -L ${YAFL_STAGE_DIR} -o ${CMAKE_BINARY_DIR}/gc_stress
                ${CMAKE_SOURCE_DIR}/yafllib/tests/gc_stress.yafl
        WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/compiler)
    set_tests_properties(gc_stress_build PROPERTIES
        TIMEOUT 3600
        FIXTURES_REQUIRED bootstrap_bin_o3
        FIXTURES_SETUP gc_stress_bin)
    add_test(NAME gc_stress COMMAND ${CMAKE_BINARY_DIR}/gc_stress 500)
    add_test(NAME gc_stress_eager COMMAND ${CMAKE_BINARY_DIR}/gc_stress 500)
    set_tests_properties(gc_stress PROPERTIES
        TIMEOUT 600 ENVIRONMENT "YAFL_GC_POISON=1" FIXTURES_REQUIRED gc_stress_bin)
    set_tests_properties(gc_stress_eager PROPERTIES
        TIMEOUT 600 ENVIRONMENT "YAFL_GC_POISON=1;YAFL_GC_IDLE_PAGES=0" FIXTURES_REQUIRED gc_stress_bin)
    set(YAFL_GC_STRESS_TESTS gc_stress gc_stress_eager)
endif()

# ── THE SELF-COMPILES, LAST ──────────────────────────────────────────────────
# One self-compile per level, after everything else. The suite says the
# compiler is correct on small programs; this says it survives the real one —
# its own sources, the hardest input there is — and the check is the strongest
# one available: the port built at a level compiles its own sources at that
# level through its command line and must emit, byte for byte, the C the
# PYTHON compiler emitted for the same sources at the same level when it built
# the port at the start. On the fast path, when the port's sources changed
# since the cached Python build, that C came from the Python-built port
# instead: the new port must agree with it. RUN_SERIAL because each wants the
# machine (and a compiler-sized heap) to itself.
set(YAFL_SELF_COMPILE_AFTER ${YAFL_SUITE_TEST} ${YAFL_FOLDER_TESTS} ${YAFL_GC_STRESS_TESTS})
foreach(opt ${YAFL_SLICE_LEVELS})
    yafl_port_binary(${opt} bin)
    add_test(NAME self_compile_o${opt}
        COMMAND ${Python3_EXECUTABLE} selfcompile.py --binary ${bin} -O ${opt}
                -L ${YAFL_STAGE_DIR} --expect ${bin}.c
        WORKING_DIRECTORY ${CMAKE_SOURCE_DIR}/compiler)
    set_tests_properties(self_compile_o${opt} PROPERTIES
        TIMEOUT 14400
        RUN_SERIAL TRUE
        FIXTURES_REQUIRED bootstrap_bin_o${opt}
        DEPENDS "${YAFL_SELF_COMPILE_AFTER}")
endforeach()

# Convenience: `cmake --build build --target check` builds everything (so the
# runtime archive and the C test executables exist) then runs the whole CTest set.
add_custom_target(check
    COMMAND ${CMAKE_COMMAND} --build ${CMAKE_BINARY_DIR}
    COMMAND ${CMAKE_CTEST_COMMAND} --output-on-failure
    USES_TERMINAL)
