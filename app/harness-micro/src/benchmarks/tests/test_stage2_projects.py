"""Offline corpus and evidence checks; never import the fixture modules."""

import ast
from pathlib import Path

from benchmarks.config import load_config
from benchmarks.project import load_project
from benchmarks.runners.run_configuration import resolve_run_configuration


PROJECTS = Path(__file__).resolve().parents[1] / "projects"
FINDINGS = {
    "import_cycle": ("ISSUE-001",),
    "complex_function": ("ISSUE-001",),
    "coupled_class": ("ISSUE-001",),
    "layer_violation": ("ISSUE-001",),
    "mixed_project": ("ISSUE-001", "ISSUE-002", "ISSUE-003"),
    "clean_project": (),
}


def _module(project, name):
    path = PROJECTS / project / "project" / f"{name}.py"
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _definition(scope, name):
    return next(node for node in scope.body if isinstance(node, (ast.ClassDef, ast.FunctionDef))
                and node.name == name)


def _imports(module):
    return {node.module for node in module.body if isinstance(node, ast.ImportFrom) and node.level == 0}


def test_stage2_corpus_composition():
    assert {path.name for path in PROJECTS.iterdir() if path.is_dir()} == FINDINGS.keys()
    for project, ids in FINDINGS.items():
        card = PROJECTS / project
        oracle = load_project(card)
        assert tuple(finding.id for finding in oracle.expected_findings) == ids
        assert len([p for p in (card / "project").rglob("*.py") if p.stem != "__init__"]) >= 2


def test_exact_configuration_coverage_ids():
    config = load_config()
    ids = {"baseline", *(variant.id for variant in config.variants.variants)}
    assert ids == {
        "baseline", "budget-2", "budget-4", "tools-targeted", "tools-without-source",
        "tools-without-relations", "context-compact", "context-architecture",
    }
    # Coverage here is data reachability, not discovery within a budget.
    # Even without targeted relation tools, GET-GRAPH can return import edges.
    expected_without_source = {project: () for project in FINDINGS}
    expected_without_source["import_cycle"] = ("ISSUE-001",)
    oracles = {project: load_project(PROJECTS / project) for project in FINDINGS}
    for configuration_id in ids:
        resolved = resolve_run_configuration(config, configuration_id)
        tools = set(resolved.tools)
        source = bool(tools & {"GET-CONTENT", "GET-CODE-RANGE"})
        graph = bool(tools & {"GET-GRAPH", "GET-GRAPH-REFERENCES", "GET-GRAPH-SUBGRAPH"})
        metrics = bool(tools & {"GET-METRICS", "GET-METRICS-ITEM"})
        actual = {
            project: tuple(f.id for f in oracle.expected_findings
                           if (not f.required_data.graph or graph)
                           and (not f.required_data.metrics or metrics)
                           and (f.required_data.source is not True or source))
            for project, oracle in oracles.items()
        }
        assert actual == (expected_without_source if configuration_id == "tools-without-source" else FINDINGS)


def test_import_cycle_has_both_source_edges():
    for module, target, sibling in (
        ("package_a/service", "package_b", "repository"),
        ("package_b/repository", "package_a", "service"),
    ):
        tree = _module("import_cycle", module)
        assert any(isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == target
                   and any(alias.name == sibling for alias in node.names) for node in tree.body)


def test_checkout_has_nested_decisions_and_distinct_responsibilities():
    checkout = _definition(_module("complex_function", "checkout"), "prepare_checkout")
    loop = next(node for node in checkout.body if isinstance(node, ast.For))
    quantity = next(node for node in loop.body if isinstance(node, ast.If))
    availability = next(node for node in quantity.body if isinstance(node, ast.If))
    member = next(node for node in availability.body if isinstance(node, ast.If))
    assert any(isinstance(node, ast.If) for node in member.body)
    assert {node.func.id for node in ast.walk(loop)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)} >= {"line_total"}
    assert any(isinstance(node, ast.Attribute) and ast.unparse(node) == "messages.append"
               for node in ast.walk(quantity))
    shipping = next(node for node in checkout.body if isinstance(node, ast.If))
    assert "pickup" in {node.id for node in ast.walk(shipping.test) if isinstance(node, ast.Name)}
    assert any(isinstance(node, ast.Name) and node.id == "shipping" and isinstance(node.ctx, ast.Store)
               for node in ast.walk(shipping))


def test_operations_desk_calls_unrelated_services_on_disjoint_fields():
    module = _module("coupled_class", "operations")
    assert _imports(module) == {"facilities", "orders"}
    desk = _definition(module, "OperationsDesk")
    constructor = _definition(desk, "__init__")
    assert {ast.unparse(arg.annotation) for arg in constructor.args.args if arg.annotation} == {
        "OrderStore", "ReceiptLog", "DoorPanel", "ShiftLog",
    }
    calls = {
        "close_order": {"self.orders.save", "self.orders.total", "self.receipts.record"},
        "open_site": {"self.doors.unlock", "self.shifts.record"},
        "close_site": {"self.doors.lock", "self.shifts.record"},
    }
    fields = {}
    for name, expected in calls.items():
        method = _definition(desk, name)
        assert {ast.unparse(node.func) for node in ast.walk(method) if isinstance(node, ast.Call)} == expected
        fields[name] = {node.attr for node in ast.walk(method) if isinstance(node, ast.Attribute)
                        and isinstance(node.value, ast.Name) and node.value.id == "self"}
        if name != "close_order":
            assert any(isinstance(node, ast.If) for node in method.body)
    assert fields["close_order"] == {"orders", "receipts"}
    assert fields["open_site"] == fields["close_site"] == {"doors", "shifts"}


def test_layer_rule_and_import_direction_are_in_the_source():
    infrastructure = _module("layer_violation", "infrastructure")
    assert "must not import application" in (ast.get_docstring(infrastructure) or "")
    assert _imports(infrastructure) == {"application"}
    assert _imports(_module("layer_violation", "application")) == {"domain"}
    assert not _imports(_module("layer_violation", "domain"))


def test_mixed_project_contains_three_distinct_source_patterns():
    tag = _definition(_module("mixed_project", "defaults"), "add_tag")
    (default,) = tag.args.defaults
    assert isinstance(default, ast.List) and not default.elts
    assert [ast.unparse(node) for node in tag.body[1:]] == ["tags.append(tag)", "return tags"]

    parse = _definition(_module("mixed_project", "quantities"), "parse_quantity")
    attempt = next(node for node in parse.body if isinstance(node, ast.Try))
    (handler,) = attempt.handlers
    assert [ast.unparse(node) for node in attempt.body] == ["return int(raw)"]
    assert ast.unparse(handler.type) == "ValueError"
    assert [ast.unparse(node) for node in handler.body] == ["return 0"]

    dedup = _definition(_module("mixed_project", "catalog"), "unique_codes")
    init, loop, result = dedup.body[1:]
    assert ast.unparse(init) == "seen = []"
    assert isinstance(loop, ast.For) and ast.unparse(loop.iter) == "codes" and ast.unparse(loop.target) == "code"
    (condition,) = loop.body
    assert isinstance(condition, ast.If) and ast.unparse(condition.test) == "code not in seen"
    assert [ast.unparse(node) for node in condition.body] == ["seen.append(code)"]
    assert ast.unparse(result) == "return seen"


def test_mixed_and_clean_keep_small_reporting_components():
    for project, report_fn, helpers in (
        ("mixed_project", "render_inventory", {"catalog": "unique_codes", "labels": "format_label"}),
        ("clean_project", "render_timesheet", {"duration": "format_duration", "totals": "total_minutes"}),
    ):
        report = _module(project, "report")
        assert _imports(report) == helpers.keys()
        render = _definition(report, report_fn)
        (result,) = render.body
        assert isinstance(result, ast.Return)
        assert {node.func.id for node in ast.walk(result)
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)} == set(helpers.values())
    for module, name in (("totals", "total_minutes"), ("duration", "format_duration")):
        helper = _module("clean_project", module)
        assert not _imports(helper)
        function = _definition(helper, name)
        assert not function.args.defaults
        assert not any(isinstance(node, (ast.If, ast.For, ast.While, ast.Try)) for node in ast.walk(function))
