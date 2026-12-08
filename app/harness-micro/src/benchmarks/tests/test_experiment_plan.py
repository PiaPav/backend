import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest

from benchmarks.config import load_config
from benchmarks.experiment_plan import bind_runs, build_plan, coverage
from benchmarks.project import load_project
from benchmarks.runners.run_configuration import resolve_run_configuration


@pytest.fixture(scope="module")
def inputs():
    root = Path(__file__).resolve().parents[1] / "projects"
    return load_config(), [load_project(path.parent) for path in root.glob("*/benchmark.yml")]


def test_plan_matrix_and_effective_identities(inputs):
    config, projects = inputs
    plan = build_plan(config, projects)
    slots = plan["slots"]
    assert plan["schema_version"] == 1
    assert len(slots) == 156
    assert plan == json.loads(json.dumps(plan))
    reordered = replace(config, variants=replace(
        config.variants, variants=tuple(reversed(config.variants.variants))))
    assert plan == build_plan(reordered, reversed(projects))
    baseline = config.baseline.configuration_id
    assert all(slot["configuration_id"] == baseline for slot in slots[:30])
    cards = {card.project_id: card for card in projects}
    variants = {variant.id: variant for variant in config.variants.variants}
    counts = Counter()
    for slot in slots:
        project, configuration = slot["project_id"], slot["configuration_id"]
        card = cards[project]
        resolved = resolve_run_configuration(config, configuration)
        assert slot["project_version"] == card.project_version
        assert slot["project_sha256"] == card.project_sha256
        assert slot["configuration_sha256"] == resolved.configuration_sha256
        expected_factor = None if configuration == baseline else next(
            name for name in ("tool_budget", "toolset", "context")
            if getattr(variants[configuration], name) is not None)
        assert slot["factor"] == expected_factor
        counts[project, configuration, slot["repeat"]] += 1
    assert counts == Counter((project, configuration, repeat)
                             for project in cards for configuration in (baseline, *variants)
                             for repeat in range(1, 6 if configuration == baseline else 4))
    assert all(slot["configuration_id"] != "followup-single-location" for slot in slots)


def test_plan_rejects_context_alias_with_no_effect(inputs):
    config, projects = inputs
    variant = next(item for item in config.variants.variants if item.context is not None)
    contexts = dict(config.variants.contexts)
    contexts[variant.context] = contexts[config.baseline.context]
    altered = replace(config, variants=replace(config.variants, contexts=contexts))
    with pytest.raises(ValueError, match="exactly one factor"):
        build_plan(altered, projects)


def test_partial_coverage_retains_failed_run(inputs):
    plan = build_plan(*inputs)
    first, second, third, *remaining = plan["slots"]
    passed = dict(first, technical_result=dict(status="passed"))
    failed = dict(second, technical_result=dict(status="failed"))
    infra = dict(third, technical_result=dict(status="infrastructure_error"))
    bound = bind_runs(plan, iter([failed, infra, passed]))
    assert bound[first["project_id"], first["configuration_id"], first["repeat"]] is passed
    assert bound[second["project_id"], second["configuration_id"], second["repeat"]] is failed
    assert coverage(plan, bound) == {
        "planned": 156, "present": 3, "passed": 1, "failed": 2, "missing": 153,
        "missing_slots": remaining,
        "failed_slots": [dict(second, status="failed"), dict(third, status="infrastructure_error")],
    }


def test_bind_rejects_duplicate_and_unplanned_slots(inputs):
    plan = build_plan(*inputs)
    run = dict(plan["slots"][0], technical_result=dict(status="passed"))
    with pytest.raises(ValueError, match="duplicate run slot"):
        bind_runs(plan, [run, dict(run)])
    with pytest.raises(ValueError, match="unplanned run slot"):
        bind_runs(plan, [dict(run, repeat=6)])


@pytest.mark.parametrize("field", ["project_version", "project_sha256", "configuration_sha256"])
def test_bind_rejects_identity_mismatch(inputs, field):
    plan = build_plan(*inputs)
    run = dict(plan["slots"][0], technical_result=dict(status="passed"))
    run[field] = "different"
    with pytest.raises(ValueError, match=field):
        bind_runs(plan, [run])
