"""Dead-code elimination over the IR (lowering/trim.py): the walk from the entry
point goes file by file, and reaches exactly what one walk over the program
would. Python only: what was removed is not something a [test] sees."""
from tests.testutil import TimedTestCase as TestCase

import codegen.typedecl as t
from codegen.application_files import ApplicationFile, PROGRAM_FILE
from codegen.gen import Application
from codegen.ir import Function, Global, Object
from codegen.ops import Move, NewObject, Return
from codegen.param import GlobalFunction, GlobalVariable, NewStruct, RValue, StackVariable
from lowering.trim import removed_unused_stuff

PTR = t.DataPointer()
X = StackVariable(PTR, "x")


def _function(name: str, *reads: RValue, makes: tuple[str, ...] = ()) -> Function:
    """A function that reads each of `reads` and makes an object of each class
    in `makes`."""
    ops = [Move(X, value) for value in reads] + [NewObject(class_name, X) for class_name in makes] + [Return(X)]
    return Function(name=name, params=t.Struct((("this", PTR),)), result=PTR, stack_vars=t.Struct((("x", PTR),)),
                    ops=tuple(ops))


def _calls(*names: str) -> list[RValue]:
    return [GlobalFunction(name) for name in names]


def _object(name: str, *methods: str) -> Object:
    return Object(name=name, extends=(), functions=tuple((f"slot_{method}", method) for method in methods),
                  fields=t.ImmediateStruct((("type", PTR),)))


def _file(name: str, *functions: Function, objects: tuple[Object, ...] = (), globals_: tuple[Global, ...] = ()
          ) -> ApplicationFile:
    return ApplicationFile(name, Application(functions={function.name: function for function in functions},
                                             objects={entity.name: entity for entity in objects},
                                             globals={global_.name: global_ for global_ in globals_}))


def _kept(*files: ApplicationFile) -> list[tuple[list[str], list[str], list[str]]]:
    """Each file's functions, objects and globals once the program is
    trimmed."""
    return [(list(file.application.functions), list(file.application.objects), list(file.application.globals))
            for file in removed_unused_stuff(list(files))]


class TestRemovedUnusedStuff(TestCase):
    def test_the_walk_crosses_files_and_comes_back(self):
        # entry (the program's) -> a (one) -> b (two) -> c (one): the first
        # file is reached twice, the second time only from the second.
        self.assertEqual([(["a", "c"], [], []), (["b"], [], []), (["__entrypoint__"], [], [])], _kept(
            _file("one.yafl", _function("a", *_calls("b")), _function("c"), _function("unused", *_calls("c"))),
            _file("two.yafl", _function("b", *_calls("c"))),
            _file(PROGRAM_FILE, _function("__entrypoint__", *_calls("a")))))

    def test_a_dead_cycle_across_files_goes(self):
        # Each half is referenced, but by the other alone.
        self.assertEqual([([], [], []), ([], [], []), (["__entrypoint__"], [], [])], _kept(
            _file("one.yafl", _function("ping", *_calls("pong"))),
            _file("two.yafl", _function("pong", *_calls("ping"))),
            _file(PROGRAM_FILE, _function("__entrypoint__"))))

    def test_objects_and_globals_are_reached_and_reach(self):
        # The entry point makes a Box, whose method reads a static of another
        # file, which holds a function of a third.
        static = Global("static", PTR, init=NewStruct((("held", GlobalFunction("held")),)))
        self.assertEqual([(["method"], ["Box"], []), ([], [], ["static"]), (["__entrypoint__", "held"], [], [])], _kept(
            _file("one.yafl", _function("method", GlobalVariable(PTR, "static")),
                  objects=(_object("Box", "method"), _object("Unused", "method"))),
            _file("two.yafl", _function("lonely"), globals_=(static, Global("unread", PTR))),
            _file(PROGRAM_FILE, _function("held"), _function("__entrypoint__", makes=("Box",)))))

    def test_a_lambda_and_its_class_are_told_apart(self):
        # A lambda's function and its closure class share a name: reaching the
        # function does not reach the class.
        self.assertEqual([(["lambda"], [], []), (["__entrypoint__"], [], [])], _kept(
            _file("one.yafl", _function("lambda"), objects=(_object("lambda"),)),
            _file(PROGRAM_FILE, _function("__entrypoint__", *_calls("lambda")))))

    def test_each_file_is_left_in_name_order(self):
        self.assertEqual([(["a", "b", "c"], [], []), (["__entrypoint__"], [], [])], _kept(
            _file("one.yafl", _function("c"), _function("a"), _function("b")),
            _file(PROGRAM_FILE, _function("__entrypoint__", *_calls("b", "c", "a")))))
