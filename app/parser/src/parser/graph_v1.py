"""Projection of analyzed parser facts into the transitional Graph DTO v1."""
from __future__ import annotations

from typing import Any
import json
from collections import Counter

# ЛОКАЛЬНО:
# from backend.app.algorithm.src.graph_dto import graph_fingerprint, validate_graph_v1, PARSER_SEMANTICS_VERSION
# В КОНТЕЙНЕРЕ:
from graph_dto import graph_fingerprint, validate_graph_v1, PARSER_SEMANTICS_VERSION
from .logic.data_references import collect_data_references
from .logic.models import FunctionComplexityFacts, ModuleInfo
from .logic.project_index import ProjectIndex


def _file_id(module: ModuleInfo) -> str:
    return f"file:{module.relative_path.as_posix()}"


def _location(module: ModuleInfo, line: int | None, column: int | None) -> dict[str, Any]:
    return {"path": module.relative_path.as_posix(), "line": line or 1, "column": column or 0}


def _complexity_facts(module: ModuleInfo, facts: FunctionComplexityFacts) -> dict[str, Any]:
    def location(line: int, column: int) -> dict[str, Any]:
        return _location(module, line, column)

    return {
        "span": {
            "start": location(facts.start_line, facts.start_column),
            "end": location(facts.end_line, facts.end_column),
        },
        "is_async": facts.is_async,
        "controls": [
            {
                "kind": item.kind,
                "parent_index": item.parent_index,
                "location": location(item.line, item.column),
                "operand_count": item.operand_count,
                "case_count": item.case_count,
                "filter_count": item.filter_count,
                **({"expression": item.expression} if item.expression is not None else {}),
            }
            for item in facts.controls
        ],
        "occurrences": [
            {
                "kind": item.kind,
                "location": location(item.line, item.column),
                **({"expression": item.expression} if item.expression is not None else {}),
            }
            for item in facts.occurrences
        ],
    }


def _legacy_call_occurrences(calls: list[Any]) -> int:
    count = 0
    for call in calls:
        count += 1
        for argument in getattr(call, "args", []):
            value = getattr(argument, "value", None)
            if isinstance(value, dict) and value.get("type") == "call":
                count += _legacy_mapping_call_occurrences(value)
    return count


def _legacy_mapping_call_occurrences(call: dict[str, Any]) -> int:
    return 1 + sum(
        _legacy_mapping_call_occurrences(value)
        for argument in call.get("args", []) if isinstance(argument, dict)
        for value in (argument.get("value"),)
        if isinstance(value, dict) and value.get("type") == "call"
    )


def build_graph_v1(
    index: ProjectIndex, *, parser_semantics_version: int = PARSER_SEMANTICS_VERSION,
) -> dict[str, Any]:
    if type(parser_semantics_version) is not int or parser_semantics_version not in {7, 8, 9}:
        raise ValueError("parser_semantics_version must be 7, 8, or 9")
    nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    callsites: list[dict[str, Any]] = []
    type_references: list[dict[str, Any]] = []
    import_references: list[dict[str, Any]] = []
    owner_structural_facts: list[dict[str, Any]] = []
    declaration_ids: dict[int, str] = {}
    constant_ids: dict[int, str] = {}
    target_ids: dict[tuple[str, int], str] = {}
    module_files = {id(module): _file_id(module) for module in index.modules}
    effective_files = {name: module_files[id(module)] for name, module in index.by_module.items()}
    required_constructors = {
        call.target
        for module in index.modules
        for call in (
            module.canonical_callsites
            + [item for function in module.functions for item in function.canonical_callsites]
            + [item for class_info in module.classes for method in class_info.methods for item in method.canonical_callsites]
        )
        if call.resolution == "exact" and call.target and call.target[0] == "constructor"
    }
    for module in index.modules:
        file_id = module_files[id(module)]
        path = module.relative_path.as_posix()
        nodes.append({"id": file_id, "kind": "file", "qualified_name": module.module,
                      "parent_id": None, "path": path, "location": _location(module, 1, 0)})
        declaration_ids[id(module)] = file_id
        owner_structural_facts.append({
            "owner_id": file_id, "call_occurrences": _legacy_call_occurrences(module.calls),
            "direct_import_occurrences": {
                "project_local": sum(item.from_lib is False for item in module.imports),
                "non_project": sum(item.from_lib is True for item in module.imports),
            },
        })
        for class_info in module.classes:
            class_id = f"class:{path}:{class_info.line or 1}:{class_info.column or 0}:{class_info.name}"
            nodes.append({"id": class_id, "kind": "class", "class_kind": class_info.kind,
                          "qualified_name": f"{module.module}.{class_info.name}".strip("."),
                          "parent_id": file_id, "path": path, "location": _location(module, class_info.line, class_info.column)})
            edges.append({"id": f"contains:{file_id}->{class_id}", "kind": "contains", "source_id": file_id, "target_id": class_id})
            declaration_ids[id(class_info)] = class_id
            for field in class_info.canonical_fields:
                field_id = f"field:{path}:{field.line or 1}:{field.column or 0}:{class_info.name}.{field.name}"
                nodes.append({"id": field_id, "kind": "field",
                              "qualified_name": f"{module.module}.{class_info.name}.{field.name}".strip("."),
                              "parent_id": class_id, "path": path,
                              "location": _location(module, field.line, field.column)})
                edges.append({"id": f"contains:{class_id}->{field_id}", "kind": "contains",
                              "source_id": class_id, "target_id": field_id})
                declaration_ids[id(field)] = field_id
            for method in class_info.methods:
                method_id = f"method:{path}:{method.line or 1}:{method.column or 0}:{class_info.name}.{method.name}"
                nodes.append({"id": method_id, "kind": "method", "qualified_name": f"{module.module}.{class_info.name}.{method.name}".strip("."),
                              "parent_id": class_id, "path": path, "location": _location(module, method.line, method.column),
                              "complexity_facts": _complexity_facts(module, method.complexity_facts)})
                edges.append({"id": f"contains:{class_id}->{method_id}", "kind": "contains", "source_id": class_id, "target_id": method_id})
                declaration_ids[id(method)] = method_id
                target_ids[("method", id(method))] = method_id
                owner_structural_facts.append({"owner_id": method_id,
                                               "call_occurrences": _legacy_call_occurrences(method.calls)})
            constructor_key = ("constructor", id(class_info))
            if (
                constructor_key in required_constructors
                and not any(method.name == "__init__" for method in class_info.methods)
            ):
                method_id = f"method:{path}:{class_info.line or 1}:{class_info.column or 0}:{class_info.name}.__init__:synthetic"
                nodes.append({"id": method_id, "kind": "method",
                              "qualified_name": f"{module.module}.{class_info.name}.__init__".strip("."),
                              "parent_id": class_id, "path": path,
                              "location": _location(module, class_info.line, class_info.column), "synthetic": True})
                edges.append({"id": f"contains:{class_id}->{method_id}", "kind": "contains",
                              "source_id": class_id, "target_id": method_id})
                target_ids[constructor_key] = method_id
        for function in module.functions:
            function_id = f"function:{path}:{function.line or 1}:{function.column or 0}:{function.name}"
            nodes.append({"id": function_id, "kind": "function", "qualified_name": f"{module.module}.{function.name}".strip("."),
                          "parent_id": file_id, "path": path, "location": _location(module, function.line, function.column),
                          "complexity_facts": _complexity_facts(module, function.complexity_facts)})
            edges.append({"id": f"contains:{file_id}->{function_id}", "kind": "contains", "source_id": file_id, "target_id": function_id})
            declaration_ids[id(function)] = function_id
            target_ids[("function", id(function))] = function_id
            owner_structural_facts.append({"owner_id": function_id,
                                           "call_occurrences": _legacy_call_occurrences(function.calls)})
        legacy_constant_ordinals = {
            id(constant): ordinal
            for ordinal, constant in enumerate(module.constants, 1)
        }
        next_constant_ordinal = len(legacy_constant_ordinals) + 1
        for constant in module.canonical_constants:
            constant_ordinal = legacy_constant_ordinals.get(id(constant))
            if constant_ordinal is None:
                constant_ordinal = next_constant_ordinal
                next_constant_ordinal += 1
            constant_id = (f"constant:{path}:{constant.line or 1}:{constant.column or 0}:"
                           f"{constant.name}:{constant_ordinal}")
            nodes.append({"id": constant_id, "kind": "constant",
                          "qualified_name": f"{module.module}.{constant.name}".strip("."),
                          "parent_id": file_id, "path": path,
                           "location": _location(module, constant.line, constant.column)})
            constant_ids[id(constant)] = constant_id
            edges.append({"id": f"contains:{file_id}->{constant_id}", "kind": "contains",
                          "source_id": file_id, "target_id": constant_id})
        for imported in module.canonical_imports:
            target = effective_files.get(imported.local_module or "")
            resolution = "exact" if target is not None else imported.resolution
            candidate_ids: list[str] = []
            if resolution == "ambiguous":
                # Import conflicts are retained by the internal model, but the
                # public Graph DTO cannot express an ambiguous absolute import.
                # Omitting it is safer than publishing a false unresolved
                # relative reference (or choosing one of its candidates).
                if imported.level == 0:
                    continue
                # Relative unresolved references are part of the DTO contract,
                # but it has no representation for their internal candidates.
                resolution = "unresolved"
            reference_id = (
                f"import:{path}:{imported.statement_line or imported.line or 1}:"
                f"{imported.statement_column or 0}:{imported.line or 1}:"
                f"{imported.column or 0}:{imported.alias_index}"
            )
            import_references.append({
                "id": reference_id, "importer_id": file_id,
                "kind": "from" if imported.module or imported.level else "import",
                "module": imported.module, "name": imported.object_name,
                "alias": imported.asname, "level": imported.level,
                "location": _location(module, imported.line, imported.column),
                "resolution": resolution,
                "target_id": target if resolution == "exact" else None,
                "candidate_ids": candidate_ids,
            })
            if resolution == "exact":
                edges.append({"id": f"imports:{reference_id}", "kind": "imports",
                               "source_id": file_id, "target_id": target,
                                "location": _location(module, imported.line, imported.column)})
    reference_ordinal = 0
    for module in index.modules:
        for fact in module.type_references:
            reference_ordinal += 1
            owner_id = declaration_ids[id(fact.owner)]
            target_id = declaration_ids.get(id(fact.target)) if fact.target is not None else None
            resolution = "exact" if fact.resolution == "exact" and target_id else fact.resolution
            if fact.resolution == "exact" and target_id is None:
                resolution = "unresolved"
            reference = {
                "id": f"type_reference:{module.relative_path.as_posix()}:{fact.line or 1}:{fact.column or 0}:{reference_ordinal}",
                "owner_id": owner_id, "role": fact.role, "expression": fact.expression,
                "location": _location(module, fact.line, fact.column), "resolution": resolution,
                "target_id": target_id if resolution == "exact" else None,
                "candidate_ids": sorted({declaration_ids[id(item)] for item in fact.candidates
                                         if id(item) in declaration_ids}),
            }
            type_references.append(reference)
            if resolution == "exact":
                kind = "inherits" if fact.role == "base" else "field_type"
                edges.append({"id": f"{kind}:{owner_id}->{target_id}:{reference_ordinal}",
                              "kind": kind, "source_id": owner_id, "target_id": target_id})
        accesses = (
            module.field_accesses if parser_semantics_version >= 8
            else [access for access in module.field_accesses if access.access_mode == "read"]
        )
        for ordinal, access in enumerate(accesses, 1):
            source_id = declaration_ids[id(access.method)]
            target_id = declaration_ids[id(access.field)]
            edges.append({"id": f"accesses_field:{source_id}->{target_id}:{access.line or 1}:{access.column or 0}:{ordinal}",
                           "kind": "accesses_field", "source_id": source_id, "target_id": target_id,
                            "access_mode": access.access_mode,
                           "location": _location(module, access.line, access.column)})
    aggregates: Counter[tuple[str, str, str]] = Counter()
    ordinal = 0
    for module in index.modules:
        owners = [(module_files[id(module)], module.canonical_callsites)]
        owners.extend((declaration_ids[id(function)], function.canonical_callsites) for function in module.functions)
        owners.extend(
            (declaration_ids[id(method)], method.canonical_callsites)
            for class_info in module.classes
            for method in class_info.methods
        )
        for caller_id, facts in owners:
            for fact in facts:
                ordinal += 1
                target_id = target_ids.get(fact.target) if fact.target else None
                resolution = "exact" if fact.resolution == "exact" and target_id else fact.resolution
                if fact.resolution == "exact" and target_id is None:
                    resolution = "unresolved"
                callsite = {
                    "id": f"call:{module.relative_path.as_posix()}:{fact.line or 1}:{fact.column or 0}:{ordinal}",
                    "caller_id": caller_id,
                    "expression": fact.expression,
                    "location": _location(module, fact.line, fact.column),
                    "syntactic_depth": fact.syntactic_depth,
                    "resolution": resolution,
                    "target_id": target_id if resolution == "exact" else None,
                    "candidate_ids": [],
                    "awaited": fact.awaited,
                }
                callsites.append(callsite)
                if resolution == "exact":
                    kind = "awaits" if fact.awaited else "calls"
                    aggregates[(caller_id, target_id, kind)] += 1
    for (source_id, target_id, kind), weight in aggregates.items():
        edges.append({"id": f"{kind}:{source_id}->{target_id}", "kind": kind,
                      "source_id": source_id, "target_id": target_id, "weight": weight})

    data_references: list[dict[str, Any]] = []
    if parser_semantics_version >= 9:
        data_references = collect_data_references(index, declaration_ids, constant_ids)
        for reference in data_references:
            if reference["resolution"] == "exact":
                edges.append({"id": f"accesses_data:{reference['id']}", "kind": "accesses_data",
                              "source_id": reference["owner_id"], "target_id": reference["target_id"],
                              "location": reference["location"]})

    diagnostics = [
        {"id": f"shadowed_module:{name}:{shadowed.relative_path.as_posix()}",
         "kind": "shadowed_module", "status": "warning", "module": name,
         "path": shadowed.relative_path.as_posix(), "effective_path": effective.relative_path.as_posix()}
        for name, shadowed, effective in index.shadowed_modules
    ]
    graph: dict[str, Any] = {"schema_version": 1, "parser_semantics_version": parser_semantics_version,
                              "project": {"fingerprint": ""}, "nodes": nodes, "edges": edges,
                              "callsites": callsites, "type_references": type_references,
                              "import_references": import_references,
                              "owner_structural_facts": owner_structural_facts,
                              "diagnostics": diagnostics}
    if parser_semantics_version >= 9:
        graph["data_references"] = data_references
    sort_key = lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # Nodes are emitted in deterministic containment order (file before its
    # declarations).  Sorting their complete JSON used to make newly added
    # optional payloads silently alter this public order.
    for collection in ("edges", "callsites", "type_references", "import_references", "owner_structural_facts", "data_references", "diagnostics"):
        if collection not in graph:
            continue
        graph[collection].sort(key=sort_key)
    graph["project"]["fingerprint"] = graph_fingerprint(graph)
    validate_graph_v1(graph)
    return graph
