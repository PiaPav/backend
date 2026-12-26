"""Conservative P5 reads of canonical module constants (semantics v9 only)."""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from typing import Any

from .models import ImportInfo, ModuleInfo
from .project_index import ProjectIndex


def collect_data_references(index: ProjectIndex, owner_ids: dict[int, str],
                            constant_ids: dict[int, str]) -> list[dict[str, Any]]:
    """Collect only reads whose declaration and binding are statically stable.

    This deliberately models lexical binding, not arbitrary import-time side
    effects.  Unsupported dynamic scopes and star imports therefore suppress
    facts rather than producing optimistic ``exact`` references.
    """
    constants: dict[str, dict[str, list[str]]] = {}
    for name, module in index.by_module.items():
        grouped: dict[str, list[str]] = defaultdict(list)
        for item in module.canonical_constants:
            if item.value_node is not None and id(item) in constant_ids:
                grouped[item.name].append(constant_ids[id(item)])
        constants[name] = grouped

    result: list[dict[str, Any]] = []
    ordinal = 0

    def add(module: ModuleInfo, owner: str, node: ast.expr, candidates: list[str], stable: bool) -> None:
        nonlocal ordinal
        ordinal += 1
        unique = sorted(set(candidates))
        resolution = "exact" if stable and len(unique) == 1 else (
            "ambiguous" if len(unique) > 1 else "unresolved"
        )
        result.append({
            "id": f"data_reference:{module.relative_path.as_posix()}:{node.lineno}:{node.col_offset}:{ordinal}",
            "owner_id": owner,
            "expression": ast.unparse(node),
            "location": {"path": module.relative_path.as_posix(), "line": node.lineno, "column": node.col_offset},
            "resolution": resolution,
            "target_id": unique[0] if resolution == "exact" else None,
            "candidate_ids": unique if resolution == "ambiguous" else [],
        })

    for module in index.modules:
        # A shadowed module is not the canonical declaration target.
        own_constants = constants.get(module.module, {}) if index.by_module.get(module.module) is module else {}
        top_level_imports = {
            (item.statement_line, item.statement_column, item.alias_index): item
            for item in module.canonical_imports
            if any(item.statement_line == statement.lineno and item.statement_column == statement.col_offset
                   for statement in module.tree.body
                   if isinstance(statement, (ast.Import, ast.ImportFrom)))
        }
        unsafe_module = any(
            isinstance(statement, ast.ImportFrom) and any(alias.name == "*" for alias in statement.names)
            for statement in module.tree.body
        )
        bindings: Counter[str] = Counter()

        class BindingScan(ast.NodeVisitor):
            def visit_Name(self, node: ast.Name) -> None:
                if isinstance(node.ctx, (ast.Store, ast.Del)):
                    bindings[node.id] += 1

            def visit_alias(self, node: ast.alias) -> None:
                bindings[node.asname or node.name.split(".", 1)[0]] += 1

            def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
                if node.name:
                    bindings[node.name] += 1
                self.generic_visit(node)

            def visit_MatchAs(self, node: ast.MatchAs) -> None:
                if node.name:
                    bindings[node.name] += 1
                self.generic_visit(node)

            def visit_MatchStar(self, node: ast.MatchStar) -> None:
                if node.name:
                    bindings[node.name] += 1

            def visit_MatchMapping(self, node: ast.MatchMapping) -> None:
                if node.rest:
                    bindings[node.rest] += 1
                self.generic_visit(node)

            def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
                bindings[node.name] += 1
                self._global_writes(node)

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node: ast.ClassDef) -> None:
                bindings[node.name] += 1

            def _global_writes(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
                declared: set[str] = set()
                written: set[str] = set()

                class GlobalScan(ast.NodeVisitor):
                    def visit_Global(self, item: ast.Global) -> None:
                        declared.update(item.names)

                    def visit_Name(self, item: ast.Name) -> None:
                        if isinstance(item.ctx, (ast.Store, ast.Del)):
                            written.add(item.id)

                    def visit_alias(self, item: ast.alias) -> None:
                        written.add(item.asname or item.name.split(".", 1)[0])

                    def visit_ExceptHandler(self, item: ast.ExceptHandler) -> None:
                        if item.name:
                            written.add(item.name)
                        self.generic_visit(item)

                    def visit_MatchAs(self, item: ast.MatchAs) -> None:
                        if item.name:
                            written.add(item.name)
                        self.generic_visit(item)

                    def visit_MatchStar(self, item: ast.MatchStar) -> None:
                        if item.name:
                            written.add(item.name)

                    def visit_MatchMapping(self, item: ast.MatchMapping) -> None:
                        if item.rest:
                            written.add(item.rest)
                        self.generic_visit(item)

                    def visit_FunctionDef(self, item: ast.FunctionDef) -> None:
                        written.add(item.name)

                    visit_AsyncFunctionDef = visit_FunctionDef

                    def visit_ClassDef(self, item: ast.ClassDef) -> None:
                        written.add(item.name)

                    def visit_Lambda(self, item: ast.Lambda) -> None:
                        return

                scanner = GlobalScan()
                for child in node.body:
                    scanner.visit(child)
                for name in declared & written:
                    bindings[name] += 1

        scanner = BindingScan()
        for statement in module.tree.body:
            scanner.visit(statement)

        active_constants: dict[str, list[str]] = {}
        active_imports: dict[str, tuple[str, str | None]] = {}

        class Reader(ast.NodeVisitor):
            def __init__(self, owner: str, local: set[str] | None = None, supported: bool = True) -> None:
                self.owner, self.local, self.supported = owner, local or set(), supported

            def visit_Name(self, node: ast.Name) -> None:
                if not self.supported or not isinstance(node.ctx, ast.Load) or node.id in self.local:
                    return
                if node.id in active_constants:
                    add(module, self.owner, node, active_constants[node.id],
                        not unsafe_module and bindings[node.id] == 1)
                elif node.id in active_imports:
                    target_module, name = active_imports[node.id]
                    if name is not None and name in constants.get(target_module, {}):
                        add(module, self.owner, node, constants[target_module][name],
                            not unsafe_module and bindings[node.id] == 1)

            def visit_Attribute(self, node: ast.Attribute) -> None:
                if (self.supported and isinstance(node.ctx, ast.Load)
                        and isinstance(node.value, ast.Name) and node.value.id not in self.local):
                    imported = active_imports.get(node.value.id)
                    if imported and imported[1] is None and node.attr in constants.get(imported[0], {}):
                        add(module, self.owner, node, constants[imported[0]][node.attr],
                            not unsafe_module and bindings[node.value.id] == 1)
                        return
                self.generic_visit(node)

            def _skip(self, node: ast.AST) -> None:
                return

            visit_Lambda = visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = _skip
            visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _skip

        file_owner = owner_ids[id(module)]
        for statement in module.tree.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)):
                if statement.value is not None:
                    Reader(file_owner).visit(statement.value)
                targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                for target in targets:
                    if isinstance(target, ast.Name) and statement.value is not None:
                        active_constants.pop(target.id, None)
                        active_imports.pop(target.id, None)
                        if target.id in own_constants:
                            active_constants[target.id] = own_constants[target.id]
            elif isinstance(statement, (ast.Import, ast.ImportFrom)):
                for alias_index, alias in enumerate(statement.names):
                    local = alias.asname or (alias.name.split(".", 1)[0] if isinstance(statement, ast.Import) else alias.name)
                    active_constants.pop(local, None)
                    active_imports.pop(local, None)
                    imported = top_level_imports.get((statement.lineno, statement.col_offset, alias_index))
                    resolved = _resolved_import(imported, statement, alias, index)
                    if resolved is not None:
                        active_imports[local] = resolved
            elif isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _read_callable_configuration(statement, file_owner, Reader)
                function = next((item for item in module.functions if item.node is statement), None)
                if function:
                    _read_callable(statement, owner_ids[id(function)], Reader)
            elif isinstance(statement, ast.ClassDef):
                # Class bodies have their own namespace.  Only methods are safe.
                class_info = next((item for item in module.classes if item.node is statement), None)
                if class_info:
                    for method in class_info.methods:
                        if method.node:
                            _read_callable(method.node, owner_ids[id(method)], Reader)
            else:
                Reader(file_owner).visit(statement)
    return result


def _resolved_import(imported: ImportInfo | None, statement: ast.Import | ast.ImportFrom,
                     alias: ast.alias, index: ProjectIndex) -> tuple[str, str | None] | None:
    if imported is None or alias.name == "*" or imported.local_module is None:
        return None
    target = index.by_module.get(imported.local_module)
    if target is None or target is not index.by_module.get(target.module):
        return None
    if isinstance(statement, ast.Import):
        # Unaliased dotted imports bind the first package, not the leaf module.
        bound_module = imported.local_module if alias.asname else alias.name.split(".", 1)[0]
        return (bound_module, None) if bound_module in index.by_module else None
    # A resolved child is a module binding; a base-module fallback is a member.
    child_suffix = f".{alias.name}"
    if imported.local_module.endswith(child_suffix) and imported.imported_path == imported.local_module:
        return imported.local_module, None
    return imported.local_module, alias.name


def _read_callable_configuration(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str,
                                 reader_type: type[ast.NodeVisitor]) -> None:
    reader = reader_type(owner)
    for expression in (*node.decorator_list, *node.args.defaults,
                       *(item for item in node.args.kw_defaults if item is not None)):
        reader.visit(expression)


def _read_callable(node: ast.FunctionDef | ast.AsyncFunctionDef, owner: str,
                   reader_type: type[ast.NodeVisitor]) -> None:
    bound = {arg.arg for arg in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)}
    if node.args.vararg:
        bound.add(node.args.vararg.arg)
    if node.args.kwarg:
        bound.add(node.args.kwarg.arg)
    globals_: set[str] = set()
    unsupported = False

    class Bindings(ast.NodeVisitor):
        def visit_Name(self, item: ast.Name) -> None:
            if isinstance(item.ctx, (ast.Store, ast.Del)):
                bound.add(item.id)

        def visit_Global(self, item: ast.Global) -> None:
            globals_.update(item.names)

        def visit_alias(self, item: ast.alias) -> None:
            bound.add(item.asname or item.name.split(".", 1)[0])

        def visit_ExceptHandler(self, item: ast.ExceptHandler) -> None:
            if item.name:
                bound.add(item.name)
            self.generic_visit(item)

        def visit_MatchAs(self, item: ast.MatchAs) -> None:
            if item.name:
                bound.add(item.name)
            self.generic_visit(item)

        def visit_MatchStar(self, item: ast.MatchStar) -> None:
            if item.name:
                bound.add(item.name)

        def visit_MatchMapping(self, item: ast.MatchMapping) -> None:
            if item.rest:
                bound.add(item.rest)
            self.generic_visit(item)

        def visit_FunctionDef(self, item: ast.FunctionDef) -> None:
            bound.add(item.name)

        visit_AsyncFunctionDef = visit_FunctionDef

        def visit_ClassDef(self, item: ast.ClassDef) -> None:
            bound.add(item.name)

        def visit_Lambda(self, item: ast.Lambda) -> None:
            return

        def visit_Call(self, item: ast.Call) -> None:
            nonlocal unsupported
            if isinstance(item.func, ast.Name) and item.func.id in {"exec", "eval", "locals", "globals"}:
                unsupported = True
            self.generic_visit(item)

        def visit_ImportFrom(self, item: ast.ImportFrom) -> None:
            nonlocal unsupported
            if any(alias.name == "*" for alias in item.names):
                unsupported = True
            self.generic_visit(item)

    scan = Bindings()
    for statement in node.body:
        scan.visit(statement)
    reader = reader_type(owner, bound - globals_, not unsupported)
    for statement in node.body:
        reader.visit(statement)
