"""AST statement nodes, one (group of) statement kind(s) per submodule —
the same convention as pyast/expression/. `import pyast.statement as s`
exposes the same flat surface as the former single module.

Submodule import order below is the dependency order (base ← lets ← function
← types/classdef/control); the two base→classdef runtime references are
deferred local imports inside their methods.
"""
from __future__ import annotations

from pyast.statement.base import (
    ImportGroup, Statement, NamedStatement, TypeStatement, DataStatement,
    ImportStatement, NamespaceStatement)
from pyast.statement.lets import BindingStatement, LetStatement, DestructureStatement
from pyast.statement.function import FunctionStatement, test_attribute_parts
from pyast.statement.types import TypeAliasStatement, EnumStatement
from pyast.statement.classdef import ClassFunctionSlot, ClassStatement
from pyast.statement.instances import TraitInstanceStatement
from pyast.statement.control import (
    ReturnStatement, ActionStatement, FieldAssignStatement, IfStatement, ElseIfStatement,
    ElseStatement, collapse_else_if, local_finder, compile_scoped, inner_functions_marked,
    generate_statements, unevaluable_let_errors, unused_binding_warnings, local_let_errors)
