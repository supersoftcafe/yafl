// yafllib/version.c — the YAFL version this runtime was built as (#228).
//
// yaflc and the System library ship together, built from one runtime archive,
// so the version stamped here is the compiler's and the library's alike. The
// compiler reads it through System::yaflVersion, and the C it generates never
// contains it: the port's self-compile still reproduces, byte for byte, the C
// the Python compiler emitted.
#include "yafl.h"
#include "yafl_version.h"   // generated at build time by version.cmake

EXPORT str_t sys_yafl_version(object_t* self) {
    (void)self;
    return str_from_cstr(YAFL_VERSION);
}
