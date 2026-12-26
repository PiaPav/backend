"""Benchmark-owned direct Core/Orchestrator composition."""

from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from benchmarks.benchmark_logs import bind_log_task, protect_task_logs
from benchmarks.runners.response_collector import ObservedConnector, ResponseCollector
from benchmarks.runners.run_configuration import ResolvedRunConfiguration, validate_effective_configuration
from benchmarks.runtime_telemetry import RuntimeRecorder, _elapsed
from benchmarks.stage3_gate import digest, schema_contract
from core_server.logic import orchestrator as production_orchestrator
from core_server.logic.core import Core
from core_server.logic.orchestrator import Orchestrator, log
from core_server.models.task_models import HarnessInputData, TaskInfo, TaskStatus
from core_server.interfaces.errors import InvalidHarnessInput
from harness_service.harness_runner import HarnessRunner
from llm_connector.interfaces.connector import LLMConnectorInterface
from llm_connector.logic.validator import Validator
from response_models.models import FinishReasonType, Prompt, Role, ToolData
from tools_engine.logic.engine import ToolsEngine
from tools_engine.models.analysis_context import AnalysisContext
from tools_engine.registry import TOOL_REGISTRY, ToolDefinition

_CLOSE_GRACE_SECONDS = 0.25


class InvalidFinalAnalysis(Exception):
    """Safe benchmark marker for a provider response that violates LLMAnalysis."""


class SessionCloseFailed(Exception):
    """Benchmark could not confirm closure through the connector contract."""


class _BenchmarkConnector(ObservedConnector):
    def __init__(self, connector, collector, runtime, *, timeout_seconds):
        super().__init__(connector, collector, runtime=runtime)
        self._connect_timeout_seconds = timeout_seconds
        self.failed_closes = set()

    async def connect(self, url, apikey):
        # Both limits require cooperative cancellation. The recorder sees
        # "cancelled" before the enclosing timeout converts it to TimeoutError.
        async with asyncio.timeout(self._connect_timeout_seconds):
            connected = await super().connect(url, apikey)
        if connected is False:
            raise RuntimeError("Benchmark connector rejected startup")

    async def close_session(self, session_id):
        # Do not let cleanup hide an earlier failure or external cancellation.
        try:
            async with asyncio.timeout(_CLOSE_GRACE_SECONDS):
                closed = await super().close_session(session_id)
        except Exception:
            closed = False
        if closed is not True:
            self.failed_closes.add(session_id)
        return closed


class _BenchmarkToolsEngine(ToolsEngine):
    def __init__(self, registry, runtime):
        super().__init__(registry)
        self.runtime = runtime

    async def entry_tool(self, analysis_context, name, arguments):
        started = time.monotonic_ns()
        status, result = "raised", None
        try:
            if self.runtime.gate is not None:
                self.runtime.gate.engine_request(name, arguments)
            result = await super().entry_tool(analysis_context=analysis_context, name=name, arguments=arguments)
            status = result.status if result.status in {"success", "error"} else "unknown"
            return result
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            self.runtime.tool(name, status, _elapsed(started), result)


@runtime_checkable
class ModelBoundLLMConnector(Protocol):
    """Benchmark connector contract with an immutable model identity."""

    @property
    def analyzer_model(self) -> str: ...


class BenchmarkPromptValidator(Validator):
    def __init__(self, prompt_path: Path, prompt_sha256: str,
                 registry: tuple[ToolDefinition, ...], graph_profile_id: str, metrics_profile_id: str):
        content = prompt_path.read_bytes()
        if hashlib.sha256(content).hexdigest() != prompt_sha256:
            raise ValueError("benchmark prompt SHA-256 mismatch")
        self._prompt = content.decode("utf-8")
        self._graph_profile_id = graph_profile_id
        self._metrics_profile_id = metrics_profile_id
        super().__init__(self, registry)

    def load_prompt(self) -> str: return self._prompt

    def create_start_messages(self, graph_overview: str, metrics_overview: str,
                              graph_profile_ids: list[str], metrics_profile_ids: list[str],
                              max_tool_calls: int) -> list[Prompt]:
        context = _start_context(self._graph_profile_id, self._metrics_profile_id, graph_overview,
                                 metrics_overview, graph_profile_ids, metrics_profile_ids, max_tool_calls)
        return [Prompt(role=Role.system, content=self._prompt), Prompt(role=Role.system, content=context)]


def _start_context(graph_id, metrics_id, graph, metrics, graph_ids, metrics_ids, budget):
    sections = (("TOOL-BUDGET", str(budget)), ("GRAPH-PROFILES", "\n".join(graph_ids)),
                ("METRICS-PROFILES", "\n".join(metrics_ids)), (f"GRAPH-CONTEXT:{graph_id}", graph),
                (f"METRICS-CONTEXT:{metrics_id}", metrics))
    return "".join(f"\n==={key}===\n{value}\n==={key}===\n" for key, value in sections)


class BenchmarkOrchestrator(Orchestrator):
    def __init__(self, *args, graph_profile_id: str, metrics_profile_id: str,
                 runtime: RuntimeRecorder | None = None, **kwargs):
        super().__init__(*args, **kwargs); self.graph_profile_id = graph_profile_id; self.metrics_profile_id = metrics_profile_id
        self.sessions_started = 0; self.tasks_completed = 0
        self.runtime = runtime
        self._analysis_signal = None
        self._active_calls = None

    @property
    def _gate(self):
        return None if self.runtime is None else self.runtime.gate

    async def _retry_provider(self, session, answer, unique_id, phase):
        answer = await super()._retry_provider(session, answer, unique_id, phase)
        if self.runtime is not None and phase == "analysis":
            choice = answer.choices[0]
            self._analysis_signal = (choice.finish_reason, bool(choice.message.tool_calls))
            if self._gate is not None:
                self._gate.analysis(choice)
        elif self._gate is not None and phase == "finalize":
            choice = answer.choices[0]
            self._gate.final_finish = choice.finish_reason
            self._gate.check(not choice.message.tool_calls, "final_native_tool_calls")
        return answer

    async def _execute_calls(self, unique_id, calls, analysis_context):
        if self.runtime is None:
            return await super()._execute_calls(unique_id, calls, analysis_context)
        self._active_calls = (calls, self.tasks[unique_id].count_tool_calls, self.runtime.budget_skips)
        try:
            ids = self._gate.begin_batch(calls) if self._gate is not None else None
            messages = await super()._execute_calls(unique_id, calls, analysis_context)
            if ids is not None:
                self._gate.end_batch(ids)
            return messages
        finally:
            self._active_calls = None

    def _limit_result(self, task):
        result = super()._limit_result(task)
        if self.runtime is not None and self._active_calls is not None:
            calls, initial_used, initial_skips = self._active_calls
            offset = task.count_tool_calls - initial_used + self.runtime.budget_skips - initial_skips
            self.runtime.tool(calls[offset].function.name, "budget_skipped", result=result)
        return result

    async def _finalize(self, session, unique_id: int, prior_messages: list | None = None) -> str:
        if self.runtime is not None:
            task = self.tasks[unique_id]
            iteration_limit = task.current_iteration >= self.max_iterations
            budget_limit = task.count_tool_calls >= self.max_tool_calls
            reason = "unclassified"
            if self._analysis_signal == (FinishReasonType.tool_calls, True) and prior_messages is not None:
                if budget_limit and iteration_limit:
                    reason = "tool_budget_and_iteration_limit"
                elif budget_limit:
                    reason = "tool_budget"
                elif iteration_limit:
                    reason = "iteration_limit"
            elif self._analysis_signal == (FinishReasonType.tool_calls, False) and prior_messages is None:
                reason = "empty_tool_calls"
            elif self._analysis_signal is not None and self._analysis_signal[0] == FinishReasonType.stop and prior_messages is None:
                if task.count_tool_calls:
                    reason = "model_stop"
                elif iteration_limit:
                    reason = "stop_at_iteration_limit"
            self.runtime.finalization_reason = reason
            if self._gate is not None:
                self._gate.finalizing(reason)
        try:
            return await super()._finalize(session, unique_id, prior_messages)
        except ValidationError as error:
            if error.title != "LLMAnalysis":
                raise
            if self._gate is not None:
                self._gate.logs.expected["invalid_final"] += 1
            raise InvalidFinalAnalysis("Final analysis did not satisfy the contract") from error

    async def run_task(self, data: HarnessInputData) -> str:
        with protect_task_logs(production_orchestrator.log):
            return await self._run_benchmark_task(data)

    async def _run_benchmark_task(self, data: HarnessInputData) -> str:
        bind_log_task(data.unique_id)
        self._clear_old_tasks()
        task = TaskInfo(data.unique_id, 0, self._now() + 3600, 0, TaskStatus.accept); self.tasks[data.unique_id] = task
        try:
            context = AnalysisContext(data.unique_id, data.graph_profiles, data.metrics_profiles,
                                      data.source_index_path, data.graph_fingerprint, data.project_fingerprint)
            if self.graph_profile_id not in context.graph_profiles or self.metrics_profile_id not in context.metrics_profiles:
                raise InvalidHarnessInput("Selected benchmark context profile is absent")
            graph = self._load_file(context.graph_profiles[self.graph_profile_id])
            metrics = self._load_file(context.metrics_profiles[self.metrics_profile_id])
            if self._gate is not None:
                gate = self._gate
                expected_graph = context.graph_profiles[gate.graph_id].read_text(encoding="utf-8")
                expected_metrics = context.metrics_profiles[gate.metrics_id].read_text(encoding="utf-8")
                expected = _start_context(gate.graph_id, gate.metrics_id, expected_graph, expected_metrics,
                                          sorted(context.graph_profiles), sorted(context.metrics_profiles), gate.budget)
                gate.start_contract = ((gate.prompt_digest, digest(expected)), gate.schemas)
            task.status = TaskStatus.in_processing; self.sessions_started += 1
            result = await self.run_loop(data.unique_id, graph, metrics, context)
            if isinstance(self.llm_connector, _BenchmarkConnector) and data.unique_id in self.llm_connector.failed_closes:
                raise SessionCloseFailed("Benchmark session closure was not confirmed")
            self.tasks_completed += 1
            return result
        finally:
            if isinstance(self.llm_connector, _BenchmarkConnector):
                self.llm_connector.failed_closes.discard(data.unique_id)
            if self.runtime is not None:
                self.runtime.iterations = task.current_iteration
                self.runtime.tool_calls_used = task.count_tool_calls
            task.status = TaskStatus.done


@dataclass(frozen=True, slots=True)
class DirectComposition:
    runner: HarnessRunner
    core: Core
    orchestrator: BenchmarkOrchestrator
    tools_engine: ToolsEngine
    validator: BenchmarkPromptValidator
    connector: ModelBoundLLMConnector
    registry: tuple[ToolDefinition, ...]
    configuration_id: str
    configuration_sha256: str
    graph_profile_id: str
    metrics_profile_id: str
    toolset_id: str
    tools: tuple[str, ...]
    tool_budget: int
    max_iterations: int
    max_start_context_size: int
    max_provider_retries: int
    timeout_seconds: float
    analyzer_model: str


async def build_direct_composition(resolved: ResolvedRunConfiguration, *, connector: LLMConnectorInterface,
                                    api_key: str, concurrency: int = 1,
                                    collector: ResponseCollector | None = None) -> DirectComposition:
    composition = _compose_direct(resolved, connector=connector, concurrency=concurrency, collector=collector)
    await composition.core.start(resolved.provider_url, api_key)
    return composition


def _compose_direct(resolved: ResolvedRunConfiguration, *, connector: LLMConnectorInterface,
                    concurrency: int = 1, collector: ResponseCollector | None = None,
                    runtime: RuntimeRecorder | None = None) -> DirectComposition:
    validate_effective_configuration(resolved)
    if not isinstance(connector, LLMConnectorInterface):
        raise TypeError("connector must implement LLMConnectorInterface")
    if not isinstance(connector, ModelBoundLLMConnector):
        raise TypeError("direct connector must expose an analyzer model identity")
    connector_model = connector.analyzer_model
    if type(connector_model) is not str or connector_model != resolved.analyzer_model:
        raise ValueError("direct connector analyzer model does not match configuration")
    if not resolved.tools or len(set(resolved.tools)) != len(resolved.tools):
        raise ValueError("toolset must be non-empty and contain no duplicates")
    definitions = {item.name.value: item for item in TOOL_REGISTRY}
    if any(name not in definitions for name in resolved.tools): raise ValueError("toolset contains an unknown tool")
    registry = tuple(definitions[name] for name in resolved.tools)
    validator = BenchmarkPromptValidator(resolved.prompt_path, resolved.prompt_sha256, registry,
                                          resolved.graph_profile_id, resolved.metrics_profile_id)
    if runtime is not None and runtime.gate is not None:
        runtime.gate.prompt_digest = bytes.fromhex(resolved.prompt_sha256)
        runtime.gate.schemas = schema_contract([
            ToolData.model_validate_json(item.schema_path.read_text(encoding="utf-8")) for item in registry
        ])
    engine = ToolsEngine(registry) if runtime is None else _BenchmarkToolsEngine(registry, runtime)
    effective_connector = _BenchmarkConnector(
        connector, collector, runtime, timeout_seconds=resolved.limits.timeout_seconds,
    )
    orchestrator = BenchmarkOrchestrator(effective_connector, engine, validator,
        max_tool_calls=resolved.tool_budget, max_iterations=resolved.limits.max_iterations,
        max_start_context_size=resolved.limits.max_start_context_size,
        max_provider_retries=resolved.limits.max_provider_retries,
        graph_profile_id=resolved.graph_profile_id, metrics_profile_id=resolved.metrics_profile_id, runtime=runtime)
    core = Core(orchestrator)
    runner = HarnessRunner(core, concurrency=concurrency, timeout_seconds=resolved.limits.timeout_seconds)
    return DirectComposition(
        runner, core, orchestrator, engine, validator, effective_connector, registry,
        resolved.configuration_id, resolved.configuration_sha256,
        resolved.graph_profile_id, resolved.metrics_profile_id,
        resolved.toolset_id, tuple(resolved.tools), resolved.tool_budget,
        resolved.limits.max_iterations, resolved.limits.max_start_context_size,
        resolved.limits.max_provider_retries, resolved.limits.timeout_seconds,
        resolved.analyzer_model,
    )


__all__ = ["BenchmarkOrchestrator", "BenchmarkPromptValidator", "DirectComposition",
           "InvalidFinalAnalysis", "ModelBoundLLMConnector", "build_direct_composition"]
