"""Offline Stage 3 experiment matrix and run coverage."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from benchmarks.config import BenchmarkConfig
from benchmarks.project import ProjectOracle
from benchmarks.runners.run_configuration import ResolvedRunConfiguration, resolve_run_configuration

SlotKey = tuple[str, str, int]
_IDENTITY_FIELDS = ("project_version", "project_sha256", "configuration_sha256")


def _effective_factors(resolved: ResolvedRunConfiguration) -> dict:
    payload = dict(resolved.canonical_payload)
    configuration = dict(payload.pop("configuration"))
    configuration.pop("id")
    payload["configuration"] = configuration
    payload.pop("repeats")
    payload["context"] = (resolved.graph_profile_id, resolved.metrics_profile_id,
                          payload.pop("required_profiles"))
    payload["toolset"] = resolved.tools
    return payload


def build_plan(config: BenchmarkConfig, projects: Iterable[ProjectOracle]) -> dict:
    """Return the JSON-ready 156-slot plan without loading files or running anything.

    Configurations are baseline-first, then sorted by ID. Within each
    configuration, projects are sorted by ID and repeats are one-based.
    """
    cards = sorted(projects, key=lambda card: card.project_id)
    if len(cards) != 6 or len({card.project_id for card in cards}) != 6:
        raise ValueError("experiment requires six distinct project IDs")

    baseline_id = config.baseline.configuration_id
    variant_ids = sorted(variant.id for variant in config.variants.variants)
    if len(variant_ids) != 7 or len({baseline_id, *variant_ids}) != 8:
        raise ValueError("experiment requires seven distinct variant IDs separate from the baseline")
    baseline = resolve_run_configuration(config, baseline_id)
    if baseline.repeats != 5:
        raise ValueError("experiment baseline requires five repeats")

    base_factors = _effective_factors(baseline)
    configurations = [(baseline, None)]
    for variant_id in variant_ids:
        resolved = resolve_run_configuration(config, variant_id)
        if resolved.repeats != 3:
            raise ValueError(f"experiment variant {variant_id} requires three repeats")
        factors = _effective_factors(resolved)
        changed = {key for key in base_factors if factors[key] != base_factors[key]}
        if len(changed) != 1 or not changed <= {"context", "toolset", "tool_budget"}:
            raise ValueError(f"experiment variant {variant_id} must change exactly one effective factor")
        configurations.append((resolved, changed.pop()))

    return {"schema_version": 1, "slots": [
        {"project_id": card.project_id, "project_version": card.project_version,
         "project_sha256": card.project_sha256, "configuration_id": resolved.configuration_id,
         "configuration_sha256": resolved.configuration_sha256, "repeat": repeat, "factor": factor}
        for resolved, factor in configurations
        for card in cards
        for repeat in range(1, resolved.repeats + 1)
    ]}


def _slot_key(row: Mapping) -> SlotKey:
    return row["project_id"], row["configuration_id"], row["repeat"]


def bind_runs(plan: dict, runs: Iterable[dict]) -> dict[SlotKey, dict]:
    """Bind validated run envelopes to planned slots, retaining original dictionaries."""
    if plan["schema_version"] != 1:
        raise ValueError("unsupported experiment plan schema version")
    expected = {}
    for slot in plan["slots"]:
        key = _slot_key(slot)
        if key in expected:
            raise ValueError(f"duplicate planned slot: {key!r}")
        expected[key] = slot

    bound = {}
    for run in runs:
        key = _slot_key(run)
        if key not in expected:
            raise ValueError(f"unplanned run slot: {key!r}")
        if key in bound:
            raise ValueError(f"duplicate run slot: {key!r}")
        mismatches = [field for field in _IDENTITY_FIELDS if run[field] != expected[key][field]]
        if mismatches:
            raise ValueError(f"run identity mismatch for {key!r}: {', '.join(mismatches)}")
        bound[key] = run
    return bound


def coverage(plan: dict, bound: Mapping[SlotKey, dict]) -> dict:
    """Summarize bindings from bind_runs; non-passing runs still count as present."""
    missing_slots = []
    failed_slots = []
    passed = 0
    for slot in plan["slots"]:
        key = _slot_key(slot)
        if key not in bound:
            missing_slots.append(dict(slot))
        elif bound[key]["technical_result"]["status"] == "passed":
            passed += 1
        else:
            failed_slots.append(dict(slot, status=bound[key]["technical_result"]["status"]))
    return {"planned": len(plan["slots"]), "present": passed + len(failed_slots),
            "passed": passed, "failed": len(failed_slots), "missing": len(missing_slots),
            "missing_slots": missing_slots, "failed_slots": failed_slots}
