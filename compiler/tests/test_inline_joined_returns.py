"""A callee with several Returns inlines into a caller in SSA form.

The inliner turns each Return of the callee into a jump to one end label. A
Move of the returned value per Return would define the caller's register once
per Return, which SSA forbids; the Returns instead meet in a Phi after the end
label, each from a label of its own. Functions written in YAFL reach the IR
with one Return, so the case arises from IR the compiler builds itself, such
as the `[lazy]` fetch (lowering/lazy_thunks.py): built here directly, it does
not depend on that shape staying as it is.
"""
from __future__ import annotations

from codegen.typedecl import DataPointer, Int, Struct
from codegen.gen import Application
from codegen.ir import Function
from codegen.ops import Call, JumpIf, Label, Phi, Return
from codegen.param import GlobalFunction, Integer, NewStruct, StackVariable

import lowering.inlining
import lowering.ssa_validate

from tests.testutil import TimedTestCase as TestCase

_THIS = ("this", DataPointer())
_FLAG = StackVariable(Int(8), "flag")
_RESULT = StackVariable(Int(32), "result")


def _choose() -> Function:
    # `flag ? 1 : 2`, written as two Returns
    return Function(
        name="choose",
        params=Struct((_THIS, ("flag", Int(8)))),
        result=Int(32),
        stack_vars=Struct(()),
        ops=(
            JumpIf("second", _FLAG, invert=True),
            Return(Integer(1, 32)),
            Label("second"),
            Return(Integer(2, 32)),
        ))


def _caller(register: StackVariable | None) -> Function:
    call = Call(GlobalFunction("choose"),
                NewStruct((("this", Integer(0, 0)), ("flag", _FLAG))),
                register, result_type=Int(32))
    return Function(
        name="caller",
        params=Struct((_THIS, ("flag", Int(8)))),
        result=Int(32),
        stack_vars=Struct((("result", Int(32)),) if register else ()),
        ops=(call, Return(register if register else Integer(0, 32))))


def _inline(caller: Function) -> Function:
    application = Application()
    application.functions = {"choose": _choose(), "caller": caller}
    inlined = lowering.inlining.inline_small_functions(application)
    lowering.ssa_validate.validate(inlined)
    return inlined.functions["caller"]


class TestInlineJoinedReturns(TestCase):
    def test_returns_meet_in_a_phi(self):
        operations = _inline(_caller(_RESULT)).ops
        self.assertFalse(any(isinstance(operation, Call) for operation in operations), "choose was not inlined")
        phis = [operation for operation in operations if isinstance(operation, Phi)]
        self.assertEqual(1, len(phis))
        self.assertEqual("result", phis[0].target.name)
        self.assertEqual((Integer(1, 32), Integer(2, 32)), tuple(value for _, value in phis[0].sources))

    def test_a_discarded_result_needs_no_phi(self):
        operations = _inline(_caller(None)).ops
        self.assertFalse(any(isinstance(operation, Call) for operation in operations), "choose was not inlined")
        self.assertFalse(any(isinstance(operation, Phi) for operation in operations))
