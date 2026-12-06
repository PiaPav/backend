import asyncio
import hashlib
import json
import os
import shutil
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jsonschema
import pytest

from benchmarks.config import load_config
from benchmarks.runners import direct_composition
from benchmarks.runners.direct_input import DERIVED_SOURCE_INDEX_NAME
from benchmarks.runners.response_collector import ResponseCollector, ResponseObservation
from benchmarks.runners.run_benchmark import run_benchmark
from benchmarks.runners.run_configuration import resolve_run_configuration
from benchmarks.tests.test_artifacts import PROJECT_FINGERPRINT, _write_opaque_export
from benchmarks.tests.test_direct_run import _Connector, _answer
from core_server.logic import orchestrator
from response_models.models import FunctionCall, ToolCall


ROOT = Path(__file__).resolve().parents[1]
CARD = ROOT / "projects" / "import_cycle"
SERVICE = "package_a/service.py"
REPOSITORY = "package_b/repository.py"


@pytest.fixture(autouse=True)
def discard_orchestrator_logs(monkeypatch):
    # No DB flush, console write, or Mock call history containing raw responses.
    class Sink:
        def __getattr__(self, _):
            return lambda *args, **kwargs: None

        async def flush_async(self):
            pass

    sink = Sink()
    monkeypatch.setattr(orchestrator, "log", sink)
    monkeypatch.setattr(direct_composition, "log", sink)


def _arguments(tmp_path, card, manifest, configuration_id="baseline"):
    config = load_config()
    connector = _Connector(resolve_run_configuration(config, "baseline").analyzer_model)
    runtime = tmp_path / "runtime"
    runs = tmp_path / "runs"
    runtime.mkdir(exist_ok=True)
    runs.mkdir(exist_ok=True)
    return dict(project_dir=card, manifest_path=manifest, project_id="import_cycle", config=config,
                configuration_id=configuration_id, run_id="run-1", tenant_id="tenant", event_id="event",
                repeat=1, staging_directory=tmp_path / "staged", runtime_directory=runtime,
                runs_root=runs, connector=connector, api_key="offline")


@pytest.fixture
def generated(tmp_path):
    card = tmp_path / "import_cycle"
    card.mkdir()
    shutil.copyfile(CARD / "benchmark.yml", card / "benchmark.yml")
    export = tmp_path / "export"
    export.mkdir()
    manifest_path, manifest = _write_opaque_export(export)
    (export / "source" / "module.py").unlink()
    files = {}
    by_name = defaultdict(list)
    for path in sorted((CARD / "project").rglob("*.py")):
        relative = path.relative_to(CARD / "project")
        for root in (export / "source", card / "project"):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        content = path.read_bytes()
        name = relative.as_posix()
        by_name[path.name].append(name)
        files[name] = dict(relative_path=name, name=path.name, module="fixture", encoding="utf-8",
                           classes={}, functions={}, constants={}, size_bytes=len(content),
                           sha256=hashlib.sha256(content).hexdigest())
    index = json.dumps(dict(schema_version=1, project=dict(root="producer", fingerprint=PROJECT_FINGERPRINT,
                            file_count=len(files)), files_by_name=by_name, files=files, symbols={},
                            lookup=dict(classes={}, methods={}, functions={}, constants={}))).encode()
    (export / manifest["source_index"]["path"]).write_bytes(index)
    manifest["source_index"].update(sha256=hashlib.sha256(index).hexdigest(), size_bytes=len(index))
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return _arguments(tmp_path, card, manifest_path)


def _call(name, arguments):
    return ToolCall(id=name, function=FunctionCall(name=name, arguments=json.dumps(arguments)))


def _persisted(path, args, expected_status="passed"):
    assert path == args["runs_root"] / "run-1" / "direct_technical_run.json"
    assert [entry.name for entry in path.parent.iterdir()] == [path.name]
    schema = json.loads((ROOT / "schemas" / "direct_technical_run.schema.json").read_text(encoding="utf-8"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(payload)
    assert payload["status"] == expected_status
    assert payload["project_id"] == "import_cycle"
    assert payload["configuration_id"] == "baseline"
    return payload


def _script(args, *, graph=False, fail=False):
    class Session:
        closed = False
        saw_source = False
        saw_cycle = False

        async def send_start(self, messages, tools):
            for kind, profile in (("GRAPH", "aggregate.overview"), ("METRICS", "metrics.overview")):
                marker = f"==={kind}-CONTEXT:{profile}===\n"
                filename = "graph" if kind == "GRAPH" else "metrics"
                manifest = json.loads(args["manifest_path"].read_text(encoding="utf-8"))
                relative = manifest[f"{filename}_profiles"]["artifacts"][profile]["path"]
                expected = (args["manifest_path"].parent / relative).read_text(encoding="utf-8")
                assert marker + expected in messages[1].content, "wrong baseline start context"
            calls = [_call("GET-CONTENT", {"FILEPATH": SERVICE})]
            if graph:
                calls.append(_call("GET-GRAPH", {"PROFILE-ID": "dependency.files"}))
            if fail:
                raise RuntimeError("offline provider failure")
            return _answer("tool_calls", calls=calls)

        async def send(self, messages):
            source = json.loads(messages[0].content)["result"]
            staged_service = args["staging_directory"] / "source" / SERVICE
            self.saw_source = (source["filepath"] == SERVICE
                               and source["content"] == staged_service.read_text(encoding="utf-8"))
            if graph:
                edges = json.loads(messages[1].content)["result"]["payload"]["edges"]
                pairs = {(edge["source_id"], edge["target_id"]) for edge in edges if edge["kind"] == "imports"}
                a, b = f"file:{SERVICE}", f"file:{REPOSITORY}"
                self.saw_cycle = {(a, b), (b, a)} <= pairs
            return _answer("stop", content="done")

        async def final_send(self, messages):
            return _answer("stop", content='{"issues":[],"strengths":[]}')

        def close(self):
            self.closed = True
            return True

    session = Session()
    args["connector"].session = session
    return session


def test_offline_runner_collects_returns_with_retry(generated, monkeypatch):
    session = _script(generated)
    start = session.send_start

    async def busy(messages, tools):
        answer = _answer("insufficient_system_resource", content="private provider text")
        answer.usage.prompt_tokens = 13
        answer.usage.total_tokens = 13
        return answer

    async def retry():
        return await start(*session.send_start.await_args.args, **session.send_start.await_args.kwargs)

    async def no_wait(delay):
        assert delay == 2

    session.send_start = AsyncMock(side_effect=busy)
    session.retry_send = retry
    monkeypatch.setattr(orchestrator, "asyncio", SimpleNamespace(
        sleep=no_wait, CancelledError=asyncio.CancelledError,
    ))
    collector = ResponseCollector()
    path = asyncio.run(run_benchmark(**generated, collector=collector))
    _persisted(path, generated)
    assert session.saw_source and session.closed
    assert collector.snapshot() == (
        ResponseObservation(1, "send_start", "insufficient_system_resource", 13, 0, 13),
        ResponseObservation(2, "retry_send", "tool_calls", 0, 0, 0),
        ResponseObservation(3, "send", "stop", 0, 0, 0),
        ResponseObservation(4, "final_send", "stop", 0, 0, 0),
    )
    assert "private provider text" not in path.read_text(encoding="utf-8")
    assert "prompt_tokens" not in path.read_text(encoding="utf-8")
    with pytest.raises(ValueError, match="single-use"):
        asyncio.run(run_benchmark(**generated, collector=collector))


@pytest.mark.parametrize("fail", [False, True])
def test_direct_run_persists_and_closes(generated, fail):
    session = _script(generated, fail=fail)
    path = asyncio.run(run_benchmark(**generated))
    assert session.closed and len(generated["connector"].closed) == 1
    assert session.saw_source is not fail
    payload = _persisted(path, generated, "infrastructure_error" if fail else "passed")
    assert payload["project_fingerprint"] == PROJECT_FINGERPRINT
    original = path.read_bytes()
    generated.update(staging_directory=generated["staging_directory"].with_name("second-stage"))
    generated["connector"].connect = AsyncMock(side_effect=AssertionError("unexpected connection"))
    generated["connector"].create_session = AsyncMock(side_effect=AssertionError("unexpected session"))
    with pytest.raises(FileExistsError, match="already exists"):
        asyncio.run(run_benchmark(**generated))
    generated["connector"].connect.assert_not_called()
    generated["connector"].create_session.assert_not_called()
    assert not generated["staging_directory"].exists()
    assert path.read_bytes() == original


@pytest.mark.parametrize(("case", "paths"), [
    ("staging_is_target", "staging directory and direct run target"),
    ("staging_inside_target", "staging directory and direct run target"),
    ("target_inside_staging", "staging directory and direct run target"),
    ("target_is_index", "direct run target and derived source index"),
    ("index_inside_target", "direct run target and derived source index"),
    ("target_inside_index", "direct run target and derived source index"),
    ("staging_is_index", "staging directory and derived source index"),
    ("index_inside_staging", "staging directory and derived source index"),
    ("staging_inside_index", "staging directory and derived source index"),
])
def test_output_path_conflicts_do_not_touch_workspace(generated, tmp_path, case, paths):
    target = generated["runs_root"] / generated["run_id"]
    derived = generated["runtime_directory"] / DERIVED_SOURCE_INDEX_NAME
    overrides = {
        "staging_is_target": dict(staging_directory=target),
        "staging_inside_target": dict(staging_directory=target / "staged"),
        "target_inside_staging": dict(staging_directory=generated["runs_root"]),
        "target_is_index": dict(runtime_directory=generated["runs_root"], run_id=DERIVED_SOURCE_INDEX_NAME),
        "index_inside_target": dict(runtime_directory=target / "runtime"),
        "target_inside_index": dict(runs_root=derived),
        "staging_is_index": dict(staging_directory=derived),
        "index_inside_staging": dict(runtime_directory=generated["staging_directory"]),
        "staging_inside_index": dict(staging_directory=derived / "staged"),
    }
    if case == "target_inside_index":
        derived.mkdir()  # runs_root must already exist for the target check.
    generated.update(overrides[case])
    connector = generated["connector"]
    connector.connect = AsyncMock(side_effect=AssertionError("unexpected connection"))
    connector.create_session = AsyncMock(side_effect=AssertionError("unexpected session"))
    before = set(tmp_path.rglob("*"))
    with pytest.raises(ValueError, match=f"benchmark output paths overlap: {paths}"):
        asyncio.run(run_benchmark(**generated))
    assert set(tmp_path.rglob("*")) == before
    connector.connect.assert_not_called()
    connector.create_session.assert_not_called()


@pytest.mark.parametrize(("case", "message"), [
    ("id", "project_id does not match"),
    ("extra", "source paths do not match"),
    ("missing", "source paths do not match"),
    ("bytes", "source bytes do not match"),
    ("manifest", "invalid producer artifact manifest"),
    ("configuration", "invalid or unknown benchmark configuration"),
    ("context", "lacks required profiles"),
])
def test_preflight_has_no_session_or_envelope(generated, case, message):
    manifest = generated["manifest_path"]
    source = manifest.parent / "source"
    if case == "id":
        generated["project_id"] = "other"
    elif case == "extra":
        (source / "extra.py").touch()
    elif case == "missing":
        (source / SERVICE).unlink()
    elif case == "bytes":
        path = source / SERVICE
        path.write_bytes(b"!" + path.read_bytes()[1:])  # Same length, different bytes.
    elif case == "manifest":
        manifest.write_text('{"invalid":"not-for-diagnostics"}', encoding="utf-8")
    elif case == "configuration":
        generated["configuration_id"] = "not-a-configuration"
    elif case == "context":
        generated["configuration_id"] = "context-compact"
    connector = generated["connector"]
    connector.connect = AsyncMock()
    connector.create_session = AsyncMock()
    with pytest.raises(ValueError, match=message) as error:
        asyncio.run(run_benchmark(**generated))
    assert "not-for-diagnostics" not in str(error.value)
    connector.connect.assert_not_called()
    connector.create_session.assert_not_called()
    assert not list(generated["runs_root"].iterdir())
    assert not list(generated["runtime_directory"].iterdir())


def test_local_import_cycle_export_acceptance(tmp_path):
    if os.environ.get("BENCHMARK_ACCEPT_LOCAL_EXPORT") != "1":
        pytest.skip("set BENCHMARK_ACCEPT_LOCAL_EXPORT=1 to test the local producer export")
    manifest = ROOT / "producer_exports" / "import_cycle" / "manifest.json"
    if not manifest.exists() and not manifest.is_symlink():
        pytest.skip("local import_cycle manifest is absent")

    args = _arguments(tmp_path, CARD, manifest)
    session = _script(args, graph=True)
    path = asyncio.run(run_benchmark(**args))
    assert session.closed and len(args["connector"].closed) == 1
    payload = _persisted(path, args)
    assert session.saw_cycle
    assert session.saw_source
    assert payload["effective_configuration"]["context"] == {
        "graph_profile_id": "aggregate.overview", "metrics_profile_id": "metrics.overview",
    }
    derived = json.loads((args["runtime_directory"] / DERIVED_SOURCE_INDEX_NAME).read_text(encoding="utf-8"))
    assert Path(derived["project"]["root"]) == (args["staging_directory"] / "source").resolve()
