# Fails if any object in ARCHIVE refers to one of libc's allocator entry
# points (#231). Run by ctest as test_no_libc_allocator: cmake -DNM=… -DARCHIVE=… -P
execute_process(COMMAND ${NM} -u ${ARCHIVE}
                OUTPUT_VARIABLE undefined RESULT_VARIABLE status)
if(NOT status EQUAL 0)
    message(FATAL_ERROR "${NM} -u ${ARCHIVE} failed (${status})")
endif()
# One symbol per line, as "U name" (a leading underscore on Mach-O). An nm
# that prints them in another form would match nothing and pass unchecked, so
# that fails too: the runtime always has undefined symbols (memcpy, at least).
if(NOT undefined MATCHES "U _?[A-Za-z]")
    message(FATAL_ERROR "${NM} -u ${ARCHIVE} printed no \"U name\" lines:\n${undefined}")
endif()
string(REGEX MATCHALL "U _?(malloc|calloc|realloc|reallocarray|free|strdup|strndup|aligned_alloc|posix_memalign|memalign|valloc)\n"
       found "${undefined}\n")
if(found)
    list(REMOVE_DUPLICATES found)
    list(JOIN found "" listed)
    message(FATAL_ERROR "the runtime calls libc's allocator:\n${listed}"
                        "run `${NM} -A -u ${ARCHIVE}` to see which objects")
endif()
