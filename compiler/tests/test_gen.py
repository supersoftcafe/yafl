from tests.testutil import TimedTestCase as TestCase

import codegen.param as e
import codegen.typedecl as t

from codegen.application_files import ApplicationFile
from codegen.gen import Application, gen
from codegen.ir import Function, Object

import lowering.staticinit


class TestApplication(TestCase):
    app = Application()

    # def test_gen(self):
    #     g = Application()
    #     g.functions["fun_dosomething"] = Function(
    #         name = "fun_dosomething",
    #         params = t.Struct(fields = ( ("this", t.DataPointer()), ) ),
    #         result = t.Int(32),
    #         stack_vars= t.Struct(fields = ()),
    #         ops = (
    #             o.Return(e.Integer(-1, 32)),
    #         )
    #     )
    #     g.functions["__entrypoint__"] = Function(
    #         name = "__entrypoint__",
    #         params = t.Struct(fields = ( ("this", t.DataPointer()), ) ),
    #         result = t.Int(32),
    #         stack_vars= t.Struct(fields = (("pointer", t.DataPointer()), ("result", t.Int(32)))),
    #         ops = (
    #             o.Move(e.StackVariable(t.DataPointer(), "pointer"), e.NewObject("obj_leaf")),
    #             o.Call(
    #                 function = e.VirtualFunction("dosomething", e.StackVariable(t.DataPointer(), "pointer")),
    #                 parameters = e.NewStruct(t.Struct( () ), () ),
    #                 register = e.StackVariable(t.Int(32), "result" )),
    #             o.Return(e.StackVariable(t.Int(32), "result")),
    #         )
    #     )
    #     g.objects["obj_leaf"] = Object(
    #         name = "obj_leaf",
    #         extends = (),
    #         functions = ( ("dosomething", "fun_dosomething"), ),
    #         fields = t.Struct( fields = (("type", t.DataPointer()), ) )
    #     )
    #
    #     code = g.gen()
    #     print(code)


class TestFlattenRParam(TestCase):
    """NewStruct.flatten and InitArray.flatten must return a flat list of RValue.

    The old implementations used `[item.flatten() for item in ...]` which produced
    nested sub-lists — e.g. `[NewStruct, [GlobalVariable]]` instead of `[NewStruct, GlobalVariable]`.
    globalinit iterates op.all_params() (which calls flatten()) looking for GlobalVariable
    instances via isinstance(); a sub-list never matches, so globals nested inside
    NewStruct or InitArray parameters were silently skipped.
    """

    def _global_var(self) -> e.GlobalVariable:
        return e.GlobalVariable(t.DataPointer(), "some_global")

    def test_new_struct_flatten_is_flat(self):
        """NewStruct.flatten() must return a flat list with no nested sub-lists."""
        gv = self._global_var()
        ns = e.NewStruct((("x", gv),))
        result = ns.flatten()
        for item in result:
            self.assertIsInstance(
                item, e.RValue,
                f"flatten() returned a non-RValue element {type(item)}: {item!r}",
            )
        self.assertIn(
            gv,
            result,
            "flatten() must include the nested GlobalVariable directly, not as a sub-list",
        )

    def test_init_array_flatten_is_flat(self):
        """InitArray.flatten() must return a flat list with no nested sub-lists."""
        gv = self._global_var()
        ia = e.InitArray(t.DataPointer(), (gv,))
        result = ia.flatten()
        for item in result:
            self.assertIsInstance(
                item, e.RValue,
                f"flatten() returned a non-RValue element {type(item)}: {item!r}",
            )
        self.assertIn(
            gv,
            result,
            "flatten() must include the nested GlobalVariable directly, not as a sub-list",
        )


class TestPromoteStaticObjectsCounter(TestCase):
    def test_non_numeric_si_global_does_not_raise(self):
        """promote_static_objects must not crash when a global name starts with '$si$'
        but has a non-numeric suffix.

        An old implementation parsed existing global names with
        int(n.split("$si$")[1]), which raises ValueError for any name like
        '$si$bogus'. Promoted statics are now named after their function and
        its own count (Function.statics_made), never by reading global names.
        """
        from codegen.ir import Global

        app = Application()
        app.globals["$si$bogus"] = Global(name="$si$bogus", type=t.DataPointer())

        # Must not raise ValueError
        try:
            lowering.staticinit.promote_static_objects([ApplicationFile("file.yafl", app)])
        except ValueError as exc:
            self.fail(
                f"promote_static_objects raised ValueError on a non-numeric $si$ "
                f"global name: {exc}"
            )



class TestGenFiles(TestCase):
    def test_a_name_in_two_files_is_a_compiler_bug(self):
        """Each entity lives in one file. Two files holding the same name
        would each declare it, and the program view would keep only one of
        them: emission stops and names the files, instead of clang rejecting
        a duplicate declaration far from its cause."""
        def function(name: str) -> Function:
            return Function(name=name, params=t.Struct(fields=(("this", t.DataPointer()),)), result=t.Void(),
                            stack_vars=t.Struct(fields=()), ops=())

        files = [Application(functions={"f": function("f")}), Application(functions={"f": function("f")})]
        with self.assertRaisesRegex(ValueError, "'f' is in files 0 and 1"):
            gen(files, ("yafl.h",), False)
        # A function and an object of one file may share a name (a lambda and
        # its closure class): emission goes on, to the missing entry point.
        one_file = [Application(functions={"f": function("f")}, objects={"f": Object(
            name="f", extends=(), functions=(), fields=t.ImmediateStruct(fields=(("type", t.DataPointer()),))
        )})]
        with self.assertRaisesRegex(ValueError, "__entrypoint__"):
            gen(one_file, ("yafl.h",), False)
