"""Sync inference (lowering/sync_inference.py) goes file by file: a fall found
in one file is followed into the files that depend on it, and the answers are
the ones a program held in one file would get. Python only: which file a
function is in is not something a [test] sees."""
from tests.testutil import TimedTestCase as TestCase

import codegen.typedecl as t
from codegen.application_files import ApplicationFile, PROGRAM_FILE
from codegen.gen import Application
from codegen.ir import Function, Object
from codegen.ops import Call, Move, NewObject, Operation, Return
from codegen.param import GlobalFunction, NewStruct, ObjectField, RValue, StackVariable
from lowering.sync_inference import infer_sync

PTR = t.DataPointer()
FUN = t.FunctionPointer()
X = StackVariable(PTR, "x")
WORK = StackVariable(FUN, "work")


def _function(name: str, *ops: Operation, parameters: tuple[str, ...] = (), **kinds) -> Function:
    """A function of the given ops; `parameters`: its function parameters."""
    return Function(name=name, params=t.Struct((("this", PTR), *((parameter, FUN) for parameter in parameters))),
                    result=PTR, stack_vars=t.Struct((("x", PTR),)), ops=ops + (Return(X),), **kinds)


def _call(callee: RValue, **arguments: RValue) -> Call:
    return Call(callee, NewStruct(tuple(arguments.items())), X)


def _calls(name: str, *callees: str, **kinds) -> Function:
    return _function(name, *(_call(GlobalFunction(callee)) for callee in callees), **kinds)


# A runtime function that may suspend.
PARK = Function(name="park", params=t.Struct((("this", PTR),)), result=PTR, stack_vars=t.Struct(()), ops=(),
                foreign_symbol="park")


def _file(name: str, *functions: Function, objects: tuple[Object, ...] = ()) -> ApplicationFile:
    return ApplicationFile(name, Application(functions={function.name: function for function in functions},
                                             objects={entity.name: entity for entity in objects}))


def _in_one_file(files: tuple[ApplicationFile, ...]) -> ApplicationFile:
    return _file("all.yafl", *(function for file in files for function in file.application.functions.values()),
                 objects=tuple(entity for file in files for entity in file.application.objects.values()))


class TestInferSync(TestCase):
    def _inferred(self, *files: ApplicationFile) -> dict[str, Function]:
        """The program's functions with the answers written on them, the same
        however they are split over files."""
        split = {name: function for file in infer_sync(list(files))
                 for name, function in file.application.functions.items()}
        (whole,) = infer_sync([_in_one_file(files)])
        self.assertEqual(self._answers(whole.application.functions), self._answers(split))
        return split

    def _answers(self, functions: dict[str, Function]) -> dict[str, tuple[bool, list[bool]]]:
        """Whether each function is sync, and each of its calls."""
        return {name: (function.sync, [op.function.get_type().sync for op in function.ops if isinstance(op, Call)])
                for name, function in functions.items()}

    def test_a_fall_crosses_files_and_comes_back(self):
        # a (one) -> b (two) -> c (one) -> park (the program's).
        found = self._inferred(_file("one.yafl", _calls("a", "b"), _calls("c", "park")),
                               _file("two.yafl", _calls("b", "c"), _calls("alone")),
                               _file(PROGRAM_FILE, PARK))
        self.assertEqual({"a": False, "b": False, "c": False, "alone": True, "park": False},
                         {name: function.sync for name, function in found.items()})

    def test_recursion_across_files_that_reaches_no_suspension_is_sync(self):
        found = self._inferred(_file("one.yafl", _calls("ping", "pong")), _file("two.yafl", _calls("pong", "ping")))
        self.assertTrue(found["ping"].sync and found["pong"].sync)

    def test_a_trusted_function_stops_a_fall_from_another_file(self):
        found = self._inferred(_file("one.yafl", _calls("caller", "trusted")),
                               _file("two.yafl", _calls("trusted", "park", sync=True)),
                               _file(PROGRAM_FILE, PARK))
        self.assertTrue(found["caller"].sync and found["trusted"].sync)

    def test_a_field_two_files_store_into(self):
        # The class is one file's, the stores two others', the call a fourth's:
        # one store of a function that may suspend is enough.
        def holder_file() -> ApplicationFile:
            return _file("holder.yafl", objects=(Object(
                name="Holder", extends=(), functions=(), fields=t.ImmediateStruct((("type", PTR), ("work", FUN)))),))

        def stores(name: str, stored: str) -> Function:
            return _function(name, NewObject("Holder", X),
                             Move(ObjectField(FUN, X, "Holder", "work", None), GlobalFunction(stored)))

        runs = _function("runs", _call(ObjectField(FUN, X, "Holder", "work", None)))
        found = self._inferred(holder_file(), _file("one.yafl", stores("first", "quiet"), _calls("quiet")),
                               _file("two.yafl", stores("second", "parks"), _calls("parks", "park")),
                               _file("runs.yafl", runs), _file(PROGRAM_FILE, PARK))
        self.assertFalse(found["runs"].sync)
        found = self._inferred(holder_file(), _file("one.yafl", stores("first", "quiet"), _calls("quiet")),
                               _file("two.yafl", stores("second", "quiet")), _file("runs.yafl", runs))
        self.assertTrue(found["runs"].sync)

    def test_a_call_answers_for_its_own_arguments(self):
        # `apply` suspends only if what it is handed does: a call of it is sync
        # where the function handed on is, whichever file each is in.
        def hands(name: str, handed: str) -> Function:
            return _function(name, _call(GlobalFunction("apply"), work=GlobalFunction(handed)))

        found = self._inferred(_file("apply.yafl", _function("apply", _call(WORK), parameters=("work",))),
                               _file("one.yafl", hands("quietly", "quiet"), _calls("parks", "park")),
                               _file("two.yafl", hands("loudly", "parks"), _calls("quiet")),
                               _file(PROGRAM_FILE, PARK))
        self.assertEqual({"apply": False, "quietly": True, "loudly": False},
                         {name: found[name].sync for name in ("apply", "quietly", "loudly")})
