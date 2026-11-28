"""Where a [pinnable] object lives.

A [pinnable] object's identity can be seen: a late write fills ITS slot, so
two runs sharing one object would see each other's writes (a memo cache, a
user's own cell). So:

  * a global's value is one object anyway: a constant constructor tree is
    emitted as a C static (test_static_globals.py), [pinnable] or not;
  * a construction from constants is normally hoisted into one shared static
    (lowering/staticinit.py) — a [pinnable] one is built afresh each time,
    unless its class is [shareable], saying no one can tell;
  * a non-escaping object is normally dissolved into stack locals
    (lowering/stack_promotion.py) — a [pinnable] one is allocated anyway,
    since its late write needs an object.
"""
from __future__ import annotations

from tests.testutil import TimedTestCase as TestCase
from tests.testutil import compile_c

_STATIC = """namespace Test
import System

class [pinnable] Cell(value: Int32, next: Cell|None)

let cell: Cell = Cell(1i32, None)

fun main(): Int
  ret cell.value == 1i32 ? 0 : 1
"""

# The argument comes from the command line: from a constant, the compiler
# would run `first` itself (lowering/literal_discovery.py) and build nothing.
_LOCAL = """namespace Test
import System
import System::Containers

class [pinnable] Cell(value: Int32, next: Cell|None)

fun first(v: Int32): Int32
  let c = Cell(v, None)
  ret c.value + 1i32

fun main(): Int
  ret first(sizeAtLeast(args(), 2) ? 1i32 : 41i32) == 42i32 ? 0 : 1
"""

_CONSTANT_CTOR = """namespace Test
import System

class [pinnable] Cell(value: Int32, other: Int32)

fun mk(): Cell => Cell(1i32, 2i32)

fun main(): Int
  let a = mk()
  let b = mk()
  ret a.value + b.other == 3i32 ? 0 : 1
"""

_SHAREABLE_CTOR = _CONSTANT_CTOR.replace("class [pinnable]", "class [pinnable, shareable]")


class TestPinnableHome(TestCase):
    def test_constant_global_is_static(self):
        code = compile_c(_STATIC, optimization_level=1)
        self.assertTrue(code, "compilation failed")
        self.assertIn("(object_t*)((char*)obj_Test__Cell", code,
                      "a constant [pinnable] global was not emitted as a static")

    def test_constant_construction_is_not_a_shared_static(self):
        for level in (1, 3):
            with self.subTest(level=level):
                code = compile_c(_CONSTANT_CTOR, optimization_level=level)
                self.assertTrue(code, "compilation failed")
                self.assertIn("object_new(obj_Test__Cell", code,
                              "a [pinnable] construction from constants became one shared static")

    def test_shareable_construction_is_a_shared_static(self):
        code = compile_c(_SHAREABLE_CTOR, optimization_level=3)
        self.assertTrue(code, "compilation failed")
        self.assertNotIn("object_new(obj_Test__Cell", code,
                         "a [shareable] construction from constants was built on the heap")

    def test_local_is_not_stack_promoted(self):
        code = compile_c(_LOCAL, optimization_level=3)
        self.assertTrue(code, "compilation failed")
        self.assertIn("object_new(obj_Test__Cell", code,
                      "a non-escaping [pinnable] instance was dissolved into stack locals")
