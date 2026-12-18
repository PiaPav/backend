"""Definition collection from one already-parsed AST module."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable

from .complexity import collect_complexity_facts, project_legacy_metrics
from .expressions import annotation_value, dotted_name, infer_literal_type, simple_value
from .models import ArgumentInfo, ClassInfo, FieldInfo, FunctionInfo, ModuleInfo


def _decorators(node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    return [dotted_name(item) for item in node.decorator_list]


def _function_args(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ArgumentInfo]:
    arguments = node.args
    positional = [*arguments.posonlyargs, *arguments.args]
    defaults: list[ast.expr | None] = [None] * (len(positional) - len(arguments.defaults))
    defaults.extend(arguments.defaults)
    result: list[ArgumentInfo] = []
    for item, default in zip(positional, defaults):
        if item.arg in {"self", "cls"}:
            continue
        result.append(
            ArgumentInfo(
                name=item.arg,
                annotation=annotation_value(item.annotation),
                default=simple_value(default),
                line=item.lineno,
                column=item.col_offset,
            )
        )
    if arguments.vararg:
        result.append(
            ArgumentInfo(
                name=f"*{arguments.vararg.arg}",
                annotation=annotation_value(arguments.vararg.annotation),
            )
        )
    for item, default in zip(arguments.kwonlyargs, arguments.kw_defaults):
        result.append(
            ArgumentInfo(
                name=item.arg,
                annotation=annotation_value(item.annotation),
                default=simple_value(default),
                line=item.lineno,
                column=item.col_offset,
            )
        )
    if arguments.kwarg:
        result.append(
            ArgumentInfo(
                name=f"**{arguments.kwarg.arg}",
                annotation=annotation_value(arguments.kwarg.annotation),
            )
        )
    return result


def _function(
    node: ast.FunctionDef | ast.AsyncFunctionDef, module: ModuleInfo, owner: str | None
) -> FunctionInfo:
    facts = collect_complexity_facts(node)
    return FunctionInfo(
        name=node.name,
        args=_function_args(node),
        # The public contract keeps function return annotations verbatim while
        # field generics use the compact parent/child representation.
        return_type=ast.unparse(node.returns) if node.returns is not None else None,
        decorators=_decorators(node),
        metrics=project_legacy_metrics(facts),
        complexity_facts=facts,
        node=node,
        owner=owner,
        file=module.file,
        line=node.lineno,
        column=node.col_offset,
    )


class _SelfBindingVisitor(ast.NodeVisitor):
    """Detect any binding which makes ``self`` an unsafe receiver."""

    rebound = False

    def visit_Name(self, node: ast.Name) -> None:
        if node.id == "self" and isinstance(node.ctx, (ast.Store, ast.Del)):
            self.rebound = True

    def visit_alias(self, node: ast.alias) -> None:
        if (node.asname or node.name.split(".", 1)[0]) == "self":
            self.rebound = True

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name == "self":
            self.rebound = True
        self.generic_visit(node)

    def visit_MatchAs(self, node: ast.MatchAs) -> None:
        if node.name == "self":
            self.rebound = True
        self.generic_visit(node)

    def visit_MatchStar(self, node: ast.MatchStar) -> None:
        if node.name == "self":
            self.rebound = True

    def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
        if node.rest == "self":
            self.rebound = True
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        if "self" in node.names:
            self.rebound = True

    visit_Nonlocal = visit_Global

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if node.name == "self":
            self.rebound = True

        for decorator in node.decorator_list:
            self.visit(decorator)
        self._visit_argument_declarations(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        self._visit_type_param_expressions(node)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if node.name == "self":
            self.rebound = True

        for decorator in node.decorator_list:
            self.visit(decorator)
        for base in node.bases:
            self.visit(base)
        for keyword in node.keywords:
            self.visit(keyword.value)
        self._visit_type_param_expressions(node)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._visit_argument_declarations(node.args)

    def _visit_argument_declarations(self, arguments: ast.arguments) -> None:
        for default in arguments.defaults:
            self.visit(default)
        for default in arguments.kw_defaults:
            if default is not None:
                self.visit(default)
        parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        if arguments.vararg is not None:
            parameters.append(arguments.vararg)
        if arguments.kwarg is not None:
            parameters.append(arguments.kwarg)
        for parameter in parameters:
            if parameter.annotation is not None:
                self.visit(parameter.annotation)

    def _visit_type_param_expressions(self, node: ast.AST) -> None:
        for parameter in getattr(node, "type_params", ()):
            bound = getattr(parameter, "bound", None)
            if bound is not None:
                self.visit(bound)
            default = getattr(parameter, "default_value", None)
            if default is not None:
                self.visit(default)

    def _visit_comprehension(self, node: ast.AST) -> None:
        # Iteration targets are scoped to the comprehension, but named
        # expressions in its evaluated expressions bind in the method.
        for generator in node.generators:
            self.visit(generator.iter)
            for condition in generator.ifs:
                self.visit(condition)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)

    visit_ListComp = _visit_comprehension
    visit_SetComp = _visit_comprehension
    visit_DictComp = _visit_comprehension
    visit_GeneratorExp = _visit_comprehension


def is_canonical_instance_method(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    positional = [*node.args.posonlyargs, *node.args.args]
    decorator_names = {dotted_name(item) for item in node.decorator_list}
    if not positional or positional[0].arg != "self":
        return False
    if any(
        name.rsplit(".", 1)[-1]
        in {"staticmethod", "classmethod", "property", "setter", "deleter"}
        for name in decorator_names
    ):
        return False
    visitor = _SelfBindingVisitor()
    for statement in node.body:
        visitor.visit(statement)
    return not visitor.rebound


def _class_fields(
    node: ast.ClassDef, module: ModuleInfo,
) -> tuple[list[FieldInfo], list[FieldInfo]]:
    fields: list[FieldInfo] = []
    canonical_fields: list[FieldInfo] = []
    constructor_fields: list[FieldInfo] = []
    seen: set[str] = set()
    canonical_seen: set[str] = set()

    def append(field: FieldInfo) -> bool:
        if field.name not in seen:
            seen.add(field.name)
            fields.append(field)
            return True
        return False

    def append_canonical(field: FieldInfo) -> None:
        if field.name not in canonical_seen:
            canonical_seen.add(field.name)
            canonical_fields.append(field)

    for statement in node.body:
        if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
            field = FieldInfo(
                    name=statement.target.id,
                    annotation=annotation_value(statement.annotation),
                    value=simple_value(statement.value),
                    value_node=statement.value,
                    annotation_node=statement.annotation,
                    annotation_source=ast.unparse(statement.annotation),
                    file=module.file,
                    line=statement.lineno,
                    column=statement.col_offset,
                )
            append(field)
            append_canonical(field)
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets: Iterable[ast.expr]
            value: ast.expr | None
            if isinstance(statement, ast.Assign):
                targets, value = statement.targets, statement.value
            else:
                targets, value = [statement.target], statement.value
            for target in targets:
                if isinstance(target, ast.Name):
                    field = FieldInfo(
                            name=target.id,
                            annotation=infer_literal_type(value),
                            value=simple_value(value),
                            value_node=value,
                            file=module.file,
                            line=statement.lineno,
                            column=statement.col_offset,
                        )
                    append(field)
                    append_canonical(field)

    init = next(
        (
            statement
            for statement in node.body
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
            and statement.name == "__init__"
        ),
        None,
    )
    if init:
        class ConstructorStatementVisitor(ast.NodeVisitor):
            def __init__(self) -> None:
                self.statements: list[ast.Assign | ast.AnnAssign] = []

            def visit_Assign(self, statement: ast.Assign) -> None:
                self.statements.append(statement)
                self.generic_visit(statement)

            def visit_AnnAssign(self, statement: ast.AnnAssign) -> None:
                self.statements.append(statement)
                self.generic_visit(statement)

            def _skip_scope(self, scope: ast.AST) -> None:
                return

            visit_FunctionDef = _skip_scope
            visit_AsyncFunctionDef = _skip_scope
            visit_ClassDef = _skip_scope
            visit_Lambda = _skip_scope
            visit_ListComp = _skip_scope
            visit_SetComp = _skip_scope
            visit_DictComp = _skip_scope
            visit_GeneratorExp = _skip_scope

        visitor = ConstructorStatementVisitor()
        for constructor_statement in init.body:
            visitor.visit(constructor_statement)
        for statement in visitor.statements:
            target: ast.expr | None = None
            annotation = None
            value = None
            if isinstance(statement, ast.AnnAssign):
                target, annotation, value = (
                    statement.target,
                    annotation_value(statement.annotation),
                    statement.value,
                )
            elif isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                target, value = statement.targets[0], statement.value
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            ):
                field = FieldInfo(
                        name=target.attr,
                        annotation=annotation or _called_name(value),
                        value=simple_value(value),
                        value_node=value,
                        annotation_node=(statement.annotation if isinstance(statement, ast.AnnAssign) else None),
                        annotation_source=(ast.unparse(statement.annotation) if isinstance(statement, ast.AnnAssign) else None),
                        file=module.file,
                        line=statement.lineno,
                        column=statement.col_offset,
                    )
                if append(field):
                    constructor_fields.append(field)

    if init is not None and is_canonical_instance_method(init):
        for field in constructor_fields:
            append_canonical(field)

    class InstanceFieldVisitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.statements: list[ast.Assign | ast.AnnAssign] = []

        def visit_Assign(self, statement: ast.Assign) -> None:
            if len(statement.targets) == 1:
                self.statements.append(statement)
            self.generic_visit(statement.value)

        def visit_AnnAssign(self, statement: ast.AnnAssign) -> None:
            self.statements.append(statement)
            if statement.value is not None:
                self.visit(statement.value)

        def _skip_scope(self, node: ast.AST) -> None:
            return

        visit_FunctionDef = _skip_scope
        visit_AsyncFunctionDef = _skip_scope
        visit_ClassDef = _skip_scope
        visit_Lambda = _skip_scope
        visit_ListComp = _skip_scope
        visit_SetComp = _skip_scope
        visit_DictComp = _skip_scope
        visit_GeneratorExp = _skip_scope

    for method in node.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if method is init:
            continue
        if not is_canonical_instance_method(method):
            continue
        visitor = InstanceFieldVisitor()
        for statement in method.body:
            visitor.visit(statement)
        for statement in visitor.statements:
            target = (
                statement.target
                if isinstance(statement, ast.AnnAssign)
                else statement.targets[0]
            )
            if not (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            ):
                continue
            value = statement.value
            annotation_node = (
                statement.annotation if isinstance(statement, ast.AnnAssign) else None
            )
            append_canonical(FieldInfo(
                name=target.attr,
                annotation=(
                    annotation_value(annotation_node)
                    if annotation_node is not None
                    else _called_name(value)
                ),
                value=simple_value(value), value_node=value,
                annotation_node=annotation_node,
                annotation_source=(ast.unparse(annotation_node) if annotation_node is not None else None),
                file=module.file, line=statement.lineno, column=statement.col_offset,
            ))
    return fields, canonical_fields


def _called_name(node: ast.expr | None) -> str | None:
    return dotted_name(node.func) if isinstance(node, ast.Call) else infer_literal_type(node)


def _module_constant(
    node: ast.Assign | ast.AnnAssign, module: ModuleInfo
) -> tuple[list[FieldInfo], list[FieldInfo]]:
    """Collect legacy constants and canonical direct-name declarations."""
    if isinstance(node, ast.Assign):
        targets = node.targets
        value = node.value
        annotation = infer_literal_type(value)
    else:
        targets = [node.target]
        value = node.value
        annotation = annotation_value(node.annotation)
    literal_nodes = (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set, ast.UnaryOp)
    canonical = [
        FieldInfo(
            name=target.id,
            annotation=annotation,
            value=simple_value(value),
            value_node=value,
            file=module.file,
            line=node.lineno,
            column=node.col_offset,
        )
        for target in targets
        if isinstance(target, ast.Name)
    ]
    legacy = canonical if value is None or isinstance(value, literal_nodes) else []
    return legacy, canonical


def collect_definitions(
    module: ModuleInfo, on_node: Callable[[ast.stmt], None] | None = None
) -> None:
    for node in module.tree.body:
        if on_node is not None:
            on_node(node)
        if isinstance(node, ast.ClassDef):
            fields, canonical_fields = _class_fields(node, module)
            info = ClassInfo(
                name=node.name,
                parents=[dotted_name(item) for item in node.bases],
                parent_nodes=list(node.bases),
                fields=fields,
                canonical_fields=canonical_fields,
                decorators=_decorators(node),
                node=node,
                module=module.module,
                file=module.file,
                line=node.lineno,
                column=node.col_offset,
            )
            info.methods = [
                _function(item, module, owner=node.name)
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            ]
            info.abstract_methods = {
                method.name
                for method in info.methods
                if any(name.rsplit(".", 1)[-1] == "abstractmethod" for name in method.decorators)
            }
            module.classes.append(info)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            module.functions.append(_function(node, module, owner=None))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            legacy_constants, canonical_constants = _module_constant(node, module)
            module.constants.extend(legacy_constants)
            module.canonical_constants.extend(canonical_constants)
