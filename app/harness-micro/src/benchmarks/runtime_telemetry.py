"""Closed v1 wire schema and bounded, data-minimizing runtime observations."""

import asyncio
import hashlib
import time
from collections import Counter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from benchmarks.stage3_gate import Stage3Gate
from response_models.models import ToolName

TRACE_LIMIT = 256
IDENTITY = ("run_id", "project_id", "configuration_id", "configuration_sha256",
            "project_fingerprint", "repeat", "status")
Stage = Literal["connect", "create", "send_start", "send", "retry_send", "final_send", "close"]
Outcome = Literal["returned", "error", "cancelled", "rejected"]
Nonnegative = Annotated[int, Field(ge=0)]
Duration = Annotated[int, Field(ge=0, le=2**63 - 1)]
Digest = Annotated[str, Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")]
ToolCode = Literal["tool_error", "invalid_tool_arguments", "unknown_tool", "source_object_not_found",
                   "extraction_limit_exceeded", "invalid_artifact", "profile_not_found", "node_not_found",
                   "metric_path_not_found", "tool_call_limit_exceeded"]
TOOL_CODES = frozenset(ToolCode.__args__)


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True, allow_inf_nan=False)


class Usage(_Closed):
    prompt_tokens: Nonnegative | None
    completion_tokens: Nonnegative | None
    total_tokens: Nonnegative | None
    prompt_cache_hit_tokens: Nonnegative | None
    prompt_cache_miss_tokens: Nonnegative | None


class Response(_Closed):
    usage: Usage
    finish_reason: Literal["tool_calls", "stop", "length", "content_filter",
                           "insufficient_system_resource", "aborted"] | None
    model_marker: Literal["configured", "other", "absent"]
    response_id_sha256: Digest | None


class Operation(_Closed):
    stage: Stage
    outcome: Outcome
    duration_ns: Duration
    response: Response | None

    @model_validator(mode="after")
    def consistent(self):
        sends = self.stage in {"send_start", "send", "retry_send", "final_send"}
        if (self.response is not None) != (sends and self.outcome == "returned"):
            raise ValueError("invalid operation response")
        if self.outcome == "rejected" and self.stage not in {"connect", "create", "close"}:
            raise ValueError("invalid rejected operation")
        return self


class Completeness(_Closed):
    returned: Nonnegative
    total: Nonnegative | None
    truncated: bool


class ToolObservation(_Closed):
    name: str | None
    status: Literal["success", "error", "budget_skipped", "raised", "cancelled", "unknown"]
    duration_ns: Duration | None
    completeness: Completeness | None
    error_codes: Annotated[list[ToolCode], Field(max_length=len(TOOL_CODES))]

    @model_validator(mode="after")
    def consistent(self):
        if self.name is not None and self.name not in _TOOL_NAMES:
            raise ValueError("unknown telemetry tool name")
        skipped = self.status == "budget_skipped"
        if (self.duration_ns is None) != skipped or (skipped and self.completeness is not None):
            raise ValueError("invalid tool observation")
        if skipped != (self.error_codes == ["tool_call_limit_exceeded"]):
            raise ValueError("invalid budget observation")
        return self


_TOOL_NAMES = frozenset(name.value for name in ToolName)


class Limits(_Closed):
    tool_budget: Annotated[int, Field(gt=0)]
    max_iterations: Annotated[int, Field(gt=0)]
    max_start_context_size: Annotated[int, Field(gt=0)]
    max_provider_retries: Nonnegative
    timeout_seconds: Annotated[float, Field(gt=0)]


class RuntimeTelemetry(_Closed):
    schema_version: Literal[1]
    run_id: str
    project_id: str
    configuration_id: str
    configuration_sha256: Digest
    project_fingerprint: Digest
    repeat: Annotated[int, Field(gt=0)]
    status: Literal["passed", "failed", "infrastructure_error"]
    limits: Limits
    iterations: Nonnegative
    tool_calls_used: Nonnegative
    session_retry_calls: Nonnegative
    operations: Annotated[list[Operation], Field(max_length=TRACE_LIMIT)]
    operations_omitted: Nonnegative
    tools: Annotated[list[ToolObservation], Field(max_length=TRACE_LIMIT)]
    tools_omitted: Nonnegative
    budget_skips: Nonnegative
    finalization_reason: Literal["model_stop", "stop_at_iteration_limit", "empty_tool_calls", "tool_budget",
                                  "iteration_limit", "tool_budget_and_iteration_limit", "unclassified"] | None

    @property
    def operations_complete(self) -> bool:
        return self.operations_omitted == 0

    @property
    def tools_complete(self) -> bool:
        return self.tools_omitted == 0

    @model_validator(mode="after")
    def consistent(self):
        if type(self.schema_version) is not int:
            raise ValueError("invalid telemetry version")
        for entries, omitted, count, predicate in (
            (self.operations, self.operations_omitted, self.session_retry_calls, lambda row: row.stage == "retry_send"),
            (self.tools, self.tools_omitted, self.budget_skips, lambda row: row.status == "budget_skipped"),
        ):
            observed = sum(map(predicate, entries))
            if not observed <= count <= observed + omitted or (omitted and len(entries) != TRACE_LIMIT):
                raise ValueError("invalid telemetry counts")
        if self.status == "passed" and (self.tool_calls_used > self.limits.tool_budget
                                        or self.iterations > self.limits.max_iterations):
            raise ValueError("telemetry counters exceeded limits")
        if self.status == "passed":
            closes = [row for row in self.operations if row.stage == "close"]
            if (self.finalization_reason is None or any(row.outcome != "returned" for row in closes)
                    or (not self.operations_omitted and len(closes) != 1)):
                raise ValueError("passed telemetry must confirm finalization and closure")
        return self


def _number(value):
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _usage(usage):
    from benchmarks.runners.response_collector import _read

    fields_set = _read(usage, "model_fields_set") if isinstance(usage, BaseModel) else None
    values = {}
    for field in Usage.model_fields:
        value = usage.get(field) if type(usage) is dict else _read(usage, field)
        if field.startswith("prompt_cache_") and type(fields_set) is set and field not in fields_set:
            value = None
        values[field] = _number(value)
    return values


def _response(answer, configured_model):
    from benchmarks.runners.response_collector import _finish_reason, _read

    model, response_id = _read(answer, "model"), _read(answer, "id")
    return dict(usage=_usage(_read(answer, "usage")), finish_reason=_finish_reason(answer),
                model_marker=("absent" if type(model) is not str or not model else
                              "configured" if model == configured_model else "other"),
                response_id_sha256=(hashlib.sha256(response_id.encode("utf-8", "surrogatepass")).hexdigest()
                                    if type(response_id) is str and 0 < len(response_id) <= 4096 else None))


def _elapsed(start):
    return min(2**63 - 1, max(0, time.monotonic_ns() - start))


class RuntimeRecorder:
    """One direct run; strict also enables stage-three contract checks."""

    def __init__(self, model: str, tools: tuple[str, ...], *, stage3: bool = False, strict: bool = False):
        self.model = model
        self.gate = Stage3Gate(strict=strict) if stage3 or strict else None
        self.allowed_tools = frozenset(tools) & _TOOL_NAMES
        self.operations = []
        self.tools = []
        self.operation_counts = Counter()
        self.tools_omitted = self.budget_skips = 0
        self.iterations = self.tool_calls_used = 0
        self.finalization_reason = None

    async def operation(self, stage, method, *args, _session_id=None, **kwargs):
        start = time.monotonic_ns()
        outcome, response = "error", None
        try:
            if self.gate is not None:
                self.gate.request(stage, args, kwargs, _session_id)
            value = await method(*args, **kwargs)
            duration = _elapsed(start)
            rejected = ((stage == "close" and value is not True) or (stage == "create" and value is None)
                        or (stage == "connect" and value is False))
            outcome = "rejected" if rejected else "returned"
            if stage in {"send_start", "send", "retry_send", "final_send"} and len(self.operations) < TRACE_LIMIT:
                response = _response(value, self.model)
            if self.gate is not None:
                from benchmarks.runners.response_collector import _finish_reason

                self.gate.accepted(stage, outcome, _finish_reason(value))
            return value
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            self.operation_counts[stage] += 1
            if len(self.operations) < TRACE_LIMIT:
                self.operations.append(dict(stage=stage, outcome=outcome,
                                            duration_ns=duration if outcome in {"returned", "rejected"} else _elapsed(start),
                                            response=response))

    def tool(self, name, status, duration=None, result=None):
        if self.gate is not None:
            self.gate.tool(status, result)
        if status == "budget_skipped":
            self.budget_skips += 1
        if len(self.tools) >= TRACE_LIMIT:
            self.tools_omitted += 1
            return
        if type(name) is ToolName:
            name = name.value
        name = name if type(name) is str and name in self.allowed_tools else None
        completeness = None
        codes = ["tool_call_limit_exceeded"] if status == "budget_skipped" else []
        if result is not None and status != "budget_skipped":
            info = result.completeness
            completeness = dict(returned=info.returned, total=info.total, truncated=info.truncated)
            codes = sorted({item.code for item in result.diagnostics if type(item.code) is str
                            and item.code in TOOL_CODES and item.code != "tool_call_limit_exceeded"})
        self.tools.append(dict(name=name, status=status, duration_ns=duration,
                               completeness=completeness, error_codes=codes))

    def snapshot(self, envelope):
        data = envelope.to_dict()
        effective = data["effective_configuration"]
        return dict(schema_version=1, **{key: data[key] for key in IDENTITY},
                    limits=dict(tool_budget=effective["tool_budget"], **effective["limits"]),
                    operations=self.operations, operations_omitted=sum(self.operation_counts.values()) - len(self.operations),
                    session_retry_calls=self.operation_counts["retry_send"], tools=self.tools,
                    tools_omitted=self.tools_omitted, budget_skips=self.budget_skips, iterations=self.iterations,
                    tool_calls_used=self.tool_calls_used, finalization_reason=self.finalization_reason)
