"""Static initialisation (lowering/staticinit.py): each round reports whether it
promoted a construction or settled a global, which is what the driver stops on.
Python only: how many rounds ran is not something a [test] sees."""
from tests.testutil import TimedTestCase as TestCase

import codegen.typedecl as t
from codegen.application_files import ApplicationFile, PROGRAM_FILE
from codegen.gen import Application
from codegen.ir import Function, Global, Object
from codegen.ops import Move, NewObject, Return
from codegen.param import GlobalFunction, GlobalVariable, Integer, NewStruct, ObjectField, StackVariable
from lowering.staticinit import convert_static_objects_pass

PTR = t.DataPointer()
I32 = t.Int(32)
X = StackVariable(PTR, "x")
BOX = Object(name="Box", extends=(), functions=(), fields=t.ImmediateStruct((("type", PTR), ("held", I32))))
STUB = Object(name="Lazy$int32", extends=(), functions=(),
              fields=t.ImmediateStruct((("type", PTR), ("value", I32), ("closure", t.FunctionPointer()))))


def _function(name: str, *ops, result: t.Type = PTR) -> Function:
    return Function(name=name, params=t.Struct((("this", PTR),)), result=result,
                    stack_vars=t.Struct((("x", PTR),)), ops=ops)


def _program(entry_point: Function, *functions: Function, globals_: tuple[Global, ...] = ()) -> list[ApplicationFile]:
    """The entry point in the program's own file, the rest in another."""
    return [ApplicationFile("file.yafl", Application(functions={function.name: function for function in functions},
                                                     objects={BOX.name: BOX, STUB.name: STUB},
                                                     globals={global_.name: global_ for global_ in globals_})),
            ApplicationFile(PROGRAM_FILE, Application(functions={entry_point.name: entry_point}))]


class TestStaticRounds(TestCase):
    def _changes(self, files: list[ApplicationFile]) -> list[bool]:
        """Whether each of three rounds changed anything."""
        changes = []
        for _ in range(3):
            files, changed = convert_static_objects_pass(files)
            changes.append(changed)
        return changes

    def test_a_construction_is_promoted_once(self):
        makes = _function("makes", NewObject("Box", X),
                          Move(ObjectField(I32, X, "Box", "held", None, fresh=True), Integer(7, 32)), Return(X))
        self.assertEqual([True, False, False],
                         self._changes(_program(_function("__entrypoint__", Return(GlobalFunction("makes"))), makes)))

    def test_a_global_is_settled_once(self):
        # A lazy global whose initialiser returns a constant, and its one read.
        stub = Global("answer", PTR, NewStruct((("closure", GlobalFunction("answer$init")),)), STUB.name)
        value = StackVariable(I32, "x")
        read = Move(value, ObjectField(I32, GlobalVariable(PTR, stub.name), STUB.name, "value", None))
        files = _program(_function("__entrypoint__", read, Return(value), result=I32),
                         _function("answer$init", Return(Integer(42, 32)), result=I32), globals_=(stub,))
        self.assertEqual([True, False, False], self._changes(files))

    def test_nothing_to_do_is_reported_as_no_change(self):
        self.assertEqual([False] * 3, self._changes(_program(_function("__entrypoint__", Return(X)))))
