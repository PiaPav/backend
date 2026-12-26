"""Resolve immutable, reproducible benchmark run configurations."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from benchmarks.artifacts import StagedArtifactBundle
from benchmarks.config import BenchmarkConfig, LimitsConfig, VariantConfig


def _ordered_union(first: tuple[str, ...], extra: str) -> tuple[str, ...]:
    return first if extra in first else (*first, extra)


def _replace_context_profile(required: tuple[str, ...], baseline_profile: str,
                             selected_profile: str) -> tuple[str, ...]:
    mandatory = tuple(dict.fromkeys(
        profile for profile in required if profile != baseline_profile))
    return _ordered_union(mandatory, selected_profile)


def _freeze_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    frozen: dict[str, object] = {}
    for key, item in value.items():
        if isinstance(item, Mapping):
            frozen[key] = _freeze_mapping(item)
        elif isinstance(item, list):
            frozen[key] = tuple(item)
        else:
            frozen[key] = item
    return MappingProxyType(frozen)


def _strict_json(value: object, context: str = "canonical_payload") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(f"{context} contains a non-string mapping key")
            _strict_json(item, f"{context}.{key}")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _strict_json(item, context)
    elif value is None or type(value) in (str, bool, int):
        return
    elif type(value) is float and math.isfinite(value):
        return
    else:
        raise ValueError(f"{context} is not finite JSON data")


def _json_plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _json_plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_plain(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class ResolvedRunConfiguration:
    configuration_id: str
    baseline_configuration_id: str
    baseline_schema_version: int
    configuration_version: str
    variants_schema_version: int
    variants_version: str
    models_schema_version: int
    models_version: str
    repeats: int
    analyzer_id: str
    analyzer_model: str
    provider_url: str
    api_key_env: str
    prompt_path: Path
    prompt_version: str
    prompt_sha256: str
    context_id: str
    graph_profile_id: str
    metrics_profile_id: str
    toolset_id: str
    tools: tuple[str, ...]
    tool_budget: int
    limits: LimitsConfig
    temperature: float | None
    temperature_status: str
    required_graph_profiles: tuple[str, ...]
    required_metrics_profiles: tuple[str, ...]
    canonical_payload: Mapping[str, object]
    configuration_sha256: str


def validate_effective_configuration(resolved: ResolvedRunConfiguration) -> bytes:
    """Verify the canonical digest and every resolved field consumed by a run."""
    if not isinstance(resolved, ResolvedRunConfiguration):
        raise TypeError("resolved must be a ResolvedRunConfiguration")
    payload = resolved.canonical_payload
    _strict_json(payload)
    try:
        analyzer = payload["analyzer"]
        provider = analyzer["provider"]  # type: ignore[index]
        pricing = provider["pricing"]  # type: ignore[index]
    except (KeyError, TypeError) as error:
        raise ValueError("canonical payload has an invalid analyzer identity") from error
    expected: dict[str, object] = {
        "configuration": {
            "id": resolved.configuration_id, "baseline_id": resolved.baseline_configuration_id,
            "schema_version": resolved.baseline_schema_version, "version": resolved.configuration_version,
            "variants_schema_version": resolved.variants_schema_version,
            "variants_version": resolved.variants_version,
            "models_schema_version": resolved.models_schema_version,
            "models_version": resolved.models_version,
        },
        "repeats": resolved.repeats,
        "analyzer": {"id": resolved.analyzer_id, "model": resolved.analyzer_model,
                     "provider": {"url": resolved.provider_url, "api_key_env": resolved.api_key_env,
                                  "pricing": pricing}},
        "prompt": {"version": resolved.prompt_version, "sha256": resolved.prompt_sha256},
        "context": {"id": resolved.context_id, "graph_profile_id": resolved.graph_profile_id,
                    "metrics_profile_id": resolved.metrics_profile_id},
        "toolset": {"id": resolved.toolset_id, "tools": list(resolved.tools)},
        "tool_budget": resolved.tool_budget,
        "limits": {"max_tool_calls": resolved.limits.max_tool_calls,
                   "max_iterations": resolved.limits.max_iterations,
                   "max_start_context_size": resolved.limits.max_start_context_size,
                   "max_provider_retries": resolved.limits.max_provider_retries,
                   "timeout_seconds": resolved.limits.timeout_seconds},
        "temperature": resolved.temperature, "temperature_status": resolved.temperature_status,
        "required_profiles": {"graph": list(resolved.required_graph_profiles),
                              "metrics": list(resolved.required_metrics_profiles)},
    }
    if _json_plain(payload) != expected:
        raise ValueError("canonical payload does not match resolved run configuration")
    try:
        canonical = json.dumps(_json_plain(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                               allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as error:
        raise ValueError("canonical payload is not serializable JSON") from error
    if hashlib.sha256(canonical).hexdigest() != resolved.configuration_sha256:
        raise ValueError("resolved configuration SHA-256 mismatch")
    return canonical


def _variant(config: BenchmarkConfig, configuration_id: str) -> VariantConfig | None:
    if any(item.id == config.baseline.configuration_id for item in config.variants.variants):
        raise ValueError("benchmark variant ID conflicts with the baseline configuration ID")
    if configuration_id == config.baseline.configuration_id:
        return None
    matches = [item for item in config.variants.variants if item.id == configuration_id]
    if len(matches) != 1:
        raise ValueError(f"unknown benchmark configuration ID: {configuration_id}")
    variant = matches[0]
    changed = sum(value is not None for value in (variant.tool_budget, variant.toolset, variant.context))
    if changed != 1:
        raise ValueError(f"benchmark variant {variant.id} must change exactly one factor")
    return variant


def resolve_run_configuration(config: BenchmarkConfig, configuration_id: str) -> ResolvedRunConfiguration:
    """Resolve baseline inheritance and produce a canonical non-secret run specification."""
    baseline = config.baseline
    followup = config.followups.followups.get(configuration_id)
    variant = None if followup is not None else _variant(config, configuration_id)
    context_id = baseline.context if variant is None or variant.context is None else variant.context
    toolset_id = baseline.toolset if variant is None or variant.toolset is None else variant.toolset
    context = config.variants.contexts.get(context_id)
    baseline_context = config.variants.contexts.get(baseline.context)
    tools = config.variants.toolsets.get(toolset_id)
    baseline_tools = config.variants.toolsets.get(baseline.toolset)
    model = config.models.models.get(baseline.model)
    if (context is None or baseline_context is None or tools is None or baseline_tools is None or
            model is None):
        raise ValueError("run configuration references an unknown model, context, or toolset")
    changes_effective_value = variant is None or (
        (variant.tool_budget is not None and variant.tool_budget != baseline.limits.max_tool_calls) or
        (variant.toolset is not None and tuple(tools) != tuple(baseline_tools)) or
        (variant.context is not None and context != baseline_context)
    )
    if not changes_effective_value:
        raise ValueError(f"benchmark variant {variant.id} must change exactly one factor")
    tool_budget = (variant.tool_budget if variant is not None else None) or baseline.limits.max_tool_calls
    if tool_budget > baseline.limits.max_tool_calls:
        raise ValueError("run configuration tool budget exceeds the baseline limit")
    repeats = followup.repeats if followup is not None else (baseline.repeats if variant is None else variant.repeats)
    configuration_version = (followup.configuration_version if followup is not None
                             else baseline.configuration_version)
    prompt = followup.prompt if followup is not None else baseline.prompt
    required_graph = _replace_context_profile(
        baseline.required_graph_profiles, baseline_context.graph_profile, context.graph_profile)
    required_metrics = _replace_context_profile(
        baseline.required_metrics_profiles, baseline_context.metrics_profile, context.metrics_profile)

    payload: dict[str, object] = {
        "configuration": {
            "id": configuration_id, "baseline_id": baseline.configuration_id,
            "schema_version": baseline.schema_version, "version": configuration_version,
            "variants_schema_version": config.variants.schema_version,
            "variants_version": config.variants.variants_version,
            "models_schema_version": config.models.schema_version,
            "models_version": config.models.models_version,
        },
        "repeats": repeats,
        "analyzer": {"id": baseline.model, "model": model.model,
                     "provider": {"url": model.url, "api_key_env": model.api_key_env, "pricing": model.pricing}},
        "prompt": {"version": prompt.version, "sha256": prompt.sha256},
        "context": {"id": context_id, "graph_profile_id": context.graph_profile,
                    "metrics_profile_id": context.metrics_profile},
        "toolset": {"id": toolset_id, "tools": list(tools)},
        "tool_budget": tool_budget,
        "limits": {
            "max_tool_calls": baseline.limits.max_tool_calls,
            "max_iterations": baseline.limits.max_iterations,
            "max_start_context_size": baseline.limits.max_start_context_size,
            "max_provider_retries": baseline.limits.max_provider_retries,
            "timeout_seconds": baseline.limits.timeout_seconds,
        },
        "temperature": baseline.temperature,
        "temperature_status": baseline.temperature_status,
        "required_profiles": {"graph": list(required_graph), "metrics": list(required_metrics)},
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()
    return ResolvedRunConfiguration(
        configuration_id, baseline.configuration_id, baseline.schema_version, configuration_version,
        config.variants.schema_version, config.variants.variants_version, config.models.schema_version,
        config.models.models_version, repeats, baseline.model, model.model, model.url, model.api_key_env,
        prompt.path, prompt.version, prompt.sha256, context_id,
        context.graph_profile, context.metrics_profile, toolset_id, tuple(tools), tool_budget, baseline.limits,
        baseline.temperature, baseline.temperature_status, required_graph, required_metrics,
        _freeze_mapping(payload), digest,
    )


def validate_required_profiles(resolved: ResolvedRunConfiguration,
                               staged_bundle: StagedArtifactBundle) -> None:
    """Reject a staged bundle unless every exact effective profile ID is present."""
    missing_graph = [item for item in resolved.required_graph_profiles
                     if item not in staged_bundle.graph_artifacts]
    missing_metrics = [item for item in resolved.required_metrics_profiles
                       if item not in staged_bundle.metrics_artifacts]
    if missing_graph or missing_metrics:
        details = []
        if missing_graph:
            details.append(f"graph={missing_graph!r}")
        if missing_metrics:
            details.append(f"metrics={missing_metrics!r}")
        raise ValueError("staged bundle lacks required profiles: " + ", ".join(details))


__all__ = ["ResolvedRunConfiguration", "resolve_run_configuration", "validate_effective_configuration",
           "validate_required_profiles"]
