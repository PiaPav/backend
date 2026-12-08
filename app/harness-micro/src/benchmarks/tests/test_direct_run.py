"""Focused regression tests for the direct benchmark boundary."""

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import BaseModel

from benchmarks.artifacts import (ArtifactDescriptor, ProducerMetadata,
                                  SourceIndexDescriptor, StagedArtifactBundle)
from benchmarks.config import load_config
from benchmarks import run_store
from benchmarks.runners import direct_input
from benchmarks.run_store import save_direct_technical_run
from benchmarks.runners.direct_composition import build_direct_composition
from benchmarks.runners.direct_composition import BenchmarkPromptValidator
from benchmarks.runners.direct_input import PreparedDirectInput, prepare_direct_input
from benchmarks.runners.direct_run import DirectRunSpec, execute_direct_run
from benchmarks.runners.run_configuration import resolve_run_configuration, validate_effective_configuration
from llm_connector.interfaces.connector import LLMConnectorInterface
from response_models.models import (FinishReasonType, FunctionCall, ModelChoice,
                                    ModelMessage, ModelResponse, ModelUsage, Role, ToolCall)
from tools_engine.registry import TOOL_REGISTRY


_EMPTY_ANALYSIS = '{"issues":[],"strengths":[]}'


def _spec(prepared: PreparedDirectInput) -> DirectRunSpec:
    return DirectRunSpec("run-1", "tenant", "event", "project", prepared.configuration_id,
                         prepared.configuration_sha256, prepared.project_fingerprint, 1)


def _descriptor(path: Path, content: bytes) -> ArtifactDescriptor:
    path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(content)
    return ArtifactDescriptor(path, hashlib.sha256(content).hexdigest(), len(content), 1)


def _staged(tmp_path: Path):
    root = tmp_path / "staged"; source = root / "source"; source.mkdir(parents=True)
    code = b"VALUE = 42\n"; (source / "module.py").write_bytes(code)
    project_hash, graph_hash = "c" * 64, "d" * 64
    index = {"schema_version": 1, "project": {"root": "producer", "fingerprint": project_hash, "file_count": 1},
             "files_by_name": {"module.py": ["module.py"]},
             "files": {"module.py": {"relative_path": "module.py", "name": "module.py", "module": "module",
                                      "encoding": "utf-8", "classes": {}, "functions": {}, "constants": {},
                                      "sha256": hashlib.sha256(code).hexdigest(), "size_bytes": len(code)}},
             "symbols": {}, "lookup": {"classes": {}, "methods": {}, "functions": {}, "constants": {}}}
    index_bytes = json.dumps(index).encode()
    graph = {name: _descriptor(root / "graph" / f"{number}.json", b"GRAPH")
             for number, name in enumerate(("canonical.full", "aggregate.overview"))}
    metrics = {name: _descriptor(root / "metrics" / f"{number}.json", b"METRICS")
               for number, name in enumerate(("metrics.full", "metrics.overview"))}
    base = _descriptor(root / "index.json", index_bytes)
    bundle = StagedArtifactBundle(root, ProducerMetadata("test", "1"), source, project_hash, graph_hash,
                                  graph, metrics, SourceIndexDescriptor(base.path, base.sha256, base.size_bytes, 1, project_hash))
    return bundle, resolve_run_configuration(load_config(), "baseline")


def _resolved_variant(resolved, *, tools=None, tool_budget=None):
    payload = json.loads(validate_effective_configuration(resolved).decode("utf-8"))
    changes = {}
    if tools is not None:
        changes["tools"] = tuple(tools)
        payload["toolset"]["tools"] = list(tools)
    if tool_budget is not None:
        changes["tool_budget"] = tool_budget
        payload["tool_budget"] = tool_budget
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return replace(resolved, **changes, canonical_payload=payload,
                   configuration_sha256=hashlib.sha256(canonical).hexdigest())


def _answer(reason, *, calls=None, content=None):
    return ModelResponse(
        id="offline-response", object="chat.completion", created=0, model="offline",
        choices=[ModelChoice(index=0, finish_reason=FinishReasonType(reason),
                             message=ModelMessage(role=Role.assistant, tool_calls=calls,
                                                  content=content))],
        usage=ModelUsage(prompt_tokens=0, completion_tokens=0, total_tokens=0),
    )


class _Session:
    def __init__(self, final_content=_EMPTY_ANALYSIS):
        self.closed = False; self.tools = None; self.tool_result = None; self.final_content = final_content
    async def send_start(self, messages, tools):
        self.tools = tools
        call = ToolCall(id="call-1", function=FunctionCall(name="GET-CONTENT", arguments=json.dumps({"FILEPATH": "module.py"})))
        return _answer("tool_calls", calls=[call])
    async def send(self, messages): self.tool_result = messages; return _answer("stop", content="ignored")
    async def final_send(self, messages): return _answer("stop", content=self.final_content)
    async def retry_send(self): raise AssertionError("unexpected retry")
    def close(self): self.closed = True; return True


class _Connector(LLMConnectorInterface):
    def __init__(self, analyzer_model: str, final_content=_EMPTY_ANALYSIS):
        self._analyzer_model = analyzer_model
        self.session = _Session(final_content); self.connected = None; self.closed = []
    @property
    def analyzer_model(self) -> str: return self._analyzer_model
    async def connect(self, url, apikey): self.connected = (url, apikey)
    async def create_session(self, unique_id): return self.session
    async def close_session(self, session_id): self.closed.append(session_id); return self.session.close()


class _ProviderValidationSession(_Session):
    async def final_send(self, messages):
        class ProviderPayload(BaseModel):
            required_value: int

        ProviderPayload.model_validate({})


class _ProviderValidationConnector(_Connector):
    def __init__(self, analyzer_model: str):
        super().__init__(analyzer_model)
        self.session = _ProviderValidationSession()


class _UnboundConnector(LLMConnectorInterface):
    def __init__(self): self.connected = None
    async def connect(self, url, apikey): self.connected = (url, apikey)
    async def create_session(self, unique_id): raise AssertionError("must not create a session")
    async def close_session(self, session_id): raise AssertionError("must not close a session")


def test_prepare_direct_input_derives_index_and_real_source_accessor(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    prepared = prepare_direct_input(bundle, resolved, runtime)
    derived = json.loads(prepared.source_index_path.read_text(encoding="utf-8"))
    assert derived["project"]["root"] == str(bundle.source_root.resolve())
    assert prepared.graph_profiles == {key: value.path for key, value in bundle.graph_artifacts.items()}
    from tools_engine.accessors.source import SourceAccessor
    _, source_file, path = SourceAccessor(prepared.source_index_path).resolve_file("module.py")
    assert source_file.size_bytes == len(b"VALUE = 42\n")
    assert path.read_text(encoding="utf-8") == "VALUE = 42\n"
    with pytest.raises(FileExistsError):
        prepare_direct_input(bundle, resolved, runtime)


def test_composition_uses_exact_registry_limits_and_context(tmp_path: Path) -> None:
    _, resolved = _staged(tmp_path); connector = _Connector(resolved.analyzer_model)
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT", "GET-CODE-RANGE"), tool_budget=2)
    composition = asyncio.run(build_direct_composition(resolved, connector=connector, api_key="secret", concurrency=1))
    assert tuple(item.name.value for item in composition.registry) == resolved.tools
    assert composition.tools_engine.registry == composition.registry
    assert composition.orchestrator.message_validator is composition.validator
    assert composition.orchestrator.max_tool_calls == 2
    assert composition.orchestrator.max_iterations == resolved.limits.max_iterations
    assert composition.orchestrator.max_start_context_size == resolved.limits.max_start_context_size
    assert composition.orchestrator.max_provider_retries == resolved.limits.max_provider_retries
    assert (composition.orchestrator.graph_profile_id, composition.orchestrator.metrics_profile_id) == (
        resolved.graph_profile_id, resolved.metrics_profile_id)
    assert connector.connected == (resolved.provider_url, "secret")


@pytest.mark.parametrize("tools", [(), ("GET-CONTENT", "GET-CONTENT"), ("NOT-A-TOOL",)])
def test_composition_rejects_invalid_toolsets_before_connect(tmp_path: Path, tools: tuple[str, ...]) -> None:
    _, resolved = _staged(tmp_path); connector = _Connector(resolved.analyzer_model)
    with pytest.raises(ValueError):
        asyncio.run(build_direct_composition(_resolved_variant(resolved, tools=tools), connector=connector, api_key="secret"))
    assert connector.connected is None


@pytest.mark.parametrize("connector_factory", [
    lambda resolved: _UnboundConnector(),
    lambda resolved: _Connector(resolved.analyzer_model + "-different"),
])
def test_composition_rejects_unbound_or_mismatched_model_before_connect(
        tmp_path: Path, connector_factory) -> None:
    _, resolved = _staged(tmp_path)
    connector = connector_factory(resolved)

    with pytest.raises((TypeError, ValueError)):
        asyncio.run(build_direct_composition(resolved, connector=connector, api_key="secret"))

    assert connector.connected is None


def test_real_offline_direct_core_tool_happy_path_and_cleanup(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    connector = _Connector(resolved.analyzer_model)
    composition = asyncio.run(build_direct_composition(resolved,
                                                        connector=connector, api_key="offline"))
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    assert envelope.status == "passed"
    assert connector.session.tool_result and "VALUE = 42" in connector.session.tool_result[0].content
    assert connector.closed and connector.session.closed
    assert composition.orchestrator.sessions_started == composition.orchestrator.tasks_completed == 1
    assert next(iter(composition.orchestrator.tasks.values())).status.value == "DONE"


def test_direct_schema_store_is_deterministic_and_write_once(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    output = save_direct_technical_run(envelope, tmp_path)
    assert json.loads(output.read_text(encoding="utf-8")) == envelope.to_dict()
    with pytest.raises(FileExistsError):
        save_direct_technical_run(envelope, tmp_path)


def test_prompt_context_uses_exact_selected_profile_ids(tmp_path: Path) -> None:
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("instructions", encoding="utf-8")
    validator = BenchmarkPromptValidator(
        prompt, hashlib.sha256(b"instructions").hexdigest(), TOOL_REGISTRY[:1],
        "graph.compact", "metrics.architecture",
    )

    messages = validator.create_start_messages("GRAPH", "METRICS", ["graph.compact"],
                                                ["metrics.architecture"], 3)

    assert messages[0].content == "instructions"
    assert "===GRAPH-CONTEXT:graph.compact===\nGRAPH" in messages[1].content
    assert "===METRICS-CONTEXT:metrics.architecture===\nMETRICS" in messages[1].content
    assert "AGGREGATE-OVERVIEW" not in messages[1].content


def test_direct_execution_passes_only_valid_analysis(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    assert envelope.status == "passed"
    assert envelope.result_sha256 == hashlib.sha256(_EMPTY_ANALYSIS.encode()).hexdigest()
    assert "delivery_decision" not in envelope.to_dict()
    assert "completed_event" not in envelope.to_dict()


def test_direct_execution_safely_rejects_invalid_analysis(tmp_path: Path) -> None:
    secret = "provider-secret"
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model, secret), api_key="offline"))
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    assert envelope.status == "failed"
    assert secret not in str(envelope.to_dict())
    assert envelope.llm_analysis is None
    assert envelope.result_sha256 is None


def test_direct_execution_does_not_misclassify_provider_validation_error(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(
        resolved, connector=_ProviderValidationConnector(resolved.analyzer_model), api_key="offline"))

    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))

    assert envelope.status == "infrastructure_error"
    assert envelope.error and envelope.error.type == "execution_boundary_error"


def test_direct_execution_sanitizes_boundary_exception(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    (bundle.source_root / "module.py").write_text("api-key-and-tool-payload", encoding="utf-8")
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    assert envelope.status == "infrastructure_error"
    assert "api-key-and-tool-payload" not in str(envelope.to_dict())


def test_direct_execution_rejects_configuration_binding_mismatch(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    mismatched = replace(_spec(prepared), configuration_sha256="e" * 64)
    envelope = asyncio.run(execute_direct_run(mismatched, prepared, composition))
    assert envelope.status == "infrastructure_error"
    assert envelope.error and envelope.error.type == "execution_identity_mismatch"


@pytest.mark.parametrize(("boundary", "field"), [
    ("spec", "configuration_id"),
    ("spec", "configuration_sha256"),
    ("spec", "project_fingerprint"),
    ("prepared", "configuration_id"),
    ("prepared", "configuration_sha256"),
    ("composition", "configuration_id"),
    ("composition", "configuration_sha256"),
])
def test_direct_execution_rejects_every_identity_mismatch(
        tmp_path: Path, boundary: str, field: str) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    spec = _spec(prepared)
    replacement = "different" if field == "configuration_id" else "e" * 64
    if boundary == "spec": spec = replace(spec, **{field: replacement})
    elif boundary == "prepared": prepared = replace(prepared, **{field: replacement})
    else: composition = replace(composition, **{field: replacement})

    envelope = asyncio.run(execute_direct_run(spec, prepared, composition))

    assert envelope.status == "infrastructure_error"
    assert envelope.error and envelope.error.type == "execution_identity_mismatch"
    assert envelope.checks == (envelope.checks[0],)
    assert envelope.checks[0].name == "execution_identity_bound"
    assert not envelope.checks[0].passed


def test_passed_envelope_binds_project_and_effective_configuration(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",), tool_budget=3)
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))

    payload = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition)).to_dict()

    assert payload["project_fingerprint"] == bundle.project_fingerprint
    assert payload["effective_configuration"] == {
        "context": {"graph_profile_id": resolved.graph_profile_id,
                    "metrics_profile_id": resolved.metrics_profile_id},
        "toolset": {"id": resolved.toolset_id, "tools": ["GET-CONTENT"]},
        "tool_budget": 3,
        "limits": {"max_iterations": resolved.limits.max_iterations,
                   "max_start_context_size": resolved.limits.max_start_context_size,
                   "max_provider_retries": resolved.limits.max_provider_retries,
                   "timeout_seconds": resolved.limits.timeout_seconds},
    }


def test_derived_index_publication_failure_leaves_no_artifacts(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()

    def fail_link(source: Path, target: Path) -> None:
        raise OSError("publication failed")

    monkeypatch.setattr(direct_input.os, "link", fail_link)
    with pytest.raises(OSError, match="publication failed"):
        prepare_direct_input(bundle, resolved, runtime)

    assert list(runtime.iterdir()) == []


def test_direct_store_cleans_up_when_post_write_containment_fails(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    real_contained = run_store._contained_ordinary
    calls = 0

    def reject_output_after_write(path: Path, root: Path, *, directory: bool) -> bool:
        nonlocal calls
        calls += 1
        if calls == 3:
            return False
        return real_contained(path, root, directory=directory)

    monkeypatch.setattr(run_store, "_contained_ordinary", reject_output_after_write)
    with pytest.raises(ValueError, match="output escaped"):
        save_direct_technical_run(envelope, tmp_path)

    assert not (tmp_path / envelope.run_id).exists()


def test_effective_configuration_rejects_field_or_digest_drift(tmp_path: Path) -> None:
    _, resolved = _staged(tmp_path)
    with pytest.raises(ValueError, match="does not match"):
        validate_effective_configuration(replace(resolved, tool_budget=1))
    with pytest.raises(ValueError, match="SHA-256"):
        validate_effective_configuration(replace(resolved, configuration_sha256="e" * 64))


def test_prepare_rejects_source_index_changed_after_bundle_validation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    real_validate = direct_input.validate_staged_bundle

    def validate_then_change(candidate) -> None:
        real_validate(candidate)
        candidate.source_index.path.write_bytes(b"{}")

    monkeypatch.setattr(direct_input, "validate_staged_bundle", validate_then_change)
    with pytest.raises(ValueError, match="source index"):
        prepare_direct_input(bundle, resolved, runtime)
    assert list(runtime.iterdir()) == []


def test_execution_rejects_runtime_composition_drift_before_run(tmp_path: Path) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    connector = _Connector(resolved.analyzer_model)
    composition = asyncio.run(build_direct_composition(resolved, connector=connector, api_key="offline"))

    envelope = asyncio.run(execute_direct_run(
        _spec(prepared), prepared, replace(composition, max_iterations=composition.max_iterations + 1)))

    assert envelope.status == "infrastructure_error"
    assert envelope.error and envelope.error.type == "execution_runtime_mismatch"
    assert composition.orchestrator.sessions_started == 0


@pytest.mark.parametrize("drift", [
    lambda composition, resolved: setattr(composition.runner, "_core", object()),
    lambda composition, resolved: setattr(composition.core, "orchestrator", object()),
    lambda composition, resolved: setattr(composition.orchestrator, "tools_engine", object()),
    lambda composition, resolved: setattr(
        composition.orchestrator, "llm_connector", _Connector(resolved.analyzer_model)),
    lambda composition, resolved: setattr(composition.connector._connector, "_analyzer_model", "different-model"),
])
def test_execution_rejects_execution_chain_or_model_drift_before_run(
        tmp_path: Path, drift) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(
        resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))

    drift(composition, resolved)
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))

    assert envelope.status == "infrastructure_error"
    assert envelope.error and envelope.error.type == "execution_runtime_mismatch"
    assert composition.orchestrator.sessions_started == 0


def test_direct_store_publishes_final_directory_only_after_write(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, resolved = _staged(tmp_path); runtime = tmp_path / "runtime"; runtime.mkdir()
    resolved = _resolved_variant(resolved, tools=("GET-CONTENT",))
    prepared = prepare_direct_input(bundle, resolved, runtime)
    composition = asyncio.run(build_direct_composition(resolved, connector=_Connector(resolved.analyzer_model), api_key="offline"))
    envelope = asyncio.run(execute_direct_run(_spec(prepared), prepared, composition))
    real_fdopen = run_store.os.fdopen
    observed = []

    class BoundaryStream:
        def __init__(self, stream): self.stream = stream
        def __enter__(self): self.stream.__enter__(); return self
        def __exit__(self, *args): return self.stream.__exit__(*args)
        def write(self, data):
            observed.append(not (tmp_path / envelope.run_id).exists())
            return self.stream.write(data)

    monkeypatch.setattr(run_store.os, "fdopen", lambda *args, **kwargs: BoundaryStream(real_fdopen(*args, **kwargs)))
    output = save_direct_technical_run(envelope, tmp_path)

    assert observed == [True]
    assert output.parent == tmp_path / envelope.run_id
    assert output.is_file()
    assert {entry.name for entry in output.parent.iterdir()} == {"direct_technical_run.json"}
