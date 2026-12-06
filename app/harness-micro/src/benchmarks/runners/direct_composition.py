"""Benchmark-owned direct Core/Orchestrator composition."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import ValidationError

from benchmarks.runners.response_collector import ObservedConnector, ResponseCollector
from benchmarks.runners.run_configuration import ResolvedRunConfiguration, validate_effective_configuration
from core_server.logic.core import Core
from core_server.logic.orchestrator import Orchestrator, log
from core_server.models.task_models import HarnessInputData, TaskInfo, TaskStatus
from core_server.interfaces.errors import InvalidHarnessInput
from harness_service.harness_runner import HarnessRunner
from llm_connector.interfaces.connector import LLMConnectorInterface
from llm_connector.logic.validator import Validator
from response_models.models import Prompt, Role
from tools_engine.logic.engine import ToolsEngine
from tools_engine.models.analysis_context import AnalysisContext
from tools_engine.registry import TOOL_REGISTRY, ToolDefinition


class InvalidFinalAnalysis(Exception):
    """Safe benchmark marker for a provider response that violates LLMAnalysis."""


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
        graph_catalog = "\n".join(graph_profile_ids)
        metrics_catalog = "\n".join(metrics_profile_ids)
        context = (f"\n===TOOL-BUDGET===\n{max_tool_calls}\n===TOOL-BUDGET===\n"
                   f"\n===GRAPH-PROFILES===\n{graph_catalog}\n===GRAPH-PROFILES===\n"
                   f"\n===METRICS-PROFILES===\n{metrics_catalog}\n===METRICS-PROFILES===\n"
                   f"\n===GRAPH-CONTEXT:{self._graph_profile_id}===\n{graph_overview}\n===GRAPH-CONTEXT:{self._graph_profile_id}===\n"
                   f"\n===METRICS-CONTEXT:{self._metrics_profile_id}===\n{metrics_overview}\n===METRICS-CONTEXT:{self._metrics_profile_id}===\n")
        return [Prompt(role=Role.system, content=self._prompt), Prompt(role=Role.system, content=context)]


class BenchmarkOrchestrator(Orchestrator):
    def __init__(self, *args, graph_profile_id: str, metrics_profile_id: str, **kwargs):
        super().__init__(*args, **kwargs); self.graph_profile_id = graph_profile_id; self.metrics_profile_id = metrics_profile_id
        self.sessions_started = 0; self.tasks_completed = 0

    async def _finalize(self, session, unique_id: int, prior_messages: list | None = None) -> str:
        try:
            return await super()._finalize(session, unique_id, prior_messages)
        except ValidationError as error:
            if error.title != "LLMAnalysis":
                raise
            raise InvalidFinalAnalysis("Final analysis did not satisfy the contract") from error

    async def run_task(self, data: HarnessInputData) -> str:
        self._clear_old_tasks()
        task = TaskInfo(data.unique_id, 0, self._now() + 3600, 0, TaskStatus.accept); self.tasks[data.unique_id] = task
        try:
            context = AnalysisContext(data.unique_id, data.graph_profiles, data.metrics_profiles,
                                      data.source_index_path, data.graph_fingerprint, data.project_fingerprint)
            if self.graph_profile_id not in context.graph_profiles or self.metrics_profile_id not in context.metrics_profiles:
                raise InvalidHarnessInput("Selected benchmark context profile is absent")
            graph = self._load_file(context.graph_profiles[self.graph_profile_id])
            metrics = self._load_file(context.metrics_profiles[self.metrics_profile_id])
            task.status = TaskStatus.in_processing; self.sessions_started += 1
            result = await self.run_loop(data.unique_id, graph, metrics, context)
            self.tasks_completed += 1
            return result
        finally:
            task.status = TaskStatus.done
            await log.flush_async()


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
    engine = ToolsEngine(registry)
    effective_connector = ObservedConnector(connector, collector) if collector is not None else connector
    orchestrator = BenchmarkOrchestrator(effective_connector, engine, validator,
        max_tool_calls=resolved.tool_budget, max_iterations=resolved.limits.max_iterations,
        max_start_context_size=resolved.limits.max_start_context_size,
        max_provider_retries=resolved.limits.max_provider_retries,
        graph_profile_id=resolved.graph_profile_id, metrics_profile_id=resolved.metrics_profile_id)
    core = Core(orchestrator); await core.start(resolved.provider_url, api_key)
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
