"""Safe technical envelope for direct, in-process benchmark runs."""

from __future__ import annotations

import asyncio
import hashlib
import math
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Awaitable, Callable, Mapping

from pydantic import ValidationError

from benchmarks.benchmark_logs import LogEvidence, protect_logs
from benchmarks.runners.direct_composition import DirectComposition, InvalidFinalAnalysis, SessionCloseFailed
from benchmarks.runners.direct_input import PreparedDirectInput
from benchmarks.runners.technical_run import TechnicalCheck, TechnicalError
from core_server.logic import orchestrator as production_orchestrator
from response_models.models import LLMAnalysis

_SHA = frozenset("0123456789abcdef")


def _safe(value: object, name: str) -> None:
    if type(value) is not str or not value or any(ord(char) < 32 or ord(char) == 127 or char in "/\\" for char in value):
        raise ValueError(f"{name} must be a safe string")


def _sha(value: object, name: str) -> None:
    if type(value) is not str or len(value) != 64 or any(char not in _SHA for char in value):
        raise ValueError(f"{name} must be lowercase SHA-256")


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        if any(type(key) is not str for key in value):
            raise TypeError("effective configuration keys must be strings")
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if value is None or type(value) in (str, int, bool):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise TypeError("effective configuration must be JSON-compatible")


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class DirectRunSpec:
    run_id: str
    tenant_id: str
    event_id: str
    project_id: str
    configuration_id: str
    configuration_sha256: str
    project_fingerprint: str
    repeat: int

    def __post_init__(self) -> None:
        for name in ("run_id", "tenant_id", "event_id", "project_id", "configuration_id"):
            _safe(getattr(self, name), name)
        _sha(self.configuration_sha256, "configuration_sha256")
        _sha(self.project_fingerprint, "project_fingerprint")
        if type(self.repeat) is not int or self.repeat < 1: raise ValueError("repeat must be positive")


@dataclass(frozen=True, slots=True)
class DirectTechnicalEnvelope:
    run_id: str
    project_id: str
    configuration_id: str
    configuration_sha256: str
    project_fingerprint: str
    effective_configuration: Mapping[str, object]
    repeat: int
    status: str
    checks: tuple[TechnicalCheck, ...]
    error: TechnicalError | None
    result_sha256: str | None
    llm_analysis: Mapping[str, object] | None
    total_seconds: float
    schema_version: int = 1

    def __post_init__(self) -> None:
        for name in ("run_id", "project_id", "configuration_id"):
            _safe(getattr(self, name), name)
        _sha(self.configuration_sha256, "configuration_sha256")
        _sha(self.project_fingerprint, "project_fingerprint")
        if type(self.repeat) is not int or self.repeat < 1:
            raise ValueError("repeat must be positive")
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("schema_version must be integer 1")
        if self.status not in {"passed", "failed", "infrastructure_error"}: raise ValueError("invalid status")
        if type(self.total_seconds) not in (int, float) or not math.isfinite(self.total_seconds) or self.total_seconds < 0:
            raise ValueError("total_seconds must be finite and nonnegative")
        if not self.checks or any(not isinstance(item, TechnicalCheck) for item in self.checks):
            raise TypeError("checks must contain TechnicalCheck values")
        if self.error is not None and not isinstance(self.error, TechnicalError):
            raise TypeError("error must be a TechnicalError")
        if self.result_sha256 is not None:
            _sha(self.result_sha256, "result_sha256")
        effective = self.effective_configuration
        if not isinstance(effective, Mapping) or set(effective) != {"context", "toolset", "tool_budget", "limits"}:
            raise ValueError("invalid effective configuration shape")
        context, toolset, limits = effective["context"], effective["toolset"], effective["limits"]
        if (not isinstance(context, Mapping) or set(context) != {"graph_profile_id", "metrics_profile_id"}
                or any(type(context[key]) is not str or not context[key] for key in context)
                or not isinstance(toolset, Mapping) or set(toolset) != {"id", "tools"}
                or type(toolset["id"]) is not str or not toolset["id"]
                or not isinstance(toolset["tools"], (list, tuple))
                or not toolset["tools"] or any(type(item) is not str or not item for item in toolset["tools"])
                or len(set(toolset["tools"])) != len(toolset["tools"])
                or type(effective["tool_budget"]) is not int or effective["tool_budget"] < 1
                or not isinstance(limits, Mapping)
                or set(limits) != {"max_iterations", "max_start_context_size", "max_provider_retries", "timeout_seconds"}
                or any(type(limits[key]) is not int or limits[key] < 1
                       for key in ("max_iterations", "max_start_context_size"))
                or type(limits["timeout_seconds"]) not in (int, float)
                or not math.isfinite(limits["timeout_seconds"]) or limits["timeout_seconds"] <= 0
                or type(limits["max_provider_retries"]) is not int or limits["max_provider_retries"] < 0):
            raise ValueError("invalid effective configuration values")
        object.__setattr__(self, "checks", tuple(self.checks))
        object.__setattr__(self, "effective_configuration", _freeze(self.effective_configuration))
        if self.llm_analysis is not None:
            validated = LLMAnalysis.model_validate(dict(self.llm_analysis)).model_dump(mode="json")
            object.__setattr__(self, "llm_analysis", MappingProxyType(validated))
        passed = self.status == "passed"
        if passed != (bool(self.checks) and all(c.passed for c in self.checks) and self.error is None
                      and self.result_sha256 is not None and self.llm_analysis is not None):
            raise ValueError("contradictory direct envelope")
        if not passed and (self.error is None or self.result_sha256 is not None or self.llm_analysis is not None):
            raise ValueError("non-passed envelope may contain only a safe error")
        if not passed and all(check.passed for check in self.checks):
            raise ValueError("non-passed envelope must contain a failed check")

    def to_dict(self) -> dict[str, object]:
        return {"schema_version": self.schema_version, "run_id": self.run_id, "project_id": self.project_id,
                "configuration_id": self.configuration_id, "configuration_sha256": self.configuration_sha256,
                "project_fingerprint": self.project_fingerprint,
                "effective_configuration": _thaw(self.effective_configuration),
                "repeat": self.repeat, "status": self.status, "checks": [item.to_dict() for item in self.checks],
                "error": None if self.error is None else self.error.to_dict(), "result_sha256": self.result_sha256,
                "llm_analysis": None if self.llm_analysis is None else dict(self.llm_analysis),
                "total_seconds": self.total_seconds}


def _elapsed(clock: Callable[[], float], started: float) -> float:
    try: return max(0.0, float(clock()) - started)
    except Exception: return 0.0


def _effective(composition: DirectComposition) -> dict[str, object]:
    return {
        "context": {"graph_profile_id": composition.graph_profile_id,
                    "metrics_profile_id": composition.metrics_profile_id},
        "toolset": {"id": composition.toolset_id, "tools": list(composition.tools)},
        "tool_budget": composition.tool_budget,
        "limits": {"max_iterations": composition.max_iterations,
                   "max_start_context_size": composition.max_start_context_size,
                   "max_provider_retries": composition.max_provider_retries,
                   "timeout_seconds": composition.timeout_seconds},
    }


def _runtime_matches(composition: DirectComposition) -> bool:
    try:
        names = tuple(item.name.value for item in composition.registry)
        connector_model = composition.connector.analyzer_model
        return bool(
            names == composition.tools
            and composition.runner._core is composition.core
            and composition.core.orchestrator is composition.orchestrator
            and composition.orchestrator.tools_engine is composition.tools_engine
            and composition.orchestrator.llm_connector is composition.connector
            and type(connector_model) is str
            and connector_model == composition.analyzer_model
            and composition.tools_engine.registry == composition.registry
            and composition.validator.registry == composition.registry
            and composition.orchestrator.message_validator is composition.validator
            and composition.orchestrator.max_tool_calls == composition.tool_budget
            and composition.orchestrator.max_iterations == composition.max_iterations
            and composition.orchestrator.max_start_context_size == composition.max_start_context_size
            and composition.orchestrator.max_provider_retries == composition.max_provider_retries
            and composition.orchestrator.graph_profile_id == composition.graph_profile_id
            and composition.orchestrator.metrics_profile_id == composition.metrics_profile_id
            and composition.runner._timeout_seconds == composition.timeout_seconds)
    except Exception:
        return False


def _envelope(spec: DirectRunSpec, composition: DirectComposition, status: str,
              checks: tuple[TechnicalCheck, ...], elapsed: float,
              error: TechnicalError | None = None, analysis: Mapping[str, object] | None = None,
              digest: str | None = None) -> DirectTechnicalEnvelope:
    return DirectTechnicalEnvelope(spec.run_id, spec.project_id, spec.configuration_id,
        spec.configuration_sha256, spec.project_fingerprint, _effective(composition), spec.repeat,
        status, checks, error, digest, analysis, elapsed)


async def execute_direct_run(spec: DirectRunSpec, prepared: PreparedDirectInput, composition: DirectComposition,
                             *, monotonic: Callable[[], float] = time.perf_counter,
                             _startup: Callable[[], Awaitable[None]] | None = None,
                             _validate_started: Callable[[], None] | None = None) -> DirectTechnicalEnvelope:
    runtime = composition.orchestrator.runtime if isinstance(composition, DirectComposition) else None
    gate = runtime.gate if runtime is not None else None
    if gate is not None:
        gate.bind(composition, _startup is not None)
    with protect_logs(production_orchestrator.log, gate.logs if gate is not None else LogEvidence()):
        envelope = await _execute_direct_run(spec, prepared, composition, monotonic=monotonic,
                                             _startup=_startup, _validate_started=_validate_started)
    if gate is None:
        return envelope
    status = gate.verdict(envelope.status, runtime)
    if status is None:
        return envelope
    if status == "failed":
        checks = tuple(TechnicalCheck(f"stage3_{code}", False) for code in sorted(gate.violations))
        error = (envelope.error if envelope.status == "failed" else None) or TechnicalError(
            "stage3_contract_violation", "A benchmark boundary violated its contract.")
    else:
        checks = (TechnicalCheck("stage3_observation_available", False),)
        error = TechnicalError("stage3_observation_missing", "A required benchmark observation was unavailable.")
    return _envelope(spec, composition, status, (*envelope.checks, *checks), envelope.total_seconds, error)


async def _execute_direct_run(spec, prepared, composition, *, monotonic, _startup, _validate_started):
    try: started = float(monotonic())
    except Exception: started = 0.0
    preflight = _startup is not None
    try:
        if not isinstance(spec, DirectRunSpec) or not isinstance(prepared, PreparedDirectInput) or not isinstance(composition, DirectComposition):
            raise TypeError("invalid direct execution boundary")
        if (spec.configuration_id != prepared.configuration_id
                or spec.configuration_id != composition.configuration_id
                or spec.configuration_sha256 != prepared.configuration_sha256
                or spec.configuration_sha256 != composition.configuration_sha256
                or spec.project_fingerprint != prepared.project_fingerprint):
            if preflight:
                raise ValueError("Direct execution identity did not match prepared inputs")
            return _envelope(spec, composition, "infrastructure_error",
                (TechnicalCheck("execution_identity_bound", False),), _elapsed(monotonic, started),
                TechnicalError("execution_identity_mismatch", "Direct execution identity did not match prepared inputs."))
        if not _runtime_matches(composition):
            if preflight:
                raise ValueError("Direct execution state did not match its configuration")
            return _envelope(spec, composition, "infrastructure_error",
                (TechnicalCheck("execution_runtime_bound", False),), _elapsed(monotonic, started),
                TechnicalError("execution_runtime_mismatch", "Direct execution state did not match its configuration."))
        prepared.revalidate()
        preflight = False
        if _startup is not None:
            try:
                await _startup()
            except TimeoutError:
                return _envelope(spec, composition, "infrastructure_error",
                    (TechnicalCheck("execution_started", False),), _elapsed(monotonic, started),
                    TechnicalError("execution_startup_timeout", "Direct execution startup exceeded its time limit."))
            except Exception:
                return _envelope(spec, composition, "infrastructure_error",
                    (TechnicalCheck("execution_started", False),), _elapsed(monotonic, started),
                    TechnicalError("execution_startup_error", "Direct execution could not start."))
            # Startup awaits connector code that can change the runtime or staged
            # input. A mismatch here is still preflight, not a publishable result.
            preflight = True
            if not _runtime_matches(composition):
                raise ValueError("Direct execution state did not match its configuration")
            if _validate_started is not None:
                _validate_started()
            prepared.revalidate()
            preflight = False
        result = await composition.runner.execute(prepared.harness_request(spec.tenant_id, spec.event_id))
        runtime = composition.orchestrator.runtime
        gate = runtime.gate if runtime is not None else None
        if gate is not None:
            if result.unique_id is None or gate.logs.task_id is None:
                gate.missing.add("task_id")
            else:
                gate.check(result.unique_id == gate.logs.task_id, "lifecycle")
        try:
            analysis = LLMAnalysis.model_validate_json(result.content).model_dump(mode="json")
        except ValidationError:
            return _envelope(spec, composition, "failed", (TechnicalCheck("llm_analysis_valid", False),),
                             _elapsed(monotonic, started), TechnicalError("invalid_llm_analysis", "Final analysis did not satisfy the contract."))
        digest = hashlib.sha256(result.content.encode("utf-8")).hexdigest()
        return _envelope(spec, composition, "passed", (TechnicalCheck("llm_analysis_valid", True),),
                          _elapsed(monotonic, started), analysis=analysis, digest=digest)
    except SessionCloseFailed:
        if preflight:
            raise
        return _envelope(spec, composition, "infrastructure_error", (TechnicalCheck("session_closed", False),),
                         _elapsed(monotonic, started), TechnicalError("session_close_failed", "Session closure was not confirmed."))
    except InvalidFinalAnalysis:
        if preflight:
            raise
        return _envelope(spec, composition, "failed", (TechnicalCheck("llm_analysis_valid", False),),
                         _elapsed(monotonic, started),
                         TechnicalError("invalid_llm_analysis", "Final analysis did not satisfy the contract."))
    except (asyncio.TimeoutError, TimeoutError):
        if preflight:
            raise
        return _envelope(spec, composition, "infrastructure_error", (TechnicalCheck("execution_completed", False),),
                         _elapsed(monotonic, started), TechnicalError("execution_timeout", "Direct execution exceeded its time limit."))
    except Exception:
        if preflight or not isinstance(composition, DirectComposition):
            raise
        return _envelope(spec, composition, "infrastructure_error", (TechnicalCheck("execution_completed", False),),
                         _elapsed(monotonic, started), TechnicalError("execution_boundary_error", "Direct execution failed at a safe boundary."))


__all__ = ["DirectRunSpec", "DirectTechnicalEnvelope", "execute_direct_run"]
