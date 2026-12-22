"""The program as its files from codegen on (codegen/application_files.py): a
pass over the whole program puts every entity back in its file. Python only:
which file an entity is in is not something a [test] sees, yet it is the order
of the C."""
from tests.testutil import TimedTestCase as TestCase

import codegen.typedecl as t
from codegen.application_files import ApplicationFile, PROGRAM_FILE, on_program
from codegen.gen import Application
from codegen.ir import Function


def _function(name: str) -> Function:
    return Function(name=name, params=t.Struct(fields=(("this", t.DataPointer()),)), result=t.Void(),
                    stack_vars=t.Struct(fields=()), ops=())


def _application(*functions: str) -> Application:
    return Application(functions={name: _function(name) for name in functions})


def _file(name: str, *functions: str) -> ApplicationFile:
    return ApplicationFile(name, _application(*functions))


class TestOnProgram(TestCase):
    def _files_after(self, files: list[ApplicationFile], *program: str) -> list[tuple[str, list[str]]]:
        """Each file's name and functions after a pass that leaves the program
        with the functions `program`."""
        return [(file.name, list(file.application.functions))
                for file in on_program(files, lambda _before: _application(*program))]

    def test_an_entity_keeps_its_file_and_place(self):
        files = [_file("a.yafl", "b", "a"), _file(PROGRAM_FILE, "z", "y")]
        self.assertEqual(self._files_after(files, "a", "b", "y", "z"),
                         [("a.yafl", ["b", "a"]), (PROGRAM_FILE, ["z", "y"])])

    def test_what_the_pass_dropped_leaves_its_file(self):
        files = [_file("a.yafl", "a", "b"), _file(PROGRAM_FILE)]
        self.assertEqual(self._files_after(files, "b"), [("a.yafl", ["b"]), (PROGRAM_FILE, [])])

    def test_what_the_pass_made_is_the_programs_own(self):
        files = [_file("a.yafl", "a"), _file(PROGRAM_FILE)]
        self.assertEqual(self._files_after(files, "a", "made"), [("a.yafl", ["a"]), (PROGRAM_FILE, ["made"])])

    def test_files_that_share_a_name_stay_apart(self):
        # A library's unit and the program's file can have the same name (a
        # `test.yafl` in each): each keeps its own entities, never the other's.
        files = [_file("test.yafl", "library"), _file("test.yafl", "program"), _file(PROGRAM_FILE)]
        self.assertEqual(self._files_after(files, "library", "program"),
                         [("test.yafl", ["library"]), ("test.yafl", ["program"]), (PROGRAM_FILE, [])])
