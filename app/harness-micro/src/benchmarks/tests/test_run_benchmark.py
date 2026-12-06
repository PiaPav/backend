import asyncio
import hashlib
import io
import json
import os
import shutil
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import jsonschema
import pytest

from benchmarks.config import load_config
from benchmarks import run_store
from benchmarks.runners import direct_composition
from benchmarks.runners.analyzer_connector import AnalyzerConnector
from benchmarks.runners.direct_input import DERIVED_SOURCE_INDEX_NAME
from benchmarks.runners.response_collector import ResponseCollector, ResponseObservation
from benchmarks.runners.run_benchmark import run_benchmark
from benchmarks.runners.run_configuration import resolve_run_configuration
from benchmarks.runtime_telemetry import IDENTITY, TRACE_LIMIT, RuntimeRecorder, RuntimeTelemetry, _usage
from benchmarks.tests.test_artifacts import PROJECT_FINGERPRINT, _write_opaque_export
from benchmarks.tests.test_direct_run import _Connector, _answer
from core_server.logic import orchestrator
from response_models.models import FunctionCall, ToolCall
from utils.logger.custom_logger import CustomLogger


ROOT = Path(__file__).resolve().parents[1]
CARD = ROOT / "projects" / "import_cycle"
SERVICE = "package_a/service.py"
REPOSITORY = "package_b/repository.py"


@pytest.fixture(autouse=True)
def discard_orchestrator_logs(monkeypatch):
    # Exercise the real scoped sinks without a DB or terminal write.
    logger = CustomLogger(f"benchmark-run-test-{uuid4()}", stream=io.StringIO())
    db_records = []
    monkeypatch.setattr(logger._db_handler, "emit", db_records.append)
    monkeypatch.setattr(orchestrator, "log", logger)

    class Sink:
        def __getattr__(self, _):
            return lambda *args, **kwargs: None

        async def flush_async(self):
            pass

    sink = Sink()
    monkeypatch.setattr(direct_composition, "log", sink)
    yield
    assert db_records == []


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


def _call(name, arguments, *, call_id=None):
    return ToolCall(id=call_id or name, function=FunctionCall(name=name, arguments=json.dumps(arguments)))


@pytest.mark.parametrize("field,value", [("_temperature", -1), ("_max_retries", -1)])
def test_managed_configuration_mismatch_is_preflight(generated, monkeypatch, field, value):
    resolved = resolve_run_configuration(generated["config"], generated["configuration_id"])
    connector = AnalyzerConnector(resolved)
    monkeypatch.setattr(connector, field, value)
    connect = AsyncMock()
    monkeypatch.setattr(connector, "connect", connect)
    with pytest.raises(ValueError, match="Managed analyzer settings"):
        asyncio.run(run_benchmark(**dict(generated, connector=connector)))
    connect.assert_not_called()
    assert list(generated["runs_root"].iterdir()) == []


def test_managed_configuration_drift_during_startup_blocks_publication(generated, monkeypatch):
    resolved = resolve_run_configuration(generated["config"], generated["configuration_id"])
    connector = AnalyzerConnector(resolved)

    async def connect(*_):
        connector._max_retries += 1
        raise RuntimeError("startup error")

    monkeypatch.setattr(connector, "connect", connect)
    with pytest.raises(ValueError, match="Managed analyzer settings"):
        asyncio.run(run_benchmark(**dict(generated, connector=connector)))
    assert list(generated["runs_root"].iterdir()) == []


def _persisted(path, args, expected_status="passed"):
    assert path == args["runs_root"] / "run-1" / "direct_technical_run.json"
    assert {entry.name for entry in path.parent.iterdir()} == {path.name, "runtime_telemetry.json", "run_result.json"}
    schema = json.loads((ROOT / "schemas" / "direct_technical_run.schema.json").read_text(encoding="utf-8"))
    payload = json.loads(path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(payload)
    assert payload["status"] == expected_status
    assert payload["project_id"] == "import_cycle"
    assert payload["configuration_id"] == args["configuration_id"]
    trace = _telemetry(path)
    RuntimeTelemetry.model_validate(trace)
    assert {key: trace[key] for key in IDENTITY} == {key: payload[key] for key in IDENTITY}
    result = json.loads(path.with_name("run_result.json").read_bytes())
    schema = json.loads((ROOT / "schemas" / "run_result.schema.json").read_bytes())
    jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(result)
    assert result["configuration_id"] == args["configuration_id"]
    assert result["technical_result"] == {key: payload[key] for key in ("status", "checks", "error")}
    assert result["llm_analysis"] == payload["llm_analysis"]
    assert (result["deterministic_evaluation"] is not None) == (expected_status == "passed")
    assert result["judge_config"]["model"] == args["config"].judge.model
    assert result["judge_evaluations"] == []
    return payload


def _telemetry(path):
    return json.loads(path.with_name("runtime_telemetry.json").read_text(encoding="utf-8"))


def _script(args, *, graph=False, fail=False, start_profiles=("aggregate.overview", "metrics.overview")):
    class Session:
        closed = False
        saw_source = False
        saw_cycle = False

        async def send_start(self, messages, tools):
            manifest_path = args["manifest_path"]
            manifest = json.loads(manifest_path.read_bytes())
            resolved = resolve_run_configuration(args["config"], args["configuration_id"])

            def section(key, value):
                return f"\n==={key}===\n{value}\n==={key}===\n"

            graph_artifacts = manifest["graph_profiles"]["artifacts"]
            metrics_artifacts = manifest["metrics_profiles"]["artifacts"]
            expected = section("TOOL-BUDGET", resolved.limits.max_tool_calls)
            expected += section("GRAPH-PROFILES", "\n".join(sorted(graph_artifacts)))
            expected += section("METRICS-PROFILES", "\n".join(sorted(metrics_artifacts)))
            for kind, profile, artifacts in zip(("GRAPH", "METRICS"), start_profiles,
                                                (graph_artifacts, metrics_artifacts), strict=True):
                content = (manifest_path.parent / artifacts[profile]["path"]).read_text(encoding="utf-8")
                expected += section(f"{kind}-CONTEXT:{profile}", content)
            assert [message.content for message in messages] == [
                resolved.prompt_path.read_bytes().decode("utf-8"), expected,
            ]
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
        answer.model = "private-model"
        answer.id = "private-response-id"
        answer.usage.prompt_cache_hit_tokens = 0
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
    trace = _telemetry(path)
    assert [row["stage"] for row in trace["operations"]] == [
        "connect", "create", "send_start", "retry_send", "send", "final_send", "close",
    ]
    assert all(row["outcome"] == "returned" and row["duration_ns"] >= 0 for row in trace["operations"])
    response = trace["operations"][2]["response"]
    assert response["finish_reason"] == "insufficient_system_resource"
    assert response["usage"]["prompt_cache_hit_tokens"] == 0
    assert response["usage"]["prompt_cache_miss_tokens"] is None
    assert response["model_marker"] == "other"
    assert response["response_id_sha256"] == hashlib.sha256(b"private-response-id").hexdigest()
    assert (trace["session_retry_calls"], trace["iterations"], trace["tool_calls_used"]) == (1, 2, 1)
    assert json.loads(path.with_name("run_result.json").read_bytes())["analyzer_provider"]["provider_retries"] is None
    assert trace["finalization_reason"] == "model_stop"
    assert trace["tools"][0]["name"] == "GET-CONTENT"
    assert trace["tools"][0]["status"] == "success"
    serialized = json.dumps(trace)
    assert all(marker not in serialized for marker in ("private provider text", "private-model", "private-response-id", SERVICE, "FILEPATH"))
    with pytest.raises(ValueError, match="single-use"):
        asyncio.run(run_benchmark(**generated, collector=collector))


def test_managed_http_retry_is_published_separately_from_session_retries(generated):
    resolved = resolve_run_configuration(generated["config"], generated["configuration_id"])
    bodies = []
    answers = iter((
        _answer("tool_calls", calls=[_call("GET-CONTENT", {"FILEPATH": SERVICE})]),
        _answer("stop", content="done"),
        _answer("stop", content='{"issues":[],"strengths":[]}'),
    ))

    def handle(request):
        assert request.headers["Authorization"] == "Bearer offline"
        bodies.append(request.content)
        if len(bodies) == 1:
            return httpx.Response(503)
        return httpx.Response(200, json=next(answers).model_dump(mode="json"))

    async def exercise():
        async with AnalyzerConnector(resolved, transport=httpx.MockTransport(handle)) as connector:
            return await run_benchmark(**(generated | {"connector": connector}))

    path = asyncio.run(exercise())
    _persisted(path, generated)
    assert len(bodies) == 4 and bodies[0] == bodies[1]
    assert _telemetry(path)["session_retry_calls"] == 0
    result = json.loads(path.with_name("run_result.json").read_bytes())
    assert result["analyzer_provider"]["provider_retries"] == 1


@pytest.mark.parametrize("fail", [False, True])
def test_direct_run_persists_and_closes(generated, fail):
    session = _script(generated, fail=fail)
    path = asyncio.run(run_benchmark(**generated))
    assert session.closed and len(generated["connector"].closed) == 1
    assert session.saw_source is not fail
    payload = _persisted(path, generated, "infrastructure_error" if fail else "passed")
    assert payload["project_fingerprint"] == PROJECT_FINGERPRINT
    original = path.read_bytes()
    sidecar = path.with_name("runtime_telemetry.json")
    original_sidecar = sidecar.read_bytes()
    result = path.with_name("run_result.json")
    original_result = result.read_bytes()
    if fail:
        trace = _telemetry(path)
        assert [(row["stage"], row["outcome"]) for row in trace["operations"]][-2:] == [
            ("send_start", "error"), ("close", "returned"),
        ]
        assert trace["finalization_reason"] is None
        assert b"offline provider failure" not in original_sidecar
    generated.update(staging_directory=generated["staging_directory"].with_name("second-stage"))
    generated["connector"].connect = AsyncMock(side_effect=AssertionError("unexpected connection"))
    generated["connector"].create_session = AsyncMock(side_effect=AssertionError("unexpected session"))
    with pytest.raises(FileExistsError, match="already exists"):
        asyncio.run(run_benchmark(**generated))
    generated["connector"].connect.assert_not_called()
    generated["connector"].create_session.assert_not_called()
    assert not generated["staging_directory"].exists()
    assert path.read_bytes() == original
    assert sidecar.read_bytes() == original_sidecar
    assert result.read_bytes() == original_result


def test_offline_tool_budget_skips_are_not_tool_execution(generated):
    session = _script(generated)
    count = resolve_run_configuration(generated["config"], "baseline").tool_budget

    async def start(messages, tools):
        return _answer("tool_calls", calls=[
            _call("GET-CONTENT", {"FILEPATH": SERVICE}, call_id=f"call-{index}")
            for index in range(count + 2)
        ])

    session.send_start = start
    path = asyncio.run(run_benchmark(**generated))
    _persisted(path, generated)
    trace = _telemetry(path)
    assert trace["finalization_reason"] == "tool_budget"
    assert trace["tool_calls_used"] == count and trace["budget_skips"] == 2
    assert [row["status"] for row in trace["tools"]] == ["success"] * count + ["budget_skipped"] * 2
    for row in trace["tools"][-2:]:
        assert row["name"] == "GET-CONTENT"
        assert row["duration_ns"] is None and row["completeness"] is None
        assert row["error_codes"] == ["tool_call_limit_exceeded"]


@pytest.mark.parametrize("mode", ["close_false", "close_error", "invalid_final", "connect_error", "create_error"])
def test_partial_runtime_trace_for_nonpassed_run(generated, mode):
    session = _script(generated)
    secret = "private-failure-marker"
    failure = RuntimeError(secret)
    if mode.startswith("close"):
        generated["connector"].close_session = (
            AsyncMock(return_value=False) if mode == "close_false" else AsyncMock(side_effect=failure)
        )
    if mode == "invalid_final":
        session.final_send = AsyncMock(return_value=_answer("stop", content=secret))
    if mode == "connect_error":
        generated["connector"].connect = AsyncMock(side_effect=failure)
    if mode == "create_error":
        generated["connector"].create_session = AsyncMock(side_effect=failure)
    path = asyncio.run(run_benchmark(**generated))
    payload = _persisted(path, generated, "failed" if mode == "invalid_final" else "infrastructure_error")
    trace = _telemetry(path)
    last = trace["operations"][-1]
    assert (last["stage"], last["outcome"]) == {
        "close_false": ("close", "rejected"), "close_error": ("close", "error"),
        "invalid_final": ("close", "returned"), "connect_error": ("connect", "error"),
        "create_error": ("create", "error"),
    }[mode]
    if mode.startswith("close"):
        assert payload["error"]["type"] == "session_close_failed"
    assert secret not in json.dumps(trace) and secret not in json.dumps(payload)


def _set_timeout(generated, seconds):
    config = generated["config"]
    generated["config"] = replace(config, baseline=replace(
        config.baseline, limits=replace(config.baseline.limits, timeout_seconds=seconds),
    ))


@pytest.mark.parametrize("mutation, message", [
    ("profile", "prepared artifact changed"),
    ("model", "execution state did not match"),
])
def test_connect_mutation_is_preflight_and_does_not_publish(generated, mutation, message):
    connector = generated["connector"]

    async def connect(url, apikey):
        if mutation == "model":
            connector._analyzer_model += "-changed"
        else:
            manifest = json.loads(generated["manifest_path"].read_text(encoding="utf-8"))
            profiles = sorted(manifest["graph_profiles"]["artifacts"])
            number = profiles.index("aggregate.overview")
            profile = generated["staging_directory"] / "artifacts" / "graph" / f"{number}.bin"
            profile.write_bytes(b"mutated during connect")

    connector.connect = AsyncMock(side_effect=connect)
    connector.create_session = AsyncMock()
    with pytest.raises(ValueError, match=message):
        asyncio.run(run_benchmark(**generated))
    connector.connect.assert_awaited_once()
    connector.create_session.assert_not_called()
    assert not list(generated["runs_root"].iterdir())


def test_successful_managed_connect_with_temperature_drift_is_preflight(generated):
    resolved = resolve_run_configuration(generated["config"], generated["configuration_id"])
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(400)

    async def run():
        async with AnalyzerConnector(resolved, transport=httpx.MockTransport(handle)) as connector:
            original_connect = connector.connect

            async def connect(url, apikey):
                await original_connect(url, apikey)
                # The baseline may omit temperature; always choose a distinct value.
                connector._temperature = 0.1 if resolved.temperature != 0.1 else 0.2

            connector.connect = AsyncMock(side_effect=connect)
            connector.create_session = AsyncMock(wraps=connector.create_session)
            with pytest.raises(ValueError, match="Managed analyzer settings"):
                await run_benchmark(**dict(generated, connector=connector))
            connector.connect.assert_awaited_once()
            assert connector._send_request is not None
            assert connector._temperature != resolved.temperature
            connector.create_session.assert_not_called()

    asyncio.run(run())
    assert requests == []
    assert list(generated["runs_root"].iterdir()) == []


async def _hang(*args):
    await asyncio.Future()


async def _bounded_run(generated):
    # Watchdog only; it is deliberately longer than the configured deadlines.
    return await asyncio.wait_for(run_benchmark(**generated), 10)


def test_connect_timeout_publishes_only_startup_trace(generated):
    _set_timeout(generated, 1)
    connector = generated["connector"]
    connector.connect = AsyncMock(side_effect=_hang)
    connector.create_session = AsyncMock()
    path = asyncio.run(_bounded_run(generated))
    payload = _persisted(path, generated, "infrastructure_error")
    assert payload["error"]["type"] == "execution_startup_timeout"
    assert [(row["stage"], row["outcome"]) for row in _telemetry(path)["operations"]] == [
        ("connect", "cancelled"),
    ]
    connector.create_session.assert_not_called()


def test_close_timeout_prevents_passed_after_successful_analysis(generated):
    _set_timeout(generated, 5)
    session = _script(generated)
    close = generated["connector"].close_session = AsyncMock(side_effect=_hang)
    path = asyncio.run(_bounded_run(generated))
    payload = _persisted(path, generated, "infrastructure_error")
    assert payload["error"]["type"] == "session_close_failed"
    assert session.saw_source
    close.assert_awaited_once()
    assert [(row["stage"], row["outcome"]) for row in _telemetry(path)["operations"]][-2:] == [
        ("final_send", "returned"), ("close", "cancelled"),
    ]


@pytest.mark.parametrize("hang_close", [False, True])
def test_runtime_deadline_publishes_partial_trace(generated, hang_close):
    session = _script(generated)
    _set_timeout(generated, 1)
    if hang_close:
        generated["connector"].close_session = AsyncMock(side_effect=_hang)

    async def start(messages, tools):
        await asyncio.Future()

    session.send_start = start

    path = asyncio.run(_bounded_run(generated))
    payload = _persisted(path, generated, "infrastructure_error")
    assert payload["error"]["type"] == "execution_timeout"
    trace = _telemetry(path)
    assert [(row["stage"], row["outcome"]) for row in trace["operations"]] == [
        ("connect", "returned"), ("create", "returned"),
        ("send_start", "cancelled"), ("close", "cancelled" if hang_close else "returned"),
    ]
    assert trace["operations"][2]["response"] is None
    assert trace["finalization_reason"] is None


@pytest.mark.parametrize("hang_close", [False, True])
def test_external_cancellation_is_not_published_even_if_close_fails(generated, hang_close):
    session = _script(generated)
    generated["connector"].close_session = AsyncMock(side_effect=_hang if hang_close else RuntimeError("close failed"))

    async def exercise():
        entered = asyncio.Event()

        async def start(messages, tools):
            entered.set()
            await asyncio.Future()

        session.send_start = start
        task = asyncio.create_task(run_benchmark(**generated))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(asyncio.wait_for(exercise(), 10))
    generated["connector"].close_session.assert_awaited_once()
    assert not list(generated["runs_root"].iterdir())


@pytest.mark.parametrize("damage", ["extra", "identity", "limits", "tool_name"])
def test_sidecar_validation_prevents_publication(generated, monkeypatch, damage):
    _script(generated)
    original = RuntimeRecorder.snapshot

    def corrupt(self, envelope):
        trace = original(self, envelope)
        if damage == "extra":
            trace["operations"][2]["response"]["usage"]["secret"] = "private-marker"
        elif damage == "identity":
            trace["run_id"] = "other"
        elif damage == "limits":
            trace["limits"]["max_iterations"] += 1
        else:
            trace["tools"][0]["name"] = "untrusted-tool"
        return trace

    monkeypatch.setattr(RuntimeRecorder, "snapshot", corrupt)
    with pytest.raises(ValueError, match="runtime telemetry") as error:
        asyncio.run(run_benchmark(**generated))
    assert "private-marker" not in str(error.value)
    assert not list(generated["runs_root"].iterdir())


@pytest.mark.parametrize("sidecar", ["runtime_telemetry.json", "run_result.json"])
def test_sidecar_write_failure_rolls_back_publication(generated, monkeypatch, sidecar):
    _script(generated)
    real_open = run_store.os.open

    def fail_sidecar(file, *args, **kwargs):
        if isinstance(file, Path) and file.name == sidecar:
            assert (file.parent / "direct_technical_run.json").is_file()
            assert not (generated["runs_root"] / generated["run_id"]).exists()
            raise OSError("simulated sidecar write failure")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(run_store.os, "open", fail_sidecar)
    with pytest.raises(OSError, match="simulated sidecar"):
        asyncio.run(run_benchmark(**generated))
    assert not list(generated["runs_root"].iterdir())


def test_three_files_are_complete_before_atomic_publish(generated, monkeypatch):
    _script(generated)
    publish = run_store._rename_directory_no_replace
    calls = []

    def observe(source, target):
        assert not target.exists()
        assert {entry.name for entry in source.iterdir()} == {
            "direct_technical_run.json", "runtime_telemetry.json", "run_result.json",
        }
        envelope = json.loads((source / "direct_technical_run.json").read_bytes())
        telemetry = _telemetry(source / "direct_technical_run.json")
        assert {key: telemetry[key] for key in IDENTITY} == {key: envelope[key] for key in IDENTITY}
        publish(source, target)
        calls.append(target)

    monkeypatch.setattr(run_store, "_rename_directory_no_replace", observe)
    path = asyncio.run(run_benchmark(**generated))
    assert calls == [path.parent]
    _persisted(path, generated)


def test_normalized_usage_rejects_non_counts_and_preserves_dict_zero():
    assert _usage({"prompt_tokens": True, "completion_tokens": -1, "total_tokens": 1.0,
                   "prompt_cache_hit_tokens": 0, "unknown": "private"}) == {
        "prompt_tokens": None, "completion_tokens": None, "total_tokens": None,
        "prompt_cache_hit_tokens": 0, "prompt_cache_miss_tokens": None,
    }


def test_recorder_caps_trace_without_capping_counters():
    recorder = RuntimeRecorder("offline", ("GET-CONTENT",))

    async def exercise():
        async def retry():
            return _answer("stop")

        for _ in range(TRACE_LIMIT + 2):
            await recorder.operation("retry_send", retry)
            recorder.tool("untrusted-name", "budget_skipped")

    asyncio.run(exercise())
    assert len(recorder.operations) == len(recorder.tools) == TRACE_LIMIT
    assert recorder.budget_skips == recorder.operation_counts["retry_send"] == TRACE_LIMIT + 2
    assert recorder.tools_omitted == 2
    assert all(row["name"] is None for row in recorder.tools)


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


@pytest.mark.parametrize("configuration_id,graph_profile,metrics_profile", [
    ("baseline", "aggregate.overview", "metrics.overview"),
    ("context-compact", "inventory.minimal", "metrics.aggregate"),
    ("context-architecture", "aggregate.packages", "metrics.architecture"),
])
def test_local_import_cycle_export_acceptance(tmp_path, configuration_id, graph_profile, metrics_profile):
    if os.environ.get("BENCHMARK_ACCEPT_LOCAL_EXPORT") != "1":
        pytest.skip("set BENCHMARK_ACCEPT_LOCAL_EXPORT=1 to test the local producer export")
    manifest = ROOT / "producer_exports" / "import_cycle" / "manifest.json"
    if not manifest.exists() and not manifest.is_symlink():
        pytest.skip("local import_cycle manifest is absent")

    args = _arguments(tmp_path, CARD, manifest, configuration_id)
    session = _script(args, graph=True, start_profiles=(graph_profile, metrics_profile))
    path = asyncio.run(run_benchmark(**args))
    assert session.closed and len(args["connector"].closed) == 1
    payload = _persisted(path, args)
    assert session.saw_cycle
    assert session.saw_source
    assert payload["effective_configuration"]["context"] == {
        "graph_profile_id": graph_profile, "metrics_profile_id": metrics_profile,
    }
    derived = json.loads((args["runtime_directory"] / DERIVED_SOURCE_INDEX_NAME).read_text(encoding="utf-8"))
    assert Path(derived["project"]["root"]) == (args["staging_directory"] / "source").resolve()
