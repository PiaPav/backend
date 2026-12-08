"""Build and validate the stage-three benchmark artifact without running a judge."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter

import jsonschema
from pydantic import ValidationError

from benchmarks.config import JudgeConfig, load_config
from benchmarks.evaluators.deterministic import evaluate_deterministic
from benchmarks.project import ProjectOracle
from benchmarks.runners.direct_run import DirectTechnicalEnvelope
from benchmarks.runners.run_configuration import ResolvedRunConfiguration, validate_effective_configuration
from benchmarks.runtime_telemetry import IDENTITY, RuntimeTelemetry, Usage
from response_models.models import LLMAnalysis


@dataclass(frozen=True, slots=True)
class TransportEvidence:
    """Optional per-run transport measurements, not session retry counts."""

    provider_retries: int
    provider_seconds: float | None = None


def checked_telemetry(telemetry: dict, envelope: dict) -> RuntimeTelemetry:
    try:
        checked = RuntimeTelemetry.model_validate(telemetry)
    except ValidationError:
        raise ValueError("invalid runtime telemetry schema") from None
    effective = envelope["effective_configuration"]
    if (any(getattr(checked, key) != envelope[key] for key in IDENTITY)
            or checked.limits.model_dump() != dict(tool_budget=effective["tool_budget"], **effective["limits"])):
        raise ValueError("runtime telemetry identity or limits did not match envelope")
    if any(row.name is not None and row.name not in effective["toolset"]["tools"] for row in checked.tools):
        raise ValueError("runtime telemetry tool did not match effective toolset")
    return checked


def _observations(trace: RuntimeTelemetry) -> tuple[dict, dict, dict, dict]:
    responses = [row.response for row in trace.operations if row.response is not None]
    # When the bounded trace lost rows we cannot identify the final response or total usage.
    last = responses[-1] if responses and trace.operations_complete else None
    provider = dict(response_id=None, finish_reason=last.finish_reason if last else None,
                    finalization_reason=trace.finalization_reason, provider_retries=None)
    usage = dict(cost=None, currency=None)
    for key in Usage.model_fields:
        values = [getattr(row.usage, key) for row in responses]
        usage[key] = (sum(values) if values and None not in values and trace.operations_complete else None)
    tools = dict(calls_count=trace.tool_calls_used,
                 errors_count=(sum(row.status in {"error", "raised", "cancelled"} for row in trace.tools)
                               if trace.tools_complete and all(row.status != "unknown" for row in trace.tools)
                               else None),
                 trace_reference="runtime_telemetry.json")
    timings = dict(provider_seconds=(sum(row.duration_ns for row in trace.operations
                                         if row.stage in {"send_start", "send", "retry_send", "final_send"}) / 1e9
                                     if trace.operations_complete else None),
                   tool_seconds=(sum(row.duration_ns or 0 for row in trace.tools) / 1e9
                                 if trace.tools_complete else None),
                   judge_seconds=0)
    return provider, usage, tools, timings


def _technical(envelope: dict) -> dict:
    return {key: envelope[key] for key in ("status", "checks", "error")}


def encode_run_result(result: dict, envelope: dict, trace: RuntimeTelemetry) -> bytes:
    """Validate the stage-three payload and fields shared with its sidecars."""
    try:
        schema = json.loads((Path(__file__).parent / "schemas" / "run_result.schema.json").read_text(encoding="utf-8"))
        if result["judge_evaluations"] != [] or result["aggregated_evaluation"] is not None:
            raise ValueError("stage-three result cannot contain judge or aggregate evaluations")
        jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker()).validate(result)
        encoded = (json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                              allow_nan=False) + "\n").encode("utf-8")
    except (OSError, KeyError, TypeError, ValueError, jsonschema.ValidationError):
        raise ValueError("invalid stage-three run result") from None
    if (any(result[key] != envelope[key] for key in
            ("run_id", "project_id", "configuration_id", "configuration_sha256", "repeat"))
            or result["technical_result"] != _technical(envelope)
            or result["llm_analysis"] != envelope["llm_analysis"]
            or result["tool_budget"] != envelope["effective_configuration"]["tool_budget"]
            or result["toolset_variant"] != envelope["effective_configuration"]["toolset"]["id"]
            or result["timings"]["total_seconds"] != envelope["total_seconds"]):
        raise ValueError("run result identity or technical result did not match envelope")
    provider, usage, tools, timings = _observations(trace)
    if (result["usage"] != usage or result["tool_summary"] != tools
            or any(result["analyzer_provider"][key] != provider[key]
                   for key in ("response_id", "finish_reason", "finalization_reason"))
            or any(result["timings"][key] != timings[key] for key in ("tool_seconds", "judge_seconds"))
            or (envelope["status"] != "passed" and result["timings"]["deterministic_seconds"] != 0)):
        raise ValueError("run result observations did not match runtime telemetry")
    if envelope["status"] == "passed":
        count = len(result["llm_analysis"]["issues"])
        evaluation = result["deterministic_evaluation"]
        if ([row["finding_index"] for row in evaluation["candidate_matches"]] != list(range(count))
                or any(row["finding_index"] is not None and row["finding_index"] >= count
                       for row in evaluation["violations"])):
            raise ValueError("run result evaluation indices did not match analysis")
    return encoded


def build_run_result(card: ProjectOracle, resolved: ResolvedRunConfiguration,
                     envelope: DirectTechnicalEnvelope, telemetry: dict, *,
                     transport: TransportEvidence | None = None,
                     judge_config: JudgeConfig | None = None) -> dict:
    """Assemble a JSON-ready result from one direct run and its v1 sidecar."""
    validate_effective_configuration(resolved)
    payload = envelope.to_dict()
    effective = payload["effective_configuration"]
    if (card.project_id != envelope.project_id or resolved.configuration_id != envelope.configuration_id
            or resolved.configuration_sha256 != envelope.configuration_sha256
            or effective["tool_budget"] != resolved.tool_budget
            or effective["context"] != {"graph_profile_id": resolved.graph_profile_id,
                                        "metrics_profile_id": resolved.metrics_profile_id}
            or effective["toolset"] != {"id": resolved.toolset_id, "tools": list(resolved.tools)}
            or any(value != getattr(resolved.limits, key) for key, value in effective["limits"].items())):
        raise ValueError("project or resolved configuration did not match envelope")
    trace = checked_telemetry(telemetry, payload)
    provider, usage, tools, timings = _observations(trace)
    if transport is not None:
        provider["provider_retries"] = transport.provider_retries
        if transport.provider_seconds is not None:
            timings["provider_seconds"] = transport.provider_seconds
    judge = judge_config if judge_config is not None else load_config().judge
    judge_snapshot = {key: getattr(judge, key) for key in (
        "enabled", "url", "model", "temperature", "timeout_seconds", "max_transport_retries",
        "evaluations_per_finding", "confidence_threshold")}
    judge_snapshot.update(prompt_version=judge.prompt.version, prompt_sha256=judge.prompt.sha256,
                          calibration_status=judge.prompt.calibration_status or "uncalibrated")
    analysis = evaluation = None
    timings.update(total_seconds=envelope.total_seconds, deterministic_seconds=0)
    if envelope.status == "passed":
        validated = LLMAnalysis.model_validate(payload["llm_analysis"])
        analysis = validated.model_dump(mode="json")
        started = perf_counter()
        evaluation = evaluate_deterministic(validated, card)
        timings["deterministic_seconds"] = perf_counter() - started
    result = dict(schema_version=1, run_id=envelope.run_id, project_id=card.project_id,
                  project_version=card.project_version, project_sha256=card.project_sha256,
                  configuration_id=resolved.configuration_id, configuration_sha256=resolved.configuration_sha256,
                  model=resolved.analyzer_model, prompt_version=resolved.prompt_version,
                  prompt_sha256=resolved.prompt_sha256, context_variant=resolved.context_id,
                  toolset_variant=resolved.toolset_id, tool_budget=resolved.tool_budget,
                  repeat=envelope.repeat, judge_config=judge_snapshot, technical_result=_technical(payload),
                  llm_analysis=analysis, deterministic_evaluation=evaluation, judge_evaluations=[],
                  aggregated_evaluation=None, analyzer_provider=provider, tool_summary=tools,
                  usage=usage, timings=timings)
    encode_run_result(result, payload, trace)
    return result
