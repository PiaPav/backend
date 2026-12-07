import asyncio
import hashlib
import json
import os

import jsonschema
import pytest

from benchmarks import package_stage2_export as packager
from benchmarks.package_stage2_export import SCENARIOS, SUMMARIES, _adapt_index, _json, _profile, package_stage2_export
from benchmarks.project import load_project
from benchmarks.runners.run_benchmark import run_benchmark
from benchmarks.runners.run_configuration import resolve_run_configuration
from benchmarks.runtime_telemetry import RuntimeTelemetry
from benchmarks.tests.test_run_benchmark import ROOT, _answer, _arguments, _call, discard_orchestrator_logs


@pytest.mark.parametrize("data", [b'{"a":1,"a":2}', b'{"a":{"b":1,"b":2}}', b'{"a":NaN}'])
def test_strict_json(data):
    with pytest.raises(ValueError):
        _json(data)


@pytest.mark.parametrize("damage", [None, "extra", "missing", "wrong-key", "duplicate"])
def test_adapt_qualified_lookup(damage):
    symbol = dict(kind="function", name="f", qualified_name="f", file="x.py", source_id="id")
    functions = {"x.py::f": ["id"]}
    if damage == "extra":
        functions["other.py::f"] = ["id"]
    elif damage == "missing":
        functions.clear()
    elif damage == "wrong-key":
        functions = {"f": ["id"]}
    elif damage == "duplicate":
        functions["x.py::f"].append("id")
    raw = dict(symbols={"id": symbol}, lookup=dict(classes={}, constants={}, methods={}, functions=functions))
    if damage:
        with pytest.raises(ValueError, match="qualified lookup"):
            _adapt_index(raw)
    else:
        assert _adapt_index(raw)["lookup"]["functions"] == {"f": ["id"]}
        assert symbol == dict(kind="function", name="f", qualified_name="f", file="x.py",
                              source_id="id", methods={}, fields={})


def _seal(raw, family):
    field = f"{family}_fingerprint"
    raw.pop(field, None)
    raw[field] = hashlib.sha256(json.dumps(
        raw, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode()).hexdigest()


@pytest.mark.parametrize("field,value", [("id", "aggregate.overview"), ("version", 1), ("version", True)])
def test_summary_profile_label(field, value):
    raw = dict(summary_schema_version=1, artifact_kind="graph_summary", payload={"wire_format": 2},
               profile=dict(id="aggregate.packages", version=2),
               source=dict(graph_schema_version=1, parser_semantics_version=7, graph_fingerprint="a" * 64))
    _seal(raw, "summary")
    assert _profile(raw, "graph", "aggregate.packages", 2) == "a" * 64
    raw["profile"][field] = value
    with pytest.raises(ValueError):
        _profile(raw, "graph", "aggregate.packages", 2)


def _raw_index(tmp_path, damage=None):
    raw = tmp_path / "raw"
    raw.mkdir()
    card = ROOT / "projects" / "clean_project"
    files = {}
    for path in sorted((card / "project").glob("*.py")):
        data = path.read_bytes()
        if damage == "crlf" and not files:
            data = data.replace(b"\r\n", b"\n") if b"\r\n" in data else data.replace(b"\n", b"\r\n")
        files[path.name] = dict(relative_path=path.name, name=path.name, module=path.stem, encoding="utf-8",
                                classes={}, functions={}, constants={}, size_bytes=len(data),
                                sha256=hashlib.sha256(data).hexdigest())
    if damage == "paths":
        files.pop(next(iter(files)))
    index = dict(schema_version=1, files=files, files_by_name={key: [key] for key in files}, symbols={},
                 lookup=dict(classes={}, methods={}, constants={}, functions={}),
                 project=dict(root="not-a-local-source", file_count=len(files), fingerprint="a" * 64))
    (raw / "source_index.json").write_bytes(json.dumps(index).encode())
    return raw, card, files


@pytest.mark.parametrize("damage,message", [("paths", "path set"), ("crlf", "does not match"),
                                            ("exists", "already exists"), ("nested", "must be separate")])
def test_reject_bad_inputs_before_publication(tmp_path, damage, message):
    raw, card, _ = _raw_index(tmp_path, damage)
    output = (raw if damage == "nested" else tmp_path) / "out"
    if damage == "exists":
        output.mkdir()
        (output / "marker").touch()
    error = FileExistsError if damage == "exists" else ValueError
    with pytest.raises(error, match=message):
        package_stage2_export(raw, card, output)
    if damage == "exists":
        assert {p.name for p in output.iterdir()} == {"marker"}
    else:
        assert not output.exists()


@pytest.fixture
def raw_bundle(tmp_path):
    raw, card, files = _raw_index(tmp_path)
    graph_fp = "b" * 64
    profiles = {}
    required = {"canonical.full", "metrics.full", "dependency.files", "calls.topology", "metrics.objects"}
    required.update(profile for pair in SCENARIOS.values() for profile in pair)
    for profile in required:
        kind = "metrics" if profile.startswith("metrics.") else "graph"
        version = 2 if profile == "aggregate.packages" else 1
        source = dict(graph_schema_version=1, graph_fingerprint=graph_fp)
        if kind == "metrics":
            source.update(metrics_schema_version=1, metrics_semantics_version=4)
        else:
            source.update(parser_semantics_version=7)
        if profile == "canonical.full":
            data = dict(schema_version=1, parser_semantics_version=7, project=dict(fingerprint=graph_fp),
                        nodes=[dict(kind="file", path=name) for name in files], edges=[], callsites=[])
        elif profile == "metrics.full":
            data = dict(schema_version=1, metrics_semantics_version=4, input=source, metrics={})
        else:
            family = "summary" if profile in SUMMARIES else "view"
            data = {f"{family}_schema_version": 1, "artifact_kind": f"{kind}_{family}",
                    "source": source, "profile": dict(id=profile, version=version),
                    "payload": {"wire_format": 2} if version == 2 else {}}
            _seal(data, family)
        path = raw / f"{kind}__{profile.replace('.', '_')}__v{version}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        profiles[profile] = path
    return raw, card, tmp_path / "out", profiles


@pytest.mark.parametrize("profile,field", [("aggregate.packages", "summary_fingerprint"),
                                            ("dependency.files", "view_fingerprint"),
                                            ("metrics.overview", "view_fingerprint")])
@pytest.mark.parametrize("damage", ["missing", "malformed", "stale"])
def test_require_matching_envelope_fingerprint(raw_bundle, profile, field, damage):
    raw, card, output, profiles = raw_bundle
    path = profiles[profile]
    data = _json(path.read_bytes())
    if damage == "missing":
        del data[field]
    elif damage == "malformed":
        data[field] = "not a digest"
    else:
        data["payload"]["changed"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match=field):
        package_stage2_export(raw, card, output)
    assert not output.exists()


@pytest.mark.parametrize("wire_format", [None, 1, "2", True])
def test_reject_wrong_packages_wire_format(raw_bundle, wire_format):
    raw, card, output, profiles = raw_bundle
    path = profiles["aggregate.packages"]
    data = _json(path.read_bytes())
    if wire_format is None:
        del data["payload"]["wire_format"]
    else:
        data["payload"]["wire_format"] = wire_format
    _seal(data, "summary")
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="wire_format"):
        package_stage2_export(raw, card, output)
    assert not output.exists()


@pytest.mark.parametrize("damage", ["missing", "foreign", "alias", "duplicate"])
def test_reject_canonical_file_node_path_mismatch(raw_bundle, damage):
    raw, card, output, profiles = raw_bundle
    path = profiles["canonical.full"]
    data = _json(path.read_bytes())
    nodes = data["nodes"]
    if damage == "missing":
        nodes.pop()
    elif damage == "foreign":
        nodes[0]["path"] = "foreign.py"
    elif damage == "alias":
        nodes[0]["path"] = "./" + nodes[0]["path"]
    else:
        nodes.append(nodes[0].copy())
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="canonical file node path"):
        package_stage2_export(raw, card, output)
    assert not output.exists()


def test_late_validation_failure_never_publishes(raw_bundle, monkeypatch):
    raw, card, output, _ = raw_bundle
    validate = packager.validate_required_profiles
    checked = []

    def reject_last(configuration, bundle):
        assert not output.exists()
        validate(configuration, bundle)
        checked.append(configuration)
        if len(checked) == len(SCENARIOS):
            raise ValueError("late validation failure")

    monkeypatch.setattr(packager, "validate_required_profiles", reject_last)
    with pytest.raises(ValueError, match="late validation failure"):
        package_stage2_export(raw, card, output)
    assert len(checked) == len(SCENARIOS)
    assert set(output.parent.iterdir()) == {raw}


@pytest.mark.parametrize("conflict", [False, True])
def test_publish_validated_sibling_without_replacing(raw_bundle, monkeypatch, conflict):
    raw, card, output, _ = raw_bundle
    publish = packager._rename_directory_no_replace
    attempts = []

    def observe(temporary, target):
        attempts.append(temporary)
        assert target == output and not target.exists()
        assert temporary != output and temporary.parent == output.parent
        manifest = _json((temporary / "manifest.json").read_bytes())
        descriptor = manifest["graph_profiles"]["artifacts"]["aggregate.packages"]
        assert descriptor["schema_version"] == 1
        assert _json((temporary / descriptor["path"]).read_bytes())["payload"]["wire_format"] == 2
        if conflict:
            target.mkdir()  # An empty competing directory must not be replaced either.
        publish(temporary, target)

    monkeypatch.setattr(packager, "_rename_directory_no_replace", observe)
    if conflict:
        with pytest.raises(FileExistsError):
            package_stage2_export(raw, card, output)
        assert output.is_dir() and not list(output.iterdir())
    else:
        assert package_stage2_export(raw, card, output) == output / "manifest.json"
        assert (output / "manifest.json").is_file()
    assert len(attempts) == 1 and not attempts[0].exists()
    assert set(output.parent.iterdir()) == {raw, output}


SOURCES = {
    "complex_function": {"checkout.py": ("def prepare_checkout(", "for ", "if ")},
    "coupled_class": {"operations.py": ("class OperationsDesk", "OrderStore", "ReceiptLog", "DoorPanel", "ShiftLog")},
    "layer_violation": {"infrastructure.py": ("from application import receipt_line",)},
    "mixed_project": {"defaults.py": ("tags: list[str] = []", "tags.append(tag)", "return tags"),
                      "quantities.py": ("return int(", "except ValueError:", "return 0"),
                      "catalog.py": ("seen = []", "if code not in seen:", "seen.append(code)")},
    "clean_project": {"report.py": ("def render_timesheet(", "format_duration(", "total_minutes(")},
}
GRAPH_EVIDENCE = {"layer_violation": "dependency.files", "clean_project": "calls.topology",
                  "coupled_class": "calls.detailed"}
DESK_CALLS = {
    "method:operations.py:13:4:OperationsDesk.close_order": (
        "self.orders.save(order_id, total)", "self.orders.total(order_id)",
        "self.receipts.record(order_id, self.orders.total(order_id))",
    ),
    "method:operations.py:17:4:OperationsDesk.open_site": ("self.doors.unlock()", "self.shifts.record('open')"),
    "method:operations.py:23:4:OperationsDesk.close_site": ("self.doors.lock()", "self.shifts.record('close')"),
}


def _anchors(project, returned, manifest_path, manifest):
    def metrics(profile):
        entry = manifest["metrics_profiles"]["artifacts"][profile]
        return _json((manifest_path.parent / entry["path"]).read_bytes())

    if project == "complex_function":
        rows = metrics("metrics.full")["metrics"]["code_quality"]["high_complexity_callables"]
        assert any(row["node"].endswith(":prepare_checkout") and row["cyclomatic"] == 12 for row in rows)
    elif project == "coupled_class":
        rows = metrics("metrics.objects")["payload"]["metrics"]["object_oriented"]["classes"]
        row, = [row for row in rows if row["class"] == "operations.OperationsDesk"]
        assert (row["wmc"], row["rfc"]) == (6, 4)
        detailed = returned[-1]
        assert detailed["profile"]["id"] == "calls.detailed"
        sites = [site for site in detailed["payload"]["callsites"]
                 if site["caller_id"].startswith("method:operations.py:")]
        assert len(sites) == 7
        assert {(site["caller_id"], site["expression"], site["resolution"]) for site in sites} == {
            (owner, expression, "dynamic") for owner, expressions in DESK_CALLS.items() for expression in expressions
        }
    elif project == "layer_violation":
        edges = returned[-1]["payload"]["edges"]
        pairs = {(e["source_id"], e["target_id"]) for e in edges if e["kind"] == "imports"}
        assert ("file:infrastructure.py", "file:application.py") in pairs
        assert ("file:application.py", "file:infrastructure.py") not in pairs
    elif project == "clean_project":
        payload = returned[-1]["payload"]
        calls = {(e["source_id"], e["target_id"]) for e in payload["edges"] if e["kind"] == "calls"}
        assert calls == {("function:report.py:5:0:render_timesheet", target) for target in (
            "function:duration.py:1:0:format_duration", "function:totals.py:1:0:total_minutes")}
        assert payload["callsite_counts"]["exact"]["non_awaited"] == 2


@pytest.mark.skipif(os.environ.get("BENCHMARK_ACCEPT_STAGE2_EXPORTS") != "1",
                    reason="set BENCHMARK_ACCEPT_STAGE2_EXPORTS=1 for local exports")
@pytest.mark.parametrize("project", SOURCES)
@pytest.mark.parametrize("configuration", SCENARIOS)
def test_stage2_export_acceptance(tmp_path, project, configuration):
    raw = ROOT / "producer_exports" / project
    card = ROOT / "projects" / project
    manifest_path = package_stage2_export(raw, card / "benchmark.yml", tmp_path / "bundle")
    manifest = _json(manifest_path.read_bytes())
    args = _arguments(tmp_path, card, manifest_path, configuration)
    args["project_id"] = project
    resolved = resolve_run_configuration(args["config"], configuration)
    profiles = SCENARIOS[configuration]
    seen = []

    def section(key, value):
        return f"\n==={key}===\n{value}\n==={key}===\n"

    class Session:
        async def send_start(self, messages, tools):
            groups = [manifest[f"{kind}_profiles"]["artifacts"] for kind in ("graph", "metrics")]
            expected = section("TOOL-BUDGET", resolved.limits.max_tool_calls)
            for kind, group in zip(("GRAPH", "METRICS"), groups, strict=True):
                expected += section(f"{kind}-PROFILES", "\n".join(sorted(group)))
            for kind, group, profile in zip(("GRAPH", "METRICS"), groups, profiles, strict=True):
                for entry in group.values():
                    assert (manifest_path.parent / entry["path"]).read_bytes() == (raw / entry["path"]).read_bytes()
                expected += section(f"{kind}-CONTEXT:{profile}", (raw / group[profile]["path"]).read_text(encoding="utf-8"))
            assert [message.content for message in messages] == [resolved.prompt_path.read_bytes().decode(), expected]
            calls = [_call("GET-CONTENT", {"FILEPATH": name}, call_id=f"source-{number}")
                     for number, name in enumerate(SOURCES[project])]
            if project in GRAPH_EVIDENCE:
                calls.append(_call("GET-GRAPH", {"PROFILE-ID": GRAPH_EVIDENCE[project]}))
            return _answer("tool_calls", calls=calls)

        async def send(self, messages):
            returned = [json.loads(message.content)["result"] for message in messages]
            for (name, fragments), result in zip(SOURCES[project].items(), returned):
                assert result["filepath"] == name
                assert result["content"] == (card / "project" / name).read_text(encoding="utf-8")
                assert all(fragment in result["content"] for fragment in fragments)
            _anchors(project, returned, manifest_path, manifest)
            seen.append("evidence")
            return _answer("stop", content="done")

        async def final_send(self, messages):
            return _answer("stop", content='{"issues":[],"strengths":[]}')

        def close(self):
            seen.append("closed")
            return True

    args["connector"].session = Session()
    path = asyncio.run(run_benchmark(**args))
    assert seen == ["evidence", "closed"]
    report = {}
    for name in ("direct_technical_run", "run_result"):
        report[name] = _json(path.with_name(f"{name}.json").read_bytes())
        schema = _json((ROOT / "schemas" / f"{name}.schema.json").read_bytes())
        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(report[name])
        assert report[name]["project_id"] == project
        assert report[name]["configuration_id"] == configuration
    RuntimeTelemetry.model_validate(_json(path.with_name("runtime_telemetry.json").read_bytes()))
    assert report["direct_technical_run"]["status"] == "passed"
    assert report["run_result"]["technical_result"]["status"] == "passed"
    if project == "clean_project":
        assert not load_project(card).expected_findings
        assert report["run_result"]["llm_analysis"]["issues"] == []
