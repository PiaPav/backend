import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.evaluators.judge import consensus
from benchmarks.evaluators.matcher import DIAGNOSTIC_MATCHER_VERSION
from benchmarks.project import Evidence, ExpectedFinding, ProjectOracle, RequiredData
from benchmarks.reports.build_report import _mvp_outcome, build_report, render_json
from benchmarks.reports import build_report as build_report_module
from benchmarks.run_result import build_run_result
from benchmarks.saved_judging import ORACLE_KEYS, RUBRIC_KEYS, SCOPE_KEYS
from benchmarks.tests.test_stage3_result import inputs  # noqa: F401 - shared fixture


def _project(name, severities=(), *, graph=False):
    findings = tuple(
        ExpectedFinding(f"ISSUE-{i:03d}", "test", "low", severity, (f"file{i}.py",), Evidence((), ()),
                        (f"fixture issue {i}",), RequiredData(graph, False, False), ())
        for i, severity in enumerate(severities, 1)
    )
    return ProjectOracle(1, name, "1.0.0", "fixture", findings, "review", Path(name),
                         hashlib.sha256(name.encode()).hexdigest())


def _slot(project, config, repeat=1):
    return dict(project_id=project.project_id, project_version=project.project_version,
                project_sha256=project.project_sha256, configuration_id=config, repeat=repeat,
                configuration_sha256=hashlib.sha256(config.encode()).hexdigest())


@pytest.fixture
def artifact(inputs):
    template = build_run_result(*inputs)

    def make(slot, decisions, **kwargs):
        return _artifact(template, slot, decisions, **kwargs)

    return make


def _artifact(template, slot, decisions, *, status="passed", location=2, counts=(0, 0, 0),
               partial=False, error_vote=False, error_vote_indices=(), required_graph=False,
               matcher_version=None, mode="fixture"):
    identity = f'{slot["project_id"]}-{slot["configuration_id"]}-{slot["repeat"]}'
    candidates = [dict(finding_index=index, expected_issue_ids=[issue] if issue else [])
                  for index, (issue, _) in enumerate(decisions)]
    error = None if status == "passed" else dict(type="execution_error", message="fixture failed")
    run = dict(template, **slot, run_id=identity, technical_result=dict(status=status, checks=[], error=error),
               judge_config=dict(template["judge_config"], evaluations_per_finding=len(counts)),
               llm_analysis=dict(issues=[dict(template["llm_analysis"]["issues"][0],
                                             title=f"fixture issue {int(issue[6:])}" if issue else "unmatched",
                                             location=f"file{int(issue[6:])}.py" if issue else None)
                                         for issue, _ in decisions],
                                 strengths=[]) if status == "passed" else None,
               deterministic_evaluation=dict(checks=[], candidate_matches=candidates, violations=[])
               if status == "passed" else None,
               usage=dict(template["usage"], total_tokens=9),
               timings=dict(template["timings"], deterministic_seconds=0))
    raw = json.dumps(run, indent=1).encode() + b"\n"
    digest = hashlib.sha256(raw).hexdigest()
    findings, queue = [], []
    for index, (issue, score) in enumerate(decisions):
        result = dict(verdict=("partial" if partial else "confirmed") if issue else "unsupported",
                      matched_issue_id=issue, category_score=2, location_score=location, evidence_score=score,
                      severity_score=2, recommendation_score=2, confidence=1, unsupported_claims=[])
        evaluations = [dict(finding_index=index, evaluation_repeat=repeat, status="completed", result=dict(result),
                            unsupported_claim_count=n) for repeat, n in enumerate(counts, 1)]
        if error_vote or index in error_vote_indices:
            evaluations[0] = dict(finding_index=index, evaluation_repeat=1, status="judge_error",
                                  result=None, reason="fixture_evaluation_failed")
        decision = consensus(evaluations, run["judge_config"]["confidence_threshold"], len(counts))
        findings.append(dict(candidates[index], status="judged", evaluations=evaluations, consensus=asdict(decision),
                              evidence=dict(source=dict(status="missing", reason="outside_effective_scope"),
                                            graph=dict(status="missing", reason="not_replayed"),
                                            metrics=dict(status="missing", reason="not_replayed"))))
        if matcher_version == DIAGNOSTIC_MATCHER_VERSION:
            findings[-1]["matcher_diagnostics"] = {
                "suggested_issue_ids": candidates[index]["expected_issue_ids"],
                "violation_codes": [], "global_violation_codes": [], "checks": [],
            }
        reasons = (["unresolved_consensus"] if decision.requires_human_review else []) + (
            ["required_graph_missing"] if required_graph else [])
        if reasons:
            queue.append(dict(candidates[index], reasons=reasons))
    judge = dict(schema_version=1, run_id=identity, run_sha256=digest, mode=mode, findings=findings,
                 oracle={key: run[key] for key in ORACLE_KEYS},
                 rubric={key: run["judge_config"][key] for key in RUBRIC_KEYS},
                  effective_scope=dict({key: run[key] for key in SCOPE_KEYS}, tools=[],
                                       graph_profile_id="fixture", metrics_profile_id="fixture",
                                       source_access_configured=False), reviewer_queue=queue)
    if matcher_version is not None:
        judge["matcher_version"] = matcher_version
    if mode == "live":
        judge["schema_version"] = 2
        judge["judge_config"] = dict(run["judge_config"])
    return raw, judge, raw


def test_pooled_fixture_math_and_stable_replay(tmp_path, artifact):
    defect, clean = _project("defect", ("medium", "low", "low")), _project("clean_project")
    baseline, baseline_clean, variant, variant_clean = [
        _slot(project, config) for config in ("baseline", "variant") for project in (defect, clean)
    ]
    slots = [baseline, baseline_clean, variant, variant_clean]
    plan = dict(schema_version=1, slots=slots)
    inputs = [
        artifact(baseline, [("ISSUE-001", 3)]),
        artifact(baseline_clean, []),
        artifact(variant, [("ISSUE-001", 2), ("ISSUE-001", 1), ("ISSUE-001", 1),
                           ("ISSUE-002", 1), (None, 3)], location=1),
        artifact(variant_clean, [(None, 3)]),
    ]
    runs, judges, raw = zip(*inputs)
    report = build_report(plan, [defect, clean], runs, judges)
    base = report["configurations"]["baseline"]["quality"]
    other = report["configurations"]["variant"]["quality"]
    assert base["recall"] == .5
    assert base["q"] == pytest.approx(.775)  # .45 * .5 + .55
    assert other["recall"] == .75  # (2 + 1) / (2 + 1 + 1), not inflated by duplicates
    assert other["precision"] == pytest.approx(4 / 6)
    assert other["unsupported_proxy"] == pytest.approx(2 / 6)
    assert other["clean_fp_rate"] == 1
    assert other["scores"]["evidence_score"] == pytest.approx(5 / 18)
    assert other["scores"]["location_score"] == pytest.approx(4 / 12)
    assert other["scores"]["recommendation_score"] == other["scores"]["severity_score"] == 4 / 6
    assert other["q"] == pytest.approx(.6125)  # .45*3/4 + .25*4/6 + .15*5/18 + .10*4/12 + .05*4/6
    variant_report = report["configurations"]["variant"]
    assert variant_report["detection_by_issue"]["defect"]["ISSUE-001"] == dict(
        assessed_runs=1, detected_runs=1, detection_rate=1)
    assert variant_report["per_run_q"]["median"] == pytest.approx(.6675)
    assert variant_report["per_run_q"]["spread"] == 0
    assert report["baseline_deltas"]["variant"]["q"] == pytest.approx(-.1625)
    assert report["selection"] is report["recommendation"] is None
    usage = report["configurations"]["variant"]["analyzer_usage"]
    assert usage["cost"] is None
    assert usage["tokens"]["total_tokens"] == dict(observed_runs=2, observed_total=18)

    run_path, judge_path = tmp_path / "run.json", tmp_path / "judge.json"
    run_path.write_bytes(raw[0])
    judge_path.write_text(json.dumps(judges[0]), encoding="utf-8")
    reordered = build_report(dict(schema_version=1, slots=slots[::-1]), [clean, defect],
                             [*reversed(runs[1:]), run_path], [*reversed(judges[1:]), judge_path])
    assert render_json(report) == render_json(reordered)
    assert json.loads(render_json(report)) == report
    run_path.write_bytes(raw[0] + b" ")
    with pytest.raises(ValueError, match="run-byte hash"):
        build_report(plan, [defect, clean], [run_path], [judge_path])


def test_incomplete_coverage_and_empty_defective_run(artifact):
    defect = _project("defect", ("critical",))
    slots = [_slot(defect, "baseline", repeat) for repeat in range(1, 7)]
    run_empty, _, _ = artifact(slots[0], [])
    run_unknown, judge, _ = artifact(slots[1], [("ISSUE-001", 3)], error_vote=True)
    run_failed, _, _ = artifact(slots[2], [], status="failed")
    run_missing_judge, _, _ = artifact(slots[3], [("ISSUE-001", 3)])
    run_confirmed, confirmed, _ = artifact(slots[4], [("ISSUE-001", 3)])
    report = build_report(dict(schema_version=1, slots=slots), [defect],
                          [run_empty, run_unknown, run_failed, run_missing_judge, run_confirmed],
                          [judge, confirmed])["configurations"]["baseline"]
    assert report["technical"] == dict(planned=6, observed=5, passed=4,
                                       status_counts=dict(passed=4, failed=1, infrastructure_error=0), missing=1,
                                       artifact_coverage=5 / 6, success_rate=4 / 5)
    assert report["adjudication"] == dict(eligible=4, judge_artifacts=2, assessed=2, coverage=.5)
    assert [row["quality_status"] for row in report["slots"]] == [
        "assessed", "incomplete_judge", "technical_nonpass", "missing_judge", "assessed", "missing_run"
    ]
    assert report["quality"]["counts"]["expected_weight"] == 8
    assert report["quality"]["recall"] == .5
    assert report["quality"]["q"] == pytest.approx(.775)  # no clean cohort needed


def test_rejects_duplicate_and_unbound_artifacts(artifact):
    defect = _project("defect", ("high", "low"))
    slot = _slot(defect, "baseline")
    plan = dict(schema_version=1, slots=[slot])
    run, judge, _ = artifact(slot, [("ISSUE-001", 3)])
    with pytest.raises(ValueError, match="duplicate slot"):
        build_report(dict(plan, slots=[slot, slot]), [defect], [])
    with pytest.raises(ValueError, match="duplicate run"):
        build_report(plan, [defect], [run, run])
    with pytest.raises(ValueError, match="run identity mismatch"):
        build_report(plan, [defect], [json.dumps(dict(json.loads(run), project_version="2.0.0")).encode()])
    with pytest.raises(ValueError, match="duplicate or unbound judge"):
        build_report(plan, [defect], [run], [judge, judge])
    with pytest.raises(ValueError, match="finding_index"):
        build_report(plan, [defect], [run], [dict(judge, findings=judge["findings"] * 2)])
    judge["findings"][0]["consensus"]["matched_issue_id"] = "ISSUE-002"
    with pytest.raises(ValueError, match="consensus"):
        build_report(plan, [defect], [run], [judge])


@pytest.mark.parametrize("matcher_version", [1, 2, 3])
def test_replays_explicit_v1_v2_v3_sidecars(artifact, matcher_version):
    defect = _project("defect", ("high",))
    slot = _slot(defect, "baseline")
    run, judge, _ = artifact(slot, [("ISSUE-001", 3)], matcher_version=matcher_version)
    report = build_report(dict(schema_version=1, slots=[slot]), [defect], [run], [judge])
    assert report["configurations"]["baseline"]["adjudication"]["assessed"] == 1


@pytest.mark.parametrize("reason", ["required_graph_missing", "unresolved_consensus"])
def test_queued_confirmed_finding_is_not_assessed(artifact, reason):
    graph = reason == "required_graph_missing"
    defect = _project("defect", ("high",), graph=graph)
    slot = _slot(defect, "baseline")
    run, judge, _ = artifact(slot, [("ISSUE-001", 3)], required_graph=graph, error_vote=not graph)
    group = build_report(dict(schema_version=1, slots=[slot]), [defect], [run], [judge])[
        "configurations"]["baseline"]
    assert group["slots"][0]["quality_status"] == "incomplete_judge"
    assert group["slots"][0]["reviewer_queue"] == judge["reviewer_queue"]
    assert group["adjudication"]["assessed"] == 0
    assert group["detection_by_issue"]["defect"]["ISSUE-001"]["detection_rate"] is None
    for queue in ([], [dict(judge["reviewer_queue"][0], reasons=["free form text"])]):
        with pytest.raises(ValueError, match="reviewer_queue"):
            build_report(dict(schema_version=1, slots=[slot]), [defect], [run],
                         [dict(judge, reviewer_queue=queue)])


@pytest.mark.parametrize("counts, expected", [([1, 0, 3], 1), ([0, 1], 0)])
def test_proxy_uses_strict_majority_of_valid_votes_and_partial_scores_zero(artifact, counts, expected):
    defect = _project("defect", ("high",))
    slot = _slot(defect, "baseline")
    run, judge, _ = artifact(slot, [("ISSUE-001", 3)], counts=counts, partial=True)
    quality = build_report(dict(schema_version=1, slots=[slot]), [defect], [run], [judge])[
        "configurations"]["baseline"]["quality"]
    assert quality["unsupported_proxy"] == expected
    assert quality["counts"]["unsupported_findings"] == 0
    assert quality["q"] == 0
    assert all(value == 0 for value in quality["scores"].values())


def test_empty_clean_only_and_explicit_clean_identity(artifact):
    clean, other = _project("clean_project"), _project("other")
    clean_slot, other_slot = _slot(clean, "baseline"), _slot(other, "baseline")
    run, _, _ = artifact(clean_slot, [])
    other_run, other_judge, _ = artifact(other_slot, [(None, 3)])
    for slots, runs, judges, proxy in [([clean_slot], [run], [], None),
                                      ([clean_slot, other_slot], [run, other_run], [other_judge], 1)]:
        quality = build_report(dict(schema_version=1, slots=slots), [clean, other], runs, judges)[
            "configurations"]["baseline"]["quality"]
        assert quality["q"] is None
        assert quality["unsupported_proxy"] == proxy
        assert quality["precision"] == (None if proxy is None else 0)
        assert quality["counts"]["clean_runs"] == 1
        assert quality["clean_fp_rate"] == 0


def test_validates_run_schema_for_path_and_bytes(artifact, tmp_path):
    defect = _project("defect", ("high",))
    slot = _slot(defect, "baseline")
    raw, _, _ = artifact(slot, [])
    run = json.loads(raw)
    del run["judge_config"]
    path = tmp_path / "run_result.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    for source in (path, path.read_bytes()):
        with pytest.raises(ValueError, match="Stage 3 run_result"):
            build_report(dict(schema_version=1, slots=[slot]), [defect], [source])
    with pytest.raises(ValueError, match="path or raw bytes"):
        build_report(dict(schema_version=1, slots=[slot]), [defect], [(run, hashlib.sha256(raw).hexdigest())])


@pytest.mark.parametrize("field", ["oracle", "rubric", "effective_scope", "candidates", "repeat_count",
                                    "repeat_order", "decision", "graph", "matcher_version"])
def test_rejects_inconsistent_replay_artifacts(artifact, field):
    defect = _project("defect", ("high", "low"))
    slot = _slot(defect, "baseline")
    raw, judge, _ = artifact(slot, [("ISSUE-001", 3)])
    finding = judge["findings"][0]
    if field == "oracle":
        judge[field]["project_version"] = "2.0.0"
    elif field == "rubric":
        judge[field]["confidence_threshold"] = 0
    elif field == "effective_scope":
        judge[field]["context_variant"] += "-other"
    elif field == "candidates":
        run = json.loads(raw)
        run["deterministic_evaluation"]["candidate_matches"][0]["expected_issue_ids"] = ["ISSUE-002"]
        raw = json.dumps(run).encode()
        judge["run_sha256"] = hashlib.sha256(raw).hexdigest()
    elif field == "repeat_count":
        finding["evaluations"].pop()
    elif field == "repeat_order":
        finding["evaluations"].reverse()
    elif field == "decision":
        finding["evaluations"][0]["result"]["evidence_score"] = 4
    elif field == "graph":
        finding["evidence"]["graph"] = {"status": "available"}
    else:
        judge["matcher_version"] = 5
    with pytest.raises(ValueError):
        build_report(dict(schema_version=1, slots=[slot]), [defect], [raw], [judge])


def test_per_run_q_distribution_and_detection_across_repeats(artifact):
    defect = _project("defect", ("high",))
    slots = [_slot(defect, "baseline", repeat) for repeat in range(1, 5)]
    passed, confirmed, _ = artifact(slots[0], [("ISSUE-001", 3)])
    missed, unsupported, _ = artifact(slots[1], [(None, 3)])
    infra, _, _ = artifact(slots[2], [], status="infrastructure_error")
    group = build_report(dict(schema_version=1, slots=slots), [defect], [passed, missed, infra],
                         [confirmed, unsupported])["configurations"]["baseline"]
    assert group["technical"]["status_counts"] == dict(passed=2, failed=0, infrastructure_error=1)
    assert group["technical"]["artifact_coverage"] == .75
    assert group["detection_by_issue"]["defect"]["ISSUE-001"] == dict(
        assessed_runs=2, detected_runs=1, detection_rate=.5)
    assert group["per_run_q"] == dict(scored_runs=2, mean=.5, median=.5, spread=1)


def test_mvp_detection_partial_deduplicates_and_keeps_legacy_queue_isolated(artifact):
    defect = _project("defect", ("high", "low"))
    slots = [_slot(defect, "baseline", repeat) for repeat in range(1, 3)]
    partial_run, partial_judge, _ = artifact(
        slots[0], [("ISSUE-001", 3), ("ISSUE-001", 3)], partial=True)
    mixed_run, mixed_judge, _ = artifact(
        slots[1], [("ISSUE-002", 3), ("ISSUE-001", 3), ("ISSUE-001", 3)],
        error_vote_indices=(0, 1))
    group = build_report(dict(schema_version=1, slots=slots), [defect],
                         [partial_run, mixed_run], [partial_judge, mixed_judge])["configurations"]["baseline"]
    issues = group["mvp_detection"]["projects"]["defect"]["issues"]
    assert issues["ISSUE-001"] == dict(eligible=2, detected=2, unresolved=0,
                                       missing_judge=0, not_detected=0, detection_rate=1)
    assert issues["ISSUE-002"]["unresolved"] == 1
    assert issues["ISSUE-002"]["not_detected"] == 1
    assert group["slots"][1]["quality_status"] == "incomplete_judge"
    assert group["adjudication"]["assessed"] == 1


def test_mvp_detection_missing_sidecar_and_technical_denominator(artifact):
    defect = _project("defect", ("high", "low"))
    slots = [_slot(defect, "baseline", repeat) for repeat in range(1, 4)]
    candidate, _, _ = artifact(slots[0], [("ISSUE-001", 3)])
    empty, _, _ = artifact(slots[1], [])
    failed, _, _ = artifact(slots[2], [], status="failed")
    mvp = build_report(dict(schema_version=1, slots=slots), [defect],
                       [candidate, empty, failed])["configurations"]["baseline"]["mvp_detection"]
    assert mvp["summary"] == dict(eligible=4, detected=0, unresolved=0, missing_judge=1,
                                  not_detected=3, detection_rate=0)


def test_v5_mvp_outcome_uses_only_queued_finding_identity():
    rows = [
        {"verdict": "confirmed", "matched_issue_id": "ISSUE-001"},
        {"verdict": "abstain", "matched_issue_id": None},
    ]
    queue = [{"finding_index": 1, "expected_issue_ids": ["ISSUE-001", "ISSUE-002"]}]
    judged = rows, queue, DIAGNOSTIC_MATCHER_VERSION
    assert _mvp_outcome("ISSUE-001", [], judged) == "detected"
    assert _mvp_outcome("ISSUE-002", [], judged) == "unresolved"

    rows[1]["matched_issue_id"] = "ISSUE-002"
    assert _mvp_outcome("ISSUE-001", [], judged) == "detected"
    assert _mvp_outcome("ISSUE-002", [], judged) == "unresolved"


def test_v5_missing_sidecar_marks_every_oracle_issue_missing(artifact):
    defect = _project("defect", ("high", "low"))
    slots = [_slot(defect, "baseline", repeat) for repeat in (1, 2, 3)]
    judged_run, sidecar, _ = artifact(
        slots[0], [("ISSUE-001", 3)], matcher_version=DIAGNOSTIC_MATCHER_VERSION)
    sidecar["findings"][0]["expected_issue_ids"] = ["ISSUE-001", "ISSUE-002"]
    missing_run, _, _ = artifact(slots[1], [(None, 3)])
    empty_run, _, _ = artifact(slots[2], [])

    group = build_report(dict(schema_version=1, slots=slots), [defect],
                         [judged_run, missing_run, empty_run], [sidecar])["configurations"]["baseline"]
    issues = group["mvp_detection"]["projects"]["defect"]["issues"]
    assert issues["ISSUE-001"]["missing_judge"] == 1
    assert issues["ISSUE-002"]["missing_judge"] == 1
    assert issues["ISSUE-001"]["not_detected"] == 1
    assert issues["ISSUE-002"]["not_detected"] == 2
    assert group["slots"][2]["quality_status"] == "assessed"


def test_v5_rejects_null_source_metadata(artifact):
    defect = _project("defect", ("high",))
    slot = _slot(defect, "baseline")
    run, sidecar, _ = artifact(
        slot, [("ISSUE-001", 3)], matcher_version=DIAGNOSTIC_MATCHER_VERSION)
    sidecar["source_metadata"] = None

    with pytest.raises(ValueError, match="full source metadata"):
        build_report(dict(schema_version=1, slots=[slot]), [defect], [run], [sidecar])


def test_mvp_clean_project_reports_emission_and_adjudication_coverage(artifact):
    clean = _project("clean_project")
    slots = [_slot(clean, "baseline", repeat) for repeat in range(1, 4)]
    emitted, unsupported, _ = artifact(slots[0], [(None, 3)])
    missing_sidecar, _, _ = artifact(slots[1], [(None, 3)])
    failed, _, _ = artifact(slots[2], [], status="infrastructure_error")
    clean_stats = build_report(dict(schema_version=1, slots=slots), [clean],
                               [emitted, missing_sidecar, failed], [unsupported])[
                                   "configurations"]["baseline"]["mvp_detection"]["clean_project"]
    assert clean_stats == dict(eligible_runs=2, emitted_runs=2, emission_rate=1,
                               judge_artifacts=1, fully_adjudicated_runs=1,
                               adjudication_coverage=.5, resolved_unsupported_runs=1)


def test_mvp_clean_project_empty_run_without_sidecar_is_fully_adjudicated(artifact):
    clean = _project("clean_project")
    slot = _slot(clean, "baseline")
    run, _, _ = artifact(slot, [])
    clean_stats = build_report(dict(schema_version=1, slots=[slot]), [clean], [run])[
        "configurations"]["baseline"]["mvp_detection"]["clean_project"]
    assert clean_stats == dict(eligible_runs=1, emitted_runs=0, emission_rate=0,
                               judge_artifacts=0, fully_adjudicated_runs=1,
                               adjudication_coverage=1, resolved_unsupported_runs=0)


def test_report_origin_is_explicit_without_sidecars_and_replay_is_fixture(artifact):
    defect = _project("defect", ("high",))
    slot = _slot(defect, "baseline")
    run, judge, _ = artifact(slot, [("ISSUE-001", 3)])
    missing = build_report(dict(schema_version=1, slots=[slot]), [defect], [run])
    assert missing["mode"] is missing["judge_origin"] is None
    assert missing["configurations"]["baseline"]["slots"][0]["judge_origin"] is None
    replay = build_report(dict(schema_version=1, slots=[slot]), [defect], [run], [judge])
    assert replay["mode"] == replay["judge_origin"] == "fixture"
    assert replay["configurations"]["baseline"]["slots"][0]["judge_origin"] == "fixture"


def test_rejects_mixed_sidecar_modes_and_v1_live(artifact):
    defect = _project("defect", ("high",))
    slots = [_slot(defect, "baseline", repeat) for repeat in (1, 2)]
    first_run, fixture, _ = artifact(slots[0], [("ISSUE-001", 3)])
    second_run, live, _ = artifact(slots[1], [("ISSUE-001", 3)])
    live["mode"] = "live"
    with pytest.raises(ValueError, match="schema v2"):
        build_report(dict(schema_version=1, slots=[slots[1]]), [defect], [second_run], [live])
    live["schema_version"] = 2
    with pytest.raises(ValueError, match="mix judge modes"):
        build_report(dict(schema_version=1, slots=slots), [defect], [first_run, second_run],
                      [fixture, live])


def test_rejects_mixed_diagnostic_v5_and_historical_sidecars(artifact):
    defect = _project("defect", ("high",))
    slots = [_slot(defect, "baseline", repeat) for repeat in (1, 2)]
    old_run, old_judge, _ = artifact(slots[0], [("ISSUE-001", 3)], matcher_version=4)
    new_run, new_judge, _ = artifact(
        slots[1], [("ISSUE-001", 3)], matcher_version=DIAGNOSTIC_MATCHER_VERSION)
    with pytest.raises(ValueError, match="diagnostic v5"):
        build_report(dict(schema_version=1, slots=slots), [defect], [old_run, new_run],
                     [old_judge, new_judge])


def test_cli_baseline_filter_stdout_and_write_once(tmp_path, monkeypatch, capsys):
    projects_root = tmp_path / "projects"
    for index in range(6):
        project = projects_root / f"p{index}"
        project.mkdir(parents=True)
        (project / "benchmark.yml").write_text("fixture", encoding="utf-8")
    config = SimpleNamespace(baseline=SimpleNamespace(configuration_id="baseline"))
    monkeypatch.setattr(build_report_module, "load_config", lambda path: config)
    monkeypatch.setattr(build_report_module, "load_project", lambda path: path.name)
    slots = [dict(configuration_id="baseline", repeat=repeat) for repeat in range(30)] + [
        dict(configuration_id="variant", repeat=repeat) for repeat in range(126)]
    monkeypatch.setattr(build_report_module, "build_plan",
                        lambda loaded_config, projects: dict(schema_version=1, slots=slots))

    def fake_report(plan, projects, runs, judges, **kwargs):
        return {"planned": len(plan["slots"]), "runs": len(runs)}

    monkeypatch.setattr(build_report_module, "build_report", fake_report)
    arguments = ["--config-dir", str(tmp_path), "--projects-root", str(projects_root),
                 "--baseline-only"]
    assert build_report_module.main(arguments) == 0
    assert json.loads(capsys.readouterr().out) == {"planned": 30, "runs": 0}

    output = tmp_path / "report.json"
    assert build_report_module.main([*arguments, "--output", str(output)]) == 0
    assert json.loads(output.read_text(encoding="utf-8")) == {"planned": 30, "runs": 0}
    assert build_report_module.main([*arguments, "--output", str(output)]) == 2
    assert capsys.readouterr().err == "build_report: report generation failed\n"


@pytest.mark.parametrize("arguments", [
    ["--unknown", "secret-input"],
    ["--config-dir", "secret-config", "--projects-root", "secret-projects"],
])
def test_cli_errors_never_echo_arguments_or_runtime_details(arguments, monkeypatch, capsys):
    monkeypatch.setattr(build_report_module, "load_config",
                        lambda path: (_ for _ in ()).throw(OSError("secret-runtime-detail")))
    assert build_report_module.main(arguments) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "build_report: report generation failed\n"
    assert not any(secret in captured.err for secret in
                   ("secret-input", "secret-config", "secret-projects", "secret-runtime-detail"))
