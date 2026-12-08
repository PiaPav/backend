import json
from dataclasses import replace
from pathlib import Path

import pytest

from benchmarks import run_result, run_store
from benchmarks.config import load_config
from benchmarks.project import load_project
from benchmarks.run_result import TransportEvidence, build_run_result
from benchmarks.runners.direct_run import DirectTechnicalEnvelope
from benchmarks.runners.run_configuration import resolve_run_configuration
from benchmarks.runners.technical_run import TechnicalCheck, TechnicalError
from benchmarks.runtime_telemetry import IDENTITY, TRACE_LIMIT, RuntimeRecorder


@pytest.fixture
def inputs():
    config = load_config()
    resolved = resolve_run_configuration(config, config.baseline.configuration_id)
    card = load_project(Path(__file__).resolve().parents[1] / "projects" / "import_cycle")
    effective = dict(context=dict(graph_profile_id=resolved.graph_profile_id,
                                  metrics_profile_id=resolved.metrics_profile_id),
                     toolset=dict(id=resolved.toolset_id, tools=list(resolved.tools)),
                     tool_budget=resolved.tool_budget,
                     limits={key: getattr(resolved.limits, key) for key in (
                         "max_iterations", "max_start_context_size", "max_provider_retries", "timeout_seconds")})
    issue = dict(title="", severity="high", description="", location="package_a/service.py",
                 evidence="Uses `package_b.repository`.", recommendation="")
    analysis = dict(issues=[issue, dict(issue, evidence="Uses `package_b.repository_extra`.")],
                    strengths=[dict(title="", description="", location="PACKAGE_A/service.py",
                                    evidence="", recommendation="")])
    envelope = DirectTechnicalEnvelope(
        "stage3", card.project_id, resolved.configuration_id, resolved.configuration_sha256,
        "a" * 64, effective, 1, "passed", (TechnicalCheck("analysis", True),), None,
        "b" * 64, analysis, 1.0)
    telemetry = dict(schema_version=1, **{key: getattr(envelope, key) for key in IDENTITY},
                     limits=dict(tool_budget=resolved.tool_budget, **effective["limits"]), iterations=1,
                     tool_calls_used=0, session_retry_calls=1, operations_omitted=0, tools=[],
                     tools_omitted=0, budget_skips=0, finalization_reason="model_stop", operations=[
                         dict(stage="retry_send", outcome="returned", duration_ns=200_000_000,
                              response=dict(usage=dict(prompt_tokens=5, completion_tokens=2, total_tokens=7,
                                                       prompt_cache_hit_tokens=None, prompt_cache_miss_tokens=None),
                                            finish_reason="stop", model_marker="configured", response_id_sha256=None)),
                         dict(stage="close", outcome="returned", duration_ns=1, response=None)])
    return card, resolved, envelope, telemetry


def test_passed_keeps_quality_separate_and_projects_sidecar(inputs):
    result = build_run_result(*inputs)
    assert result["technical_result"]["status"] == "passed"
    evaluation = result["deterministic_evaluation"]
    assert [row["expected_issue_ids"] for row in evaluation["candidate_matches"]] == [["ISSUE-001"], []]
    assert [row["code"] for row in evaluation["violations"]] == ["invalid_strength_location"]
    assert result["project_sha256"] == inputs[0].project_sha256
    assert result["usage"]["total_tokens"] == 7
    assert result["usage"]["prompt_cache_hit_tokens"] is None
    assert result["analyzer_provider"]["provider_retries"] is None
    assert result["timings"]["provider_seconds"] == 0.2
    assert result["judge_evaluations"] == [] and result["aggregated_evaluation"] is None
    observed = build_run_result(*inputs, transport=TransportEvidence(3, 0.1))
    assert observed["analyzer_provider"]["provider_retries"] == 3
    assert observed["timings"]["provider_seconds"] == 0.1


def test_error_beyond_trace_limit_does_not_read_as_zero(inputs):
    card, resolved, envelope, original_trace = inputs
    recorder = RuntimeRecorder(resolved.analyzer_model, resolved.tools)
    for _ in range(TRACE_LIMIT):
        recorder.tool(None, "budget_skipped")
    recorder.tool(None, "raised", duration=100)
    recorder.tool_calls_used = 1
    recorder.finalization_reason = "tool_budget"
    recorder.operations = [dict(original_trace["operations"][0], stage="send")] * TRACE_LIMIT
    recorder.operation_counts.update(send=TRACE_LIMIT, close=1)
    telemetry = recorder.snapshot(envelope)
    assert telemetry["tools_omitted"] == telemetry["operations_omitted"] == 1
    assert telemetry["budget_skips"] == TRACE_LIMIT
    result = build_run_result(card, resolved, envelope, telemetry)
    assert result["tool_summary"]["calls_count"] == 1
    assert result["tool_summary"]["errors_count"] is None
    assert result["timings"]["tool_seconds"] is result["timings"]["provider_seconds"] is None


@pytest.mark.parametrize("status", ["failed", "infrastructure_error"])
def test_nonpassed_skips_evaluator(inputs, monkeypatch, status):
    card, resolved, envelope, telemetry = inputs
    envelope = replace(envelope, status=status, checks=(TechnicalCheck("analysis", False),),
                       error=TechnicalError("execution_error", "Execution failed"),
                       result_sha256=None, llm_analysis=None)
    monkeypatch.setattr(run_result, "evaluate_deterministic", lambda *_: pytest.fail("unexpected evaluation"))
    result = build_run_result(card, resolved, envelope, dict(telemetry, status=status))
    assert result["technical_result"]["status"] == status
    assert result["llm_analysis"] is result["deterministic_evaluation"] is None
    assert result["timings"]["deterministic_seconds"] == 0


def test_three_file_publication_is_write_once(inputs, tmp_path):
    _, _, envelope, telemetry = inputs
    result = build_run_result(*inputs)
    path = run_store.save_direct_technical_run(envelope, tmp_path, telemetry=telemetry, run_result=result)
    assert {file.name for file in path.parent.iterdir()} == {
        "direct_technical_run.json", "runtime_telemetry.json", "run_result.json"}
    assert json.loads(path.with_name("run_result.json").read_text(encoding="utf-8")) == result
    with pytest.raises(FileExistsError):
        run_store.save_direct_technical_run(envelope, tmp_path, telemetry=telemetry, run_result=result)


def test_rejected_identity_or_publication_failure_leaves_no_files(inputs, tmp_path, monkeypatch):
    _, _, envelope, telemetry = inputs
    result = build_run_result(*inputs)
    with pytest.raises(ValueError, match="identity"):
        run_store.save_direct_technical_run(envelope, tmp_path, telemetry=telemetry,
                                            run_result=dict(result, repeat=2))
    with pytest.raises(ValueError, match="requires runtime telemetry"):
        run_store.save_direct_technical_run(envelope, tmp_path, run_result=result)

    def fail_publish(*_):
        raise OSError("publication failed")

    monkeypatch.setattr(run_store, "_rename_directory_no_replace", fail_publish)
    with pytest.raises(OSError, match="publication failed"):
        run_store.save_direct_technical_run(envelope, tmp_path, telemetry=telemetry, run_result=result)
    assert list(tmp_path.iterdir()) == []
