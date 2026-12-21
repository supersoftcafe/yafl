from __future__ import annotations

import dataclasses
import sys

# Parser combinators and AST walks recurse with expression depth; a few
# hundred lines of nested expressions clears Python's default 1000 frames
# (found by examples/ylisp.yafl before it ever parsed).
# The compiler's own recursion is shallow by design (tree walks bounded by
# source nesting; every whole-program pass iterates). The one true consumer
# is the parser-combinator chain, ~1.5k frames on the most deeply nested
# expression in the tree; 5000 is comfortable headroom. Measured 2026-07-26:
# the full bootstrap compile at -O1 completes under a 4000 limit.
sys.setrecursionlimit(5000)

import langtools
import library_rules
import lowering.ast_inline
import lowering.hoist_nested
import lowering.block_exits
import lowering.bounds_elim
import lowering.constants
import lowering.instances
import lowering.integers
import lowering.strings
import lowering.globalfuncs
import lowering.hashed
import lowering.complex_enums
import lowering.lambda_globals
import lowering.lambda_lift
import lowering.lambdas
import lowering.lazy_thunks
import lowering.let_order
import lowering.eager_globals
import lowering.literal_discovery
import lowering.constant_branches
import lowering.lower_lazy_lets
import lowering.regexes
import lowering.generics
import lowering.field_names
import lowering.inlining
import lowering.known_tags
import lowering.simple_classes
import lowering.ssa_defs  # analysis library shared by the known-value stages
import lowering.stack_promotion
import lowering.staticinit
import lowering.string_concat
import lowering.struct_folding
import lowering.deadstores
import lowering.fast_stores
import lowering.discriminator_folding
import lowering.drops
import lowering.unions
import lowering.async_lower
import lowering.branch_threading
import lowering.copy_propagation
import lowering.future_functions
import lowering.ssa_validate
import lowering.linearity
import lowering.phi_removal
import lowering.defer_awaits
import lowering.pinnable_reads
import lowering.sync_inference
import lowering.sroa
import lowering.tail_loop
import lowering.trim
import lowering.canonicalise
import lowering.cleanup
import lowering.representation_dedup
import lowering.uninit_check
import lowering.vtable_trim

import pyast.statement as s
import pyast.expression as e
import libraries
import warning_flags

from codegen.typedecl import DataPointer, FunctionPointer, Struct, Int, Void
from codegen.ir import Function
import codegen.param as cg_p
import codegen.ops as cg_o
import codegen.typedecl as cg_t

from codegen.gen import Application, gen
import codegen.application_files as application_files
from codegen.application_files import ApplicationFile
import pyast.resolver as g
import pyast.typespec as t
import pyast.rewrite as rw
import pyast.hints as hints
from pyast.source_files import SourceFile, each_file, each_file_with, program_statements, root_resolver_of_files
from dataclasses import dataclass, fields

from parsing.tokenizer import tokenize, LineRef
from parsing.parselib import Error
from parsing.parser import parse
from pathlib import Path




@dataclass
class Input:
    content: str
    filename: str


def _read_source(path: Path, root: Path | None = None) -> Input:
    """Read one source unit. Its NAME is its path relative to `root` — the
    project root, or the directory a lone file was named from — because the
    name is hashed into every generated symbol (`LineRef.hash6`) and so is
    what tells apart two units sharing a basename in different directories."""
    with open(path, 'r', encoding='utf-8') as f:
        lines = f.readlines()
    from libraries import unit_name
    name = unit_name(path, root) if root is not None else path.name
    return Input(''.join(lines), name)


def __create_entry_point(main: s.FunctionStatement) -> Function:
    sv_result    = cg_p.StackVariable(DataPointer(), "result")
    sv_discard   = cg_p.StackVariable(DataPointer(), "$sv_discard")
    continuation = cg_p.StackVariable(FunctionPointer(), "$continuation")

    is_task       = cg_p.RuntimeInvoke("PTR_IS_TASK", cg_p.NewStruct((("p", sv_result),)), Int(32))
    unlikely_chk  = cg_p.RuntimeInvoke("UNLIKELY",    cg_p.NewStruct((("x", is_task),)),    Int(32))

    untag       = cg_p.RuntimeInvoke("TASK_UNTAG",      cg_p.NewStruct((("p",    sv_result),)),                         DataPointer())
    on_complete = cg_p.RuntimeInvoke("task_on_complete", cg_p.NewStruct((("task", untag), ("cb", continuation))),        DataPointer())

    return Function(
        name="__entrypoint__",
        params=Struct(fields=(("this", DataPointer()), ("$continuation", FunctionPointer()))),
        result=Void(),
        stack_vars=Struct(fields=(("result", DataPointer()), ("$sv_discard", DataPointer()))),
        ops=(
            cg_o.Call(
                function=cg_p.GlobalFunction(main.name),
                parameters=cg_p.NewStruct(()),
                register=sv_result,
            ),
            cg_o.JumpIf("$async_entry", unlikely_chk),
            # Sync path: invoke the completion callback with main's result
            cg_o.Call(
                function=continuation,
                parameters=cg_p.NewStruct((("result", sv_result),)),
            ),
            cg_o.ReturnVoid(),
            # Async path: register the continuation as task callback
            cg_o.Label("$async_entry"),
            cg_o.Move(sv_discard, on_complete, keep=True),
            cg_o.ReturnVoid(),
        )
    )



def __with_lazy_machinery(files: list[ApplicationFile]) -> list[ApplicationFile]:
    """Find every Lazy$<irmangle> class the files reference — either by a
    NewObject op (local `[lazy]`) or by a Global's `object_name`
    (`[lazy]` global, statically initialised stub instance) — and add the
    stub class, fetch and [future] runner for the matching IR type, and the
    runtime's gate functions, to the program's own file: they belong to every
    file that reads such a value."""
    referenced: set[str] = set()
    for file in files:
        for function in file.application.functions.values():
            for op in function.ops:
                if isinstance(op, cg_o.NewObject) and op.name.startswith("Lazy$"):
                    referenced.add(op.name)
        for global_ in file.application.globals.values():
            if global_.object_name and global_.object_name.startswith("Lazy$"):
                referenced.add(global_.object_name)
    machinery = Application()
    for cls_name in referenced:
        suffix = cls_name[len("Lazy$"):]
        ir_type = lowering.lazy_thunks.ir_mangle_to_type(suffix)
        lowering.lazy_thunks.ensure_lazy_machinery(machinery, ir_type)
    return application_files.added_to(files, application_files.PROGRAM_FILE, list(machinery.functions.values()),
                                      list(machinery.objects.values()), list(machinery.globals.values()))


@dataclasses.dataclass(frozen=True)
class OptimiserOptions:
    """The optimiser's knobs, from the command line: the IR inliner's
    small-function cutoff, in ops (-O2 and up; main.py --inline-threshold),
    whether literal discovery runs constant calls at compile time (its
    stage 1, -O1 and up; --no-literal-discovery turns it off, to measure what
    it costs and buys — stage 2's statics are made either way), and how many
    operations one such run may take (--literal-step-budget)."""
    threshold: int = lowering.inlining.CUTOFF_COMPLEXITY
    literal_discovery: bool = True
    step_budget: int = lowering.literal_discovery.STEP_LIMIT


# Literal discovery's bounds (#159, #165, #169): at most four passes of both
# stages while globals settle; within each, at most eight rounds of stage 1
# while branches are decided or loops run, then four of stage 2.
_LITERAL_PASS_LIMIT = 4
_LITERAL_ROUND_LIMIT = 8
_STATIC_ROUND_LIMIT = 4


def __create_c_code(files: list[SourceFile], main: s.FunctionStatement, optimization_level: int = 0,
                    union_discriminators: dict[str, int] | None = None, headers: tuple[str, ...] = ("yafl.h",),
                    profile: bool = False,
                    optimiser: OptimiserOptions = OptimiserOptions()) -> list[str]:
    resolver = g.ResolverDiscriminators(root_resolver_of_files(files), union_discriminators or {},
                                        optimization_level=optimization_level)

    def codegen_statement(statement: s.Statement, resolver: g.Resolver) -> Application:
        """One statement's IR: its functions, objects and globals, in an
        application of its own."""
        part = Application()
        match statement:
            case s.FunctionStatement() as function:
                scoped = g.AddScopeResolution(resolver, function.imports)
                part.functions[function.name] = function.global_codegen(scoped)
            case s.BindingStatement() as binding:
                scoped = g.AddScopeResolution(resolver, binding.imports)
                variables, initialisers = binding.global_codegen(scoped)
                for variable in variables:
                    part.globals[variable.name] = variable
                for initialiser in initialisers:
                    part.functions[initialiser.name] = initialiser
            case s.ClassStatement() as declaration:
                scoped = g.AddScopeResolution(resolver, declaration.imports)
                class_object, methods = declaration.global_codegen(scoped)
                part.objects[declaration.name] = class_object
                for method in methods:
                    part.functions[method.name] = method
            case s.TypeAliasStatement():
                pass
            case s.EnumStatement() as enumeration:
                scoped = g.AddScopeResolution(resolver, enumeration.imports)
                for enum_object in enumeration.global_codegen(scoped):
                    part.objects[enum_object.name] = enum_object
            case _:
                raise ValueError(f"Unexpected type {type(statement)}")
        return part

    def codegen_file(file: SourceFile) -> ApplicationFile:
        """One file's IR. Each statement's is built into an application of its
        own and the parts merged in statement order, as the port builds them on
        tasks of their own (bootstrap/codegen/create_c_code.yafl): each kind
        then lies in the order one walk over the statements would give it."""
        application = Application()
        for part in [codegen_statement(statement, resolver) for statement in file.statements]:
            application.objects.update(part.objects)
            application.globals.update(part.globals)
            application.functions.update(part.functions)
        return ApplicationFile(file.name, application)

    program = Application(functions={"__entrypoint__": __create_entry_point(main)})
    built = [codegen_file(file) for file in files] + [ApplicationFile(application_files.PROGRAM_FILE, program)]

    # The per-IR-type lazy thunk machinery for every Lazy$<irmangle> class
    # the program references, in the program's own file.
    built = __with_lazy_machinery(built)

    # `[future]` functions open with the runtime's `future_yield`.
    built = lowering.future_functions.add_future_entries(built)

    # SSA + control-flow + Phi validation right after AST lowering, before
    # any IR-level transformations. Catches generator bugs at the source.
    __validated(built)

    built = application_files.on_program(built, lowering.trim.removed_unused_stuff)
    built = lowering.eager_globals.make_globals_eager(built)
    built = application_files.on_program(built, lowering.globalfuncs.discover_global_function_calls)

    # Inlining (skipped at -O0/-O1): -O2 inlines small functions only; -O3 also
    # inlines `[inline(always)]` functions regardless of size, recursively (to a
    # fixpoint) so a chain of marked stages fuses fully into its consumer.
    # Under --profile the IR inliner is disabled: its rounds are the only passes
    # that ERASE whole functions, and a profile must attribute counts and time
    # to the functions the source declares. (The AST inliner still runs — its
    # sub-threshold/bare-[inline] inlining is structurally load-bearing at all
    # levels, and those functions exist in no binary today at any -O level.)
    if optimization_level > 0:
        built = application_files.on_program(built, lowering.vtable_trim.trim_unused_vtable_slots)
        if optimization_level >= 2 and not profile:
            inline_always = optimization_level >= 3
            previous_shape: tuple | None = None
            for inline_round in range(16):  # bounded; converges as inlined-away functions are trimmed
                # Resolve indirect fun_t calls to their known targets first —
                # a direct call is what makes the closure inlinable (the array
                # fill loop's init call is the motivating case).
                def inlined(application: Application) -> Application:
                    found = lowering.globalfuncs.discover_global_function_calls(application)
                    small = lowering.inlining.inline_small_functions(found, inline_always, inline_round,
                                                                     optimiser.threshold)
                    return lowering.trim.removed_unused_stuff(small)

                built = application_files.on_program(built, inlined)
                shape = __shape(built)
                if shape == previous_shape:
                    break
                previous_shape = shape

        # Bounds-check elimination: flip ArrayElement.checked off where the
        # canonical counted-loop shape PROVES the index in range — the abort
        # branch is what stops clang's loop vectoriser. After all inlining
        # (the caller supplies the 0 start and the length bound); before
        # async lowering (the state-machine copy inherits the flags).
        built = application_files.each_file(built, lowering.bounds_elim.eliminate_provable_bounds_checks)

        # Dead store elimination: remove StackVariable assignments whose value is never read.
        # After inlining, trait-object `this` variables often become dead; removing them
        # lets trim cascade and eliminate entire vtables and trait implementations.
        built = application_files.each_file(built, lowering.deadstores.eliminate_dead_stores)
        built = application_files.on_program(built, lowering.trim.removed_unused_stuff)

        # Literal discovery (#159), stage 1: a call whose arguments are
        # literals is run and becomes the constructions of its value — after
        # inlining, so the constants inlining carried into a body count. A
        # branch on a constant it computed is then decided (#165), and a loop
        # it ran leaves its other exits unreached; either can make a joined
        # value a constant for another call: so again, until neither happens
        # (bounded).
        #
        # Stage 2, static init: a construction of literals becomes a static
        # global, then single-use static globals fold into their lazy-init
        # targets, and a global whose initialiser is now a constant settles.
        # A settled global is a constant for every initialiser and call that
        # reads it (#169), so both stages run again while globals settle
        # (bounded).
        for _ in range(_LITERAL_PASS_LIMIT):
            lazy = lowering.literal_discovery.lazy_globals(application_files.program_application(built))
            if optimiser.literal_discovery:
                for _ in range(_LITERAL_ROUND_LIMIT):
                    built, looped = lowering.literal_discovery.fold_literal_calls(built, optimiser.step_budget)
                    built = application_files.on_program(built, lowering.trim.removed_unused_stuff)
                    built, decided = lowering.constant_branches.resolve_constant_branches(built)
                    if not decided and not looped:
                        break
            for _ in range(_STATIC_ROUND_LIMIT):
                built = lowering.staticinit.convert_static_objects_pass(built)
            if (not optimiser.literal_discovery
                    or lowering.literal_discovery.lazy_globals(application_files.program_application(built)) >= lazy):
                break

        # Dead store elimination again: static-init may expose additional dead stores.
        built = application_files.each_file(built, lowering.deadstores.eliminate_dead_stores)
        built = application_files.on_program(built, lowering.trim.removed_unused_stuff)

    # Resolve GlobalVariable refs in flat-struct global inits to Integer/String constants so that
    # lowered simple-class globals (e.g. Config(13)) become valid C static initialisers.
    built = application_files.on_program(built, lowering.staticinit.resolve_flat_struct_global_inits)

    # Global lazy initialisation now flows through the per-IR-type
    # lazy-thunk framework: `lower_lazy_lets` auto-promotes every
    # non-literal global to `[lazy]`, `LetStatement.__global_codegen_lazy`
    # emits the static `Lazy$<T>` stub, and `LazyExpression` rewrites
    # references to go through `lazy_fetch$<T>`.  No more per-function-
    # entry guard — the previous `globalinit` pass and `lazy_global_init`
    # runtime helper are gone.

    built = application_files.on_program(built, lowering.sync_inference.infer_sync)

    # Branch threading + copy propagation collapse the IR shapes that ternary
    # and match lowerings leave behind (Move-into-shared-slot → Jump → Label
    # → Return). After collapse, each branch ends in `Call(R); Return(R)`,
    # which `__discover_tail_calls` (inside async lowering) recognises as
    # musttail. Returns these passes introduce mid-function are handled
    # uniformly by async lowering's Return-conversion helpers.
    #
    # At -O1+ this grows into a FIXPOINT with the known-value folds: after
    # fusion, a stage boundary is a NewStruct with a constant $tag inspected a
    # few ops later — struct_folding bypasses the pack, known_tags hardens the
    # dispatch (case-of-known-constructor), string_concat flattens append
    # chains into one exact-size allocation, the dead packs fall to
    # deadstores, the straightened flow lets branch threading collapse more —
    # each stage unlocks the next. Running BEFORE async lowering is the point:
    # the state machine snapshots liveness, so every value deleted here is a
    # slot never saved across a suspension.
    if optimization_level >= 1:
        previous_shape = None
        for _ in range(16):
            built = application_files.each_file(built, lowering.branch_threading.thread_branches)
            built = application_files.each_file(built, lowering.copy_propagation.propagate_copies)
            built = application_files.each_file(built, lowering.struct_folding.fold_struct_reads)
            built = application_files.on_program(built, lowering.discriminator_folding.resolve_known_discriminators)
            built = application_files.each_file(built, lowering.known_tags.resolve_known_tags)
            built = application_files.each_file(built, lowering.string_concat.flatten_string_appends)
            built = application_files.each_file(built, lowering.deadstores.eliminate_dead_stores)
            shape = __shape(built)
            if shape == previous_shape:
                break
            previous_shape = shape
    else:
        built = application_files.each_file(built, lowering.branch_threading.thread_branches)
        built = application_files.each_file(built, lowering.copy_propagation.propagate_copies)

    # Scalar-replace projection-only aggregate locals before async lowering, so a
    # tuple held across a suspension only because one field is needed afterwards
    # no longer roots its other (dead) fields. Runs at every -O level — this is a
    # space-correctness fix (see lowering/sroa.py), not an optimisation.
    built = application_files.each_file(built, lowering.sroa.split_projected_aggregates)

    # A call that may suspend is awaited where its result is used (see
    # lowering/defer_awaits.py). In SSA: a join is a Phi, and every copy or
    # field read of a pending value names the one value its root was given.
    built = application_files.each_file(built, lowering.defer_awaits.defer_awaits)

    # Leave SSA here: Phis → edge moves + copy-web coalescing shrinks the
    # local count (each survivor is a state field, boundary traffic and C
    # register pressure). Everything before this line relies on SSA;
    # async lowering and emission do not. Validate the SSA form every stage
    # since AST lowering has relied on, before leaving it.
    __validated(built)
    built = application_files.each_file(built, lowering.phi_removal.remove_phis)
    # Non-escaping heap objects dissolve into per-field locals — the
    # allocation, its tracing and its initialising write barriers all
    # disappear. Lives on the non-SSA side (conditional construction paths
    # multi-write the field locals).
    if optimization_level >= 1:
        built = application_files.on_program(built, lowering.stack_promotion.promote_to_stack)
    built = lowering.async_lower.lower_async(built)
    built = application_files.on_program(built, lowering.trim.removed_unused_stuff)
    # Reads of a [pinnable] object follow relocation first: it is immutable
    # except inside a late pin, so a pointer taken before a relocation would
    # see the pre-write copy. Last, so every ObjectField the pipeline can
    # produce is already in place.
    built = application_files.on_program(built, lowering.pinnable_reads.resolve_pinnable_reads)
    # Barrier elision, last of all: a store into an object that no safe point
    # has been able to reach since its own allocation owes neither SATB shading
    # nor a relocation resolve. It runs here because async lowering is what
    # emits the biggest population of such stores (the state object's live-set
    # save), and because every ObjectField the pipeline can produce must
    # already be in its final shape — including the pinnable wraps above,
    # which is what keeps [pinnable] objects out of the pass for free. At every
    # -O level, because it is also the authority on construction's own flags:
    # -O0 only clears what it cannot prove.
    built = application_files.each_file(
        built, lambda application: lowering.fast_stores.mark_fast_stores(application, add=optimization_level >= 1))
    # Positional object field names, then the one per-function cleanup chain
    # (emission no longer runs it), so the merge below finds more equal code.
    built = application_files.on_program(
        built, lambda application: lowering.canonicalise.canonicalise(application, profile))
    built = application_files.each_file(built, lowering.cleanup.clean_functions)
    # Merge entities with identical representation (one instantiation's code
    # under another's names). Last, so every function was optimised alone.
    built = application_files.on_program(
        built, lambda application: lowering.representation_dedup.merge_identical_representations(application, profile))
    for file in built:
        lowering.uninit_check.check_application(file.application)

    # Final SSA validation, just before C emission. The IR is still SSA at
    # this point: async lowering only writes to heap fields (ObjectField),
    # which don't count towards the single-definition invariant — that only
    # constrains StackVariable writes. Phis were lowered to per-edge Moves by
    # lowering/cleanup.py above; `gen` only emits.
    __validated(built, ssa=False)

    return gen([file.application for file in built], headers, profile)


def __validated(files: list[ApplicationFile], ssa: bool = True) -> None:
    """Each file's functions checked by ssa_validate, which raises on the
    first malformed one."""
    for file in files:
        lowering.ssa_validate.validate(file.application, ssa=ssa)


def __shape(files: list[ApplicationFile]) -> tuple:
    """What a fixpoint round compares: each function's name and op count, file
    by file."""
    return tuple((name, len(function.ops)) for file in files for name, function in file.application.functions.items())


def __stmt_scope_resolver(statement: s.Statement, glb: g.Resolver) -> g.Resolver:
    if isinstance(statement, s.NamedStatement):
        import_scopes = set(x.path for x in statement.imports.imports) if statement.imports else set()
        own_ns = statement.name.rpartition('::')[0]  # e.g. "Main" from "Main::main@JnNy0L"
        if own_ns:
            import_scopes.add(own_ns)
        scoped = g.AddScopeResolution(glb, import_scopes, own_ns)
        # A global let's initialiser resolves like a function body: it needs the
        # trait/interface methods (operators) in scope. FunctionStatement adds
        # this itself (for a top-level function; an inner one adds none — see
        # FunctionStatement.compile); a top-level LetStatement has no such hook,
        # so add it here.
        if isinstance(statement, s.BindingStatement):
            return statement._initialiser_resolver(scoped)
        return scoped
    return glb


def __compile(statement: s.Statement, glb: g.Resolver, expected_type: t.TypeSpec | None) -> list[s.Statement]:
    glb = __stmt_scope_resolver(statement, glb)
    result, extras, _ = statement.compile(glb, expected_type)
    return [result] + extras


def __is_main_function(statement: s.FunctionStatement) -> bool:
    if ("::main@" not in statement.name or
        not isinstance(statement.return_type, t.BuiltinSpec) or
        not statement.return_type.type_name == "bigint"):
        return False
    params_type = statement.parameters.get_type()
    if not isinstance(params_type, t.TupleSpec):
        return False
    return len(params_type.entries) == 0


_MAX_COMPILE_ITERATIONS = 100

# Watch for a cycle only after this many passes. Convergence is linear in
# chain depth and the whole port settles in 15, so anything still moving here
# is not settling — and until here the loop pays no comparison for the watch.
_CYCLE_WATCH_FROM = 20

# Registry chunk size — see __test_registry_source. Bounds the dependent-let
# chain so convergence passes stay flat in the number of tests.
_TEST_REGISTRY_CHUNK = 16


def __check_untyped_params(statements: list[s.Statement], resolver: g.Resolver) -> list[Error]:
    """After the compile loop converges, a parameter that still has no type is one
    the BODY's uses never determined: no use pinned it, or more than one answer
    fits. Both are the same diagnostic — the body is the only evidence there is
    (callers never supply parameter types), so the clue names what was found."""
    errors: list[Error] = []
    for statement in statements:
        if isinstance(statement, s.FunctionStatement):
            errors += hints.untyped_param_errors(
                statement, statement.body_scope(__stmt_scope_resolver(statement, resolver)))
    return errors


def __collect_diagnostics(statements: list[s.Statement],
                          resolver: g.Resolver,
                          enabled_warnings: frozenset[str] = warning_flags.resolve_enabled_warnings([]),
                          whole_program: bool = True) -> tuple[list[Error], list[Error]]:
    """The post-convergence diagnostic phases, in driver order.
    `whole_program`: false for statements that are not one program to build
    (the port's language server, #26), which are not counted for a main. Returns
    (failures, warnings): a non-empty `failures` is exactly the list the
    driver fails with (which may include warnings — on failure everything
    prints together); `warnings` carries through on success. Shared by the
    driver and the bootstrap check contract, so the two cannot drift."""
    # A non-generic parameter left untyped after convergence is uninferable —
    # surface it (with call-site clues) before the check phase, where it would
    # otherwise show up as a confusing downstream "Failed to resolve" instead.
    untyped_errors = __check_untyped_params(statements, resolver)
    if untyped_errors:
        return untyped_errors, []

    # `[future]` is a LOCAL-let feature: a global initialises at startup,
    # before the worker pool is useful, and the global lazy codegen path has
    # no post site — it would silently behave as `[lazy]`. Reject instead.
    future_global_errors = [
        Error(stmt.line_ref, "[future] is not supported on a global let — "
                             "it initialises at startup; use [lazy]")
        for stmt in statements
        if isinstance(stmt, s.BindingStatement) and stmt.is_future_init()]
    if future_global_errors:
        return future_global_errors, []

    diagnostics = [x for stmt in statements for x in stmt.check(__stmt_scope_resolver(stmt, resolver), None)]
    # A disabled warning category (see warning_flags.py) never enters the
    # diagnostic stream at all — not on success, not folded into a failure's
    # combined error+warning printout either.
    diagnostics = [x for x in diagnostics if x.severity != "warning" or x.category in enabled_warnings]
    mains = [stmt for stmt in statements
             if isinstance(stmt, s.FunctionStatement) and __is_main_function(stmt)]
    if whole_program and not mains:
        diagnostics += [Error(LineRef.synthetic("none", 0, 0), "No main function found")]
    elif whole_program and len(mains) > 1:
        diagnostics += [Error(LineRef.synthetic("none", 0, 0), "Too many main functions defined")]

    # Warnings never fail the build: split them out and carry them to the
    # caller. On failure return everything — errors and warnings print together.
    warnings = [x for x in diagnostics if x.severity == "warning"]
    new_errors = [x for x in diagnostics if x.severity != "warning"]
    if new_errors:
        return diagnostics, warnings

    # Catch any NamedSpec that the compile loop failed to resolve, looked up
    # under each statement's own scope, so a type that is there but private
    # to another namespace (#17) says so.
    named_spec_errors: list[Error] = []
    def _find_named_specs(scoped, thing):
        if isinstance(thing, t.NamedSpec):
            hidden = scoped.find_hidden_type(thing.name)
            named_spec_errors.append(
                g.private_error(thing.line_ref, thing.name, g.namespace_of(hidden[0].unique_name)) if hidden
                else Error(thing.line_ref, f"Failed to resolve type '{thing.name}'"))
        return thing
    for stmt in statements:
        stmt.search_and_replace(__stmt_scope_resolver(stmt, resolver), _find_named_specs)
    if named_spec_errors:
        return named_spec_errors, warnings
    return [], warnings


def __type_view(spec: t.TypeSpec) -> str:
    """Names an enum type by its level (`Circle`) rather than its root, since
    root versus variant is the usual source of a flip-flop."""
    from pyast.expression.call import _type_str, _spec_name
    if isinstance(spec, t.EnumSpec) and spec.path:
        return _spec_name(spec.path[-1])
    return _type_str(spec)


def __body_statements(fn: s.Statement) -> list[s.Statement]:
    """A function's nested declarations: its body block's statements."""
    return list(getattr(getattr(fn, "body", None), "statements", ()))


def __flip_errors(before: list[s.Statement], after: list[s.Statement],
                  otherwise: str) -> list[Error]:
    """Name every declaration whose INFERRED type differs across one step of
    the cycle: those are the answers the program leaves open, and writing one
    of them down breaks it. Walks the two trees in lockstep, following only
    what holds declarations, and prunes wherever they already agree. A cycle
    with nothing inferred flipping is a compile() that is not idempotent —
    the compiler's own bug, reported as such."""
    errors: list[Error] = []

    def flip(line_ref: LineRef, what: str, was: t.TypeSpec, now: t.TypeSpec) -> None:
        # Sorted: which of the two the cycle happens to be caught on is an
        # accident of the detecting pass, and the message must not say so.
        one, other = sorted((__type_view(was), __type_view(now)))
        errors.append(Error(line_ref, f"{what} alternates between '{one}' and "
                                      f"'{other}' across compile passes — declare it"))

    def walk(xs, ys) -> None:
        for a, b in zip(xs, ys):
            if a == b:
                continue
            if isinstance(a, s.FunctionStatement) and isinstance(b, s.FunctionStatement):
                compare(a, b)
            walk(getattr(a, "statements", ()), getattr(b, "statements", ()))

    def compare(a: s.FunctionStatement, b: s.FunctionStatement) -> None:
        bare = g.simple_name(a.name)
        if (a.return_inferred and b.return_inferred
                and a.return_type is not None and b.return_type is not None
                and a.return_type != b.return_type):
            flip(a.line_ref, f"Return type of '{bare}'", a.return_type, b.return_type)
        for ta, tb in zip(a.parameters.targets, b.parameters.targets):
            if (getattr(ta, "type_inferred", False) and getattr(tb, "type_inferred", False)
                    and ta.declared_type is not None and tb.declared_type is not None
                    and ta.declared_type != tb.declared_type):
                flip(ta.line_ref, f"Parameter '{g.simple_name(ta.name)}' of '{bare}'",
                     ta.declared_type, tb.declared_type)
        walk(__body_statements(a), __body_statements(b))

    walk(before, after)
    if errors:
        return sorted(errors)
    moved = [a for a, b in zip(before, after) if a != b]
    return [Error(moved[0].line_ref if moved else LineRef.synthetic("none", 0, 0), otherwise)]


class ConvergenceError(RuntimeError):
    """The fixpoint stopped without settling. Carries located diagnostics."""

    def __init__(self, errors: list[Error]):
        super().__init__("; ".join(e.message for e in errors))
        self.errors = errors


@dataclasses.dataclass(frozen=True)
class _FilePass:
    """What one pass makes of one file: the file, its index for the next
    pass's resolver, and whether the pass changed it."""
    file: SourceFile
    index: g.Statements
    changed: bool


@dataclasses.dataclass(frozen=True)
class _CycleWatch:
    """Inference can CYCLE: two parameters each narrow to what the other's
    previous answer allows, then both widen when those answers disagree, for
    ever. Brent's detection finds that with ONE retained tree: `snapshot` is
    the tortoise, and once the hare has travelled `window` passes the tortoise
    jumps to it and the window doubles, so a cycle of ANY period closes
    against it. The two consecutive trees then name what flips."""
    snapshot: list[SourceFile]
    window: int
    distance: int


def __converge(files: list[SourceFile], base: g.ResolverRoot | None = None) -> tuple[list[SourceFile], int]:
    """Run the compile fixpoint: rewrite every statement until a whole pass
    changes nothing. `base`, when given, is the root of the libraries beneath
    these files, converged already (#136): each pass's root sits on it, and
    only `files` compile and are compared. Returns the converged files and the
    number of passes taken (the bootstrap contract pins the port to the same
    count — a port that reached the same answer in a different number of
    passes is doing more or less per pass than this compiler).

    Each file goes through a pass on its own (#253): it compiles against the
    resolver over the program as the pass began, and indexes what it made; the
    next pass's resolver is those indexes merged. The program has settled when
    no file changed."""
    def file_pass(resolver: g.Resolver, file: SourceFile, index: g.Statements) -> _FilePass:
        """One file through the pass: each statement's output, then what it
        created beside itself, is the file's statement order. A file the pass
        did not change keeps its index."""
        statements = [output for statement in file.statements for output in __compile(statement, resolver, None)]
        if statements == file.statements:
            return _FilePass(dataclasses.replace(file, statements=statements), index, False)
        return _FilePass(dataclasses.replace(file, statements=statements), g.index_statements(statements), True)

    def repeats(watch: _CycleWatch, next_files: list[SourceFile]) -> bool:
        """Whether the pass has brought the program back to the watch's
        snapshot."""
        return all(file.statements == earlier.statements for file, earlier in zip(next_files, watch.snapshot))

    def next_watch(watch: _CycleWatch, watching: bool, next_files: list[SourceFile]) -> _CycleWatch:
        """The watch for the next pass, once this one has moved the program to
        `next_files`."""
        if not watching:
            return _CycleWatch(next_files, 1, 0)
        if watch.distance + 1 == watch.window:
            return _CycleWatch(next_files, watch.window * 2, 0)
        return dataclasses.replace(watch, distance=watch.distance + 1)

    indexes = [g.index_statements(file.statements) for file in files]
    watch = _CycleWatch(files, 1, 0)
    previous = files
    for passes in range(1, _MAX_COMPILE_ITERATIONS + 1):
        resolver = g.root_resolver_of_indexes(indexes, base)
        # The watch costs a comparison per file per pass, so it starts only
        # once settling has plainly failed: the tortoise trails the newest
        # tree until then, and a program that converges (the port itself
        # takes 15) never pays for it at all.
        watching = passes >= _CYCLE_WATCH_FROM
        outcomes = each_file_with(files, indexes, lambda file, index: file_pass(resolver, file, index))
        next_files = [outcome.file for outcome in outcomes]
        if not any(outcome.changed for outcome in outcomes):
            return next_files, passes
        if watching and repeats(watch, next_files):
            raise ConvergenceError(__flip_errors(
                program_statements(files), program_statements(next_files),
                "Compile loop cycles without settling. This is a compiler bug — "
                "a compile() pass is not idempotent."))
        watch = next_watch(watch, watching, next_files)
        previous, files, indexes = files, next_files, [outcome.index for outcome in outcomes]
    raise ConvergenceError(__flip_errors(
        program_statements(previous), program_statements(files),
        f"Compile loop failed to converge after {_MAX_COMPILE_ITERATIONS} iterations. "
        "This is a compiler bug — a compile() pass is not idempotent."))


def __converge_layers(layers: list[list[SourceFile]]) -> list[list[SourceFile]]:
    """Converge each layer on the root of the layers beneath it (#136): a
    library is settled before anything above it compiles, and is never
    compiled again. Returns each layer's converged files."""
    base: g.ResolverRoot | None = None
    out: list[list[SourceFile]] = []
    for layer in layers:
        converged, _passes = __converge(layer, base)
        base = root_resolver_of_files(converged, base)
        out.append(converged)
    return out


@dataclasses.dataclass(frozen=True)
class _Failed:
    """A compile that ended in errors. `warnings` are those the diagnostics
    pass found before a LATER stage failed: they are reported all the same,
    as the port does. (When the diagnostics themselves fail, `errors` already
    holds their warnings — on that failure everything prints together.)"""
    errors: list[Error]
    warnings: list[Error]


@dataclasses.dataclass(frozen=True)
class _Analysed:
    """The front end's result on a clean program (#26): the converged
    files and the warnings. Every error a program can have is found by
    `__analyse`; one found later is a compiler bug."""
    files: list[SourceFile]
    warnings: list[Error]


def __analyse(layers: list[list[SourceFile]], owners: "list[library_rules.Owner]",
              enabled_warnings: frozenset[str]) -> _Analysed | _Failed:
    """The front end on a program's layers, as data: convergence and the
    checks on the converged tree. The compile carries on from _Analysed;
    an editor reports either. Raises ConvergenceError when a convergence
    does not settle."""
    # Regex literals: validate at compile time and intern each distinct
    # pattern as one shared `$regexes::` global. Before convergence — the
    # created globals need typing like any other statement. Each layer's
    # globals join that layer (#26).
    layers, regex_errors = lowering.regexes.fix_global_regexes(layers, [o.library for o in owners])
    if regex_errors:
        return _Failed(regex_errors, [])
    return __check_converged(__converge_layers(layers), owners, enabled_warnings)


def __check_converged(converged: list[list[SourceFile]], owners: "list[library_rules.Owner]",
                      enabled_warnings: frozenset[str]) -> _Analysed | _Failed:
    """Rule 2 (#136): no orphan instances. On the converged layers, where
    every instance's interface and types have resolved. Then the check
    phase, on all of them at once."""
    orphans = [err for owner, layer in zip(owners, converged)
               for err in library_rules.orphan_errors(owner, program_statements(layer))]
    if orphans:
        return _Failed(orphans, [])
    return __checked_layer([file for layer in converged for file in layer], None, enabled_warnings, True)


def __checked_layer(files: list[SourceFile], base: g.ResolverRoot | None,
                    enabled_warnings: frozenset[str], whole_program: bool) -> _Analysed | _Failed:
    """Global lambdas become functions and the affine drops go in, then the
    checks. `base`: statements beneath these, already through this phase,
    that they resolve against but which are not checked again (the port's
    language server checks its libraries once and its program on them). A
    compile has none. `whole_program`: whether the statements are one program
    to build, which has exactly one main (__collect_diagnostics)."""
    return __checked_program(__prepared_layer(files, base), base, enabled_warnings, whole_program)


def __prepared_layer(files: list[SourceFile], base: g.ResolverRoot | None) -> list[SourceFile]:
    """The files as the checks take them: global lambdas lowered to
    functions and the affine drops in, converged again when the drops changed
    anything. The port's language server keeps a program's files, so that a
    later analysis of the files edited since can check them on the rest
    (#235)."""
    # A global `let` holding a lambda is a function by another name — rewrite
    # it to one now that inference is done (every lambda is fully typed), so
    # it compiles as an ordinary function rather than a lazy fun_t global.
    files = each_file(files, lowering.lambda_globals.lower_lambda_globals)

    # Affine drops: a never-referenced `[linear]` binding whose type has a Drop
    # instance is consumed by an inserted scope-exit `drop(x)` (see
    # lowering/drops.py). Needs converged types to decide, and a re-convergence
    # afterwards so the inserted calls resolve like ordinary code.
    files, dropped = lowering.drops.insert_drops(files, base)
    if dropped:
        files, _passes = __converge(files, base)
    return files


def __checked_program(files: list[SourceFile], base: g.ResolverRoot | None,
                      enabled_warnings: frozenset[str], whole_program: bool) -> _Analysed | _Failed:
    """The check phase, after the drops re-convergence: diagnostics, then
    linearity on a clean check. Once the diagnostics pass, their warnings
    ride along whatever fails later."""
    new_statements = program_statements(files)
    resolver = root_resolver_of_files(files, base)
    failures, warnings = __collect_diagnostics(new_statements, resolver, enabled_warnings, whole_program)
    if failures:
        return _Failed(failures, [])

    # Linear-type check: runs on the converged, type-resolved templates
    # (pre-monomorphisation). Each `<[linear] T>` generic body is checked
    # once here; the instantiation-site kind check lives in generics.py.
    linearity_errors = lowering.linearity.check_linearity(new_statements, resolver)
    if linearity_errors:
        return _Failed(linearity_errors, warnings)
    return _Analysed(files, warnings)


def __iterate_and_compile(layers: list[list[SourceFile]],
                          owners: "list[library_rules.Owner] | None" = None, just_testing = False, optimization_level: int = 0, headers: tuple[str, ...] = ("yafl.h",), profile: bool = False,
                          enabled_warnings: frozenset[str] = warning_flags.resolve_enabled_warnings([]),
                          optimiser: "OptimiserOptions" = None) -> tuple[str, list[Error]] | _Failed:
    """`layers`: the program's files, one list per library in dependency
    order and the program's own last (#136); `owners`, who
    declares each (None: one program and no libraries). Returns (c_code,
    warnings) on success, or _Failed on failure."""
    if owners is None:
        owners = [library_rules.Owner(None, frozenset())] * len(layers)
    analysed = __analyse(layers, owners, enabled_warnings)
    if isinstance(analysed, _Failed):
        return analysed
    files, warnings = analysed.files, analysed.warnings
    mains = [statement for statement in program_statements(files)
             if isinstance(statement, s.FunctionStatement) and __is_main_function(statement)]

    # [hashed] functions split into wrapper + $hraw sibling — needs converged
    # types (the parameter's EnumSpec), and must precede monomorphisation so
    # generic callers monomorphise against the WRAPPER.
    files, hashed_errors, hashed = lowering.hashed.lower_hashed(files)
    if hashed_errors:
        return _Failed(hashed_errors, warnings)
    if hashed:
        files, _passes = __converge(files)

    # Lower first-class trait instances to witness class + [trait] record —
    # AFTER every user-facing phase (diagnostics/linearity spoke of the
    # instance), BEFORE monomorphisation (which discharges against the
    # record lets). Re-converge so the new statements resolve.
    files, lowered = lowering.instances.lower_trait_instances(files)
    if lowered:
        files, _passes = __converge(files)

    # Tuple field names are sugar for the program as written, which ends
    # here: each becomes the position it meant, and from monomorphisation on —
    # where instances are shared by call sites that named their tuples
    # differently — a tuple has no field names to consult.
    files = lowering.field_names.erase_field_names(files)

    # All ok so let's create some C code
    files, poly_errors = lowering.generics.convert_generic_to_concrete(files)
    if poly_errors:
        return _Failed(poly_errors, warnings)
    # Any surviving reference from non-generic code to a generic template means
    # inference could not ground the call's type arguments: a compile error at
    # the use site, never a codegen crash.
    generic_call_errors = lowering.generics.report_unresolved_generic_calls(files)
    if generic_call_errors:
        return _Failed(generic_call_errors, warnings)
    # Same guard for TRAIT scope: a constraint that found no single provider
    # is a compile error naming the constraint, never a codegen crash naming
    # one of its methods.
    trait_errors = lowering.generics.report_undischarged_traits(files)
    if trait_errors:
        return _Failed(trait_errors, warnings)
    # Monomorphisation re-enters the compile fixpoint: a conversion inside a
    # generic template is undecidable (needs_conversion is conservative on
    # non-ground types), so each node of a freshly-instantiated body places its
    # own ConvertExpression only now, when its types are concrete — the same
    # node-owns-its-conversion step every ground node already ran during the
    # main converge. Sits before tail-loop lowering so a recursive call's boxed
    # arguments carry over to the loop back-edge.
    files, _passes = __converge(files)
    # Validates the enum-name resolution the breaker analysis relies on: an
    # ambiguous suffix match is an error rather than first-insertion-wins.
    _statements, enum_ref_errors = lowering.complex_enums.mark_complex_enums(program_statements(files))
    if enum_ref_errors:
        return _Failed(enum_ref_errors, warnings)
    files = lowering.constants.inline_constants(files)
    # `[tail]` self-recursion → loop. Runs before inlining / closure conversion,
    # while every self-call is still a direct, name-resolved call so the
    # recursion is detectable. Nested `[tail]` functions are lowered too; a
    # capturing one is closure-converted afterwards and the LoopExpression rides
    # along (its labels are function-local; it tracks renames). Union widening is
    # no longer an AST pass, so there is no ordering dependency on it — a [tail]
    # body's non-recursive exits are coerced to the return type when the
    # LoopExpression generates its body, and the recursive call (now a
    # RecurExpression) coerces its args to the parameter types at the back-edge.
    # Nested helpers that capture only to be called shed the closure: captures
    # become parameters (must precede tail_loop — self-calls are still calls).
    # Hoist nested function declarations BEFORE the tail rewrite: tail_loop
    # wraps the whole body in a LoopExpression, and a declaration carried
    # inside it is invisible to every later body scan (it would reach codegen
    # still LOCAL-scoped). Capturing helpers become lambda-lets that ride
    # into the loop and capture per iteration.
    files = each_file(files, lowering.lambda_lift.lift_captured_calls)
    files = each_file(files, lowering.hoist_nested.hoist_nested_functions)
    files, tail_errors = lowering.tail_loop.lower_tail_loops(files)
    if tail_errors:
        return _Failed(tail_errors, warnings)
    files = lowering.ast_inline.inline_ast(files, optimization_level)
    files = lowering.strings.fix_global_strings(files)
    files = lowering.integers.fix_global_integers(files)
    # Each scope's lets in an order that evaluates every let before its
    # readers; a let on a cycle becomes [lazy]. Needs the inliner's blocks and
    # the hoist's let-bound lambdas; precedes the [lazy] lowering, which then
    # lowers a promoted let like any other.
    files = each_file(files, lowering.let_order.order_lets)
    # [lazy] let lowering: wrap RHS in a lambda and rewrite reference sites
    # to LazyExpression.  Must run before lambdas so the synthesised
    # closure goes through normal closure conversion.
    files = lowering.lower_lazy_lets.lower_lazy_lets(files)
    files = lowering.lambdas.convert_lambdas_to_functions(files)
    files = lowering.simple_classes.lower_simple_classes(files)
    # Stamp every block/return with its exit identifiers, last — after every
    # pass that can create or copy blocks — so each block instance is unique.
    files = each_file(files, lowering.block_exits.assign_block_exits)
    union_discriminators = lowering.unions.collect_discriminator_ids(program_statements(files))
    c_parts = __create_c_code(files, mains[0], optimization_level=optimization_level,
                              union_discriminators=union_discriminators, headers=headers, profile=profile,
                              optimiser=optimiser or OptimiserOptions())
    return "".join(c_parts), warnings


def __tokenize_and_parse(source: list[Input]) -> tuple[list[SourceFile], list[Error]]:
    errors = []
    files = []

    # CANONICAL ORDER: parse by file NAME, never in the order the caller
    # happened to enumerate. Statement order is emission order, so the same
    # files fed in a different order emit different (equally valid) C — which
    # would make the port/Python byte contract depend on each caller matching
    # by hand. The port sorts identically (main.yafl parseMulti); the file name
    # is the only key both sides have, and it is the unit's path relative to
    # its root — `System/IO/fs.yafl` — which is exactly what the port sees
    # after each `#FILE#` marker.
    for input in sorted(source, key=lambda i: i.filename):
        tokens = tokenize(input.content, input.filename)
        result = parse(tokens)

        if result.errors:
            errors += result.errors
        elif result.value is not None:
            files.append(SourceFile(input.filename, list(result.value)))

    return files, errors


def __print_errors(errors: list[Error]) -> str:
    for error in sorted(set(errors)):
        print(error)
    return ""


def _candidate_namespaces(statements: list[s.Statement]) -> set[str]:
    """Namespaces a set of parsed statements might reference, as an
    over-approximation used to decide which libraries and namespaces to load.

    `import` is not mandatory, so we look at both the declared imports and every
    namespace-qualified (`::`) reference in the AST, and take every prefix of
    each. A qualified reference resolves as written, never relative to an
    import (the resolver applies imports to bare names only), so the two are
    never composed. Prefixes that are not namespaces simply match nothing.
    """
    imports: set[str] = set()
    quals: set[str] = set()

    def collect(resolver, thing):
        name = getattr(thing, "name", None)
        if isinstance(name, str) and "::" in name and isinstance(thing, (e.NamedExpression, t.NamedSpec)):
            quals.add(name)
        return rw.UNCHANGED

    for st in statements:
        group = getattr(st, "imports", None)
        if group is not None:
            for imp in group.imports:
                imports.add(imp.path)
        st.search_and_replace(g.ResolverRoot([]), collect)

    def prefixes(qualified: str) -> set[str]:
        parts = [p.split("@")[0] for p in qualified.split("::")]
        return {"::".join(parts[:i]) for i in range(1, len(parts) + 1)}

    candidates: set[str] = set()
    for name in imports | quals:
        candidates |= prefixes(name)
    return candidates


def _referenced_namespaces_only(layers: list[list[SourceFile]],
                                user_statements: list[s.Statement],
                                owned: set[str]) -> list[list[SourceFile]]:
    """Each library's statements whose namespace the program reaches, in their
    original order (statement order is emission order); one list of files per
    library, as given, since each converges as a layer of its own (#136). A
    file keeps its place when nothing in it is reached.

    The library worklist loads WHOLE libraries, but most of a library is
    usually unreferenced, and every statement loaded costs every pass of the
    compile loop. So the same `_candidate_namespaces` fixpoint runs again at
    namespace granularity: from the user's statements, through each namespace
    as it is reached, until nothing new is named. A statement belongs to the
    LONGEST owned namespace prefixing its qualified name — not to its file,
    since one file may declare several namespaces. One that belongs to none is
    always kept, and its references count.

    Names the compiler itself introduces (regex globals, lazy machinery, the
    drops' `Drop`, …) are not in the source, so they are not seen here: they
    must live in a namespace every program reaches — today, `System`."""
    def namespace_of(statement: s.Statement) -> str | None:
        name = getattr(statement, "name", "")
        return max((namespace for namespace in owned if name.startswith(f"{namespace}::")), key=len, default=None)

    library_statements = [statement for layer in layers for statement in program_statements(layer)]
    homes = [namespace_of(statement) for statement in library_statements]
    members: dict[str, list[s.Statement]] = {}
    for statement, namespace in zip(library_statements, homes):
        if namespace is not None:
            members.setdefault(namespace, []).append(statement)

    reached: set[str] = set()
    frontier = list(user_statements) + [statement for statement, namespace in zip(library_statements, homes)
                                        if namespace is None]
    while frontier:
        new = (_candidate_namespaces(frontier) & members.keys()) - reached
        reached |= new
        frontier = [statement for namespace in sorted(new) for statement in members[namespace]]
    def kept(file: SourceFile) -> SourceFile:
        return dataclasses.replace(file, statements=[
            statement for statement in file.statements
            if (namespace := namespace_of(statement)) is None or namespace in reached])

    return [[kept(file) for file in layer] for layer in layers]


def _library_layers(loaded: "list[tuple[libraries.Library, list[SourceFile]]]",
                    index: "dict[str, libraries.Library]"
                    ) -> "list[tuple[libraries.Library, list[SourceFile]]]":
    """The loaded libraries' statements as convergence layers (#136), every
    library after the libraries it references. A library depends on each
    library owning a namespace its statements reference. Among libraries
    free to go next, load order decides, so a load order that already puts
    dependencies first is kept as it is. Libraries that depend on each other
    are an error: neither could converge before the other."""
    dependencies = {id(library): {id(index[namespace])
                                  for namespace in _candidate_namespaces(program_statements(files))
                                  if namespace in index} - {id(library)}
                    for library, files in loaded}
    ordered: list[tuple[libraries.Library, list[SourceFile]]] = []
    placed: set[int] = set()
    remaining = list(loaded)
    while remaining:
        ready = next((entry for entry in remaining if dependencies[id(entry[0])] <= placed), None)
        if ready is None:
            # Keyed by root: unique per library, and stable from run to run.
            roots = {id(library): str(library.root) for library, _ in remaining}
            names = {str(library.root): library.manifest.name for library, _ in remaining}
            edges = {roots[id(library)]: [roots[dependency] for dependency in dependencies[id(library)]
                                          if dependency in roots]
                     for library, _ in remaining}
            cycle = next(scc for scc in langtools.strongly_connected_components(sorted(names), edges)
                         if len(scc) > 1)
            raise libraries.LibraryError(
                "libraries depend on each other: " + ", ".join(sorted(names[n] for n in cycle)))
        ordered.append(ready)
        placed.add(id(ready[0]))
        remaining.remove(ready)
    return ordered


def _gather_libraries(use_stdlib: bool, lib_paths: list[str] | None):
    """All libraries reachable on the search path (plus the build-tree dev System
    fallback when `use_stdlib` and no installed System is present)."""
    if use_stdlib:
        return libraries.available_libraries(lib_paths)
    return libraries.discover_libraries(libraries.search_paths(lib_paths))


def __test_registry_source(tests: list[s.FunctionStatement]) -> Input:
    """The `--test` main, as YAFL SOURCE — not hand-built IR.

    Everything downstream then treats it as ordinary code: monomorphisation,
    async lowering (so a test that suspends sequences correctly with no special
    handling), SSA validation and trim. Hand-building it would mean another
    pass-by-pass special case, and would have to reimplement task chaining.

    Every name is FULLY QUALIFIED, so this resolves without importing anything
    (qualified always resolves — namespaces are strict block-scoped), and
    referencing `System::Test::run` is itself what pulls the System::Test
    library in via the namespace worklist.
    """
    def esc(text: str) -> str:
        # Character by character, so nothing is escaped twice: backslash and
        # quote; newline, which would otherwise end the literal; and every
        # other control character as \u{x}, since an expected stdout may hold
        # tabs or carriage returns. Mirrored by the port's escapeForSource.
        return "".join("\\\\" if ch == "\\" else '\\"' if ch == '"' else "\\n" if ch == "\n"
                       else f"\\u{{{ord(ch):x}}}" if ord(ch) < 32 else ch
                       for ch in text)

    def case_expr(fn) -> str:
        qualified = g.simple_name(fn.name)
        # A shape check() will reject still gets a row; its error is reported.
        description, stdout = s.test_attribute_parts(fn.attributes.get("test")) or ("", None)
        expected = "System::None" if stdout is None else f'"{esc(stdout)}"'
        return (f'{tc}("{esc(qualified)}", "{esc(description)}", '
                f'"{esc(Path(fn.line_ref.filename).name)}", {fn.line_ref.line}, '
                f"{expected}, () => {qualified}())")

    tc = "System::Test::TestCase"

    # CHUNKED, and that is not cosmetic. A single `let b0 … let bN` chain
    # threading one list makes each binding's type depend on the previous,
    # and inference resolves exactly ONE link per convergence pass — so the
    # pass count grew with the test count and blew _MAX_COMPILE_ITERATIONS at
    # roughly ninety tests, with the loop reporting a non-idempotent compile
    # pass. Bounding each chain to _TEST_REGISTRY_CHUNK keeps the passes flat
    # however many tests there are.
    lines = ["namespace Yafl::TestMain", ""]
    chunks = [tests[i:i + _TEST_REGISTRY_CHUNK]
              for i in range(0, len(tests), _TEST_REGISTRY_CHUNK)] or [[]]
    for n, chunk in enumerate(chunks):
        lines.append(f"fun _cases{n}(): System::Containers::List<{tc}>")
        lines.append(f"  let b0 = System::Containers::List<{tc}>()")
        for i, fn in enumerate(chunk):
            lines.append(f"  let b{i + 1} = System::Containers::append<{tc}>(b{i}, {case_expr(fn)})")
        lines.append(f"  ret b{len(chunk)}")
        lines.append("")
    # BALANCED concat, not right-nested: nesting the chunks linearly would
    # reintroduce the same one-link-per-pass dependency the chunking removes,
    # just at chunk granularity. A balanced tree makes that term logarithmic.
    def join(parts: list[str]) -> str:
        if len(parts) == 1:
            return parts[0]
        mid = len(parts) // 2
        return f"System::Containers::concat<{tc}>({join(parts[:mid])}, {join(parts[mid:])})"
    joined = join([f"_cases{n}()" for n in range(len(chunks))])
    lines.append("fun main(): System::Int")
    lines.append(f"  ret System::Test::run({joined}, System::args())")
    return Input("\n".join(lines) + "\n", "$test_main.yafl")


def __is_source_main(statement: s.Statement) -> bool:
    """A user `main` as WRITTEN, before types resolve — `__is_main_function`
    inspects the compiled return type and so cannot be used this early. Under
    `--test` the user's main is ignored, not an error: you want to test a
    program that has one."""
    return (isinstance(statement, s.FunctionStatement)
            and g.bare_name(statement.name) == "main"
            and not statement.parameters.flatten())


def compile_project(source: list[Input], use_stdlib = False, just_testing = False,
                    optimization_level: int = 0,
                    lib_paths: list[str] | None = None,
                    profile: bool = False,
                    test_mode: bool = False,
                    enabled_warnings: frozenset[str] = warning_flags.resolve_enabled_warnings([]),
                    optimiser: "OptimiserOptions | None" = None) -> tuple[str, libraries.LinkSpec | None, list[Error]]:
    """Compile `source` together with every library it (transitively) references,
    discovered on the search path. Returns the generated C, the `LinkSpec`
    describing the headers/static libraries the loaded libraries need at link
    time, and any warnings (non-fatal diagnostics — the caller decides how to
    surface them). On error returns ("", None, []) after printing diagnostics."""
    user_files, errors = __tokenize_and_parse(source)
    if errors:
        return __print_errors(errors), None, []

    if test_mode:
        tests = [statement for statement in program_statements(user_files)
                 if isinstance(statement, s.FunctionStatement) and "test" in statement.attributes]
        if not tests:
            # A test binary with nothing in it must NOT be built and exit 0 —
            # that is a green run reporting coverage it does not have.
            return __print_errors([Error(LineRef.synthetic("", 0, 0),
                "--test: no [test] functions found")]), None, []
        kept = [dataclasses.replace(file, statements=[statement for statement in file.statements
                                                      if not __is_source_main(statement)])
                for file in user_files]
        registry, test_errors = __tokenize_and_parse([__test_registry_source(tests)])
        if test_errors:
            return __print_errors(test_errors), None, []
        user_files = kept + registry
    user_statements = program_statements(user_files)

    index = libraries.namespace_index(_gather_libraries(use_stdlib, lib_paths))
    if use_stdlib and "System" not in index and "System" in _candidate_namespaces(user_statements):
        # One error in place of an unresolved reference to every name the
        # program takes from System, and a declared result reported as a missing
        # `ret`. Mirrored by the port's loadProject.
        searched = ", ".join(str(p) for p in libraries.search_paths(lib_paths)) or "(empty)"
        raise libraries.LibraryError(
            f"namespace 'System' is not provided by any library on the search path: {searched}")

    # Permissive worklist: load every referenced library to a fixpoint, following
    # the references of each newly-loaded library. Libraries are loaded as source
    # and join the whole-program set; `trim` later drops anything unused.
    loaded_ids: set[int] = set()
    # Each library's own files, in load order: they converge as a layer of
    # their own (#136).
    loaded: list[tuple[libraries.Library, list[SourceFile]]] = []
    frontier = list(user_statements)
    while frontier:
        next_frontier: list[s.Statement] = []
        for namespace in sorted(_candidate_namespaces(frontier)):
            library = index.get(namespace)
            if library is None or id(library) in loaded_ids:
                continue
            loaded_ids.add(id(library))
            files, library_errors = __tokenize_and_parse(
                [Input(source.content, source.filename) for source in library.yafl_sources()])
            if library_errors:
                return __print_errors(library_errors), None, []
            loaded.append((library, files))
            next_frontier += program_statements(files)
        frontier = next_frontier

    seen: set[int] = set()
    loaded_libraries = [library for library in index.values()
                   if id(library) in loaded_ids and not (id(library) in seen or seen.add(id(library)))]
    owned = {namespace for library in loaded_libraries for namespace in library.namespaces}
    # Rule 1 (#136): each library declares only into its own namespaces, and
    # the program into none a library lists. Before pruning, so a misplaced
    # statement is reported whether or not anything reaches it.
    misplaced = [error for library, files in loaded
                 for error in library_rules.library_namespace_errors(
                     library.manifest.name, frozenset(library.namespaces), program_statements(files))]
    misplaced += library_rules.program_namespace_errors(
        {namespace: library.manifest.name for namespace, library in index.items()}, user_statements)
    if misplaced:
        return __print_errors(misplaced), None, []
    pruned = _referenced_namespaces_only([files for _, files in loaded], user_statements, owned)
    ordered = _library_layers([(library, files) for (library, _), files in zip(loaded, pruned)], index)
    layers = [files for _, files in ordered] + [user_files]
    owners = ([library_rules.Owner(library.manifest.name, frozenset(library.namespaces)) for library, _ in ordered]
              + [library_rules.Owner(None, frozenset(index))])
    link_spec = libraries.link_spec_for(loaded_libraries)

    # yafl.h is the runtime ABI baseline (the entrypoint references it), so it is
    # always included; loaded libraries append their own headers.
    headers = ("yafl.h",) + tuple(h for h in link_spec.headers if h != "yafl.h")

    try:
        compiled_result = __iterate_and_compile(layers, owners, just_testing=just_testing,
            optimization_level=optimization_level, headers=headers, profile=profile,
            enabled_warnings=enabled_warnings, optimiser=optimiser)
    except ConvergenceError as unsettled:
        return __print_errors(unsettled.errors), None, []
    if isinstance(compiled_result, _Failed):
        return __print_errors(compiled_result.errors), None, compiled_result.warnings

    c_code, warnings = compiled_result
    return c_code, link_spec, warnings


def compile(source: list[Input], use_stdlib = False, just_testing = False, optimization_level: int = 0, lib_paths: list[str] | None = None, profile: bool = False,
           enabled_warnings: frozenset[str] = warning_flags.resolve_enabled_warnings([])) -> str:
    c_code, _, warnings = compile_project(source, use_stdlib=use_stdlib, just_testing=just_testing,
        optimization_level=optimization_level, lib_paths=lib_paths, profile=profile,
        enabled_warnings=enabled_warnings)
    for w in sorted(set(warnings)):
        print(w, file=sys.stderr)
    return c_code



