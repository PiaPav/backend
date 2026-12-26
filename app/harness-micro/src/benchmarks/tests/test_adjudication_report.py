from types import SimpleNamespace

import pytest

from benchmarks.reports import adjudication_report as report


def _run(run_id="run-1"):
    return {"run_id": run_id, "project_id": "project", "llm_analysis": {"issues": [{}, {}]}}


def _sidecar(run_id="run-1"):
    return {"run_id": run_id, "rubric": {"version": "1"}, "judge_config": {"model": "judge"},
            "findings": [
                {"finding_index": 0, "expected_issue_ids": ["ISSUE-001", "ISSUE-002"],
                 "evaluations": [{"status": "completed"}] * 2 + [{"status": "judge_error"}]},
                {"finding_index": 1, "expected_issue_ids": ["ISSUE-001", "ISSUE-002"],
                 "evaluations": [{"status": "completed"}] * 3},
            ]}


def _decisions():
    quality = {"factual": 2.0, "evidence": 1.0, "location": None,
               "severity": 2.0, "recommendation": 1.0}
    return [
        {"detection": "match", "matched_issue_id": "ISSUE-001", "quality": quality,
         "detection_requires_human_review": False, "quality_requires_human_review": True,
         "requires_human_review": True},
        {"detection": None, "matched_issue_id": None, "quality": quality,
         "detection_requires_human_review": True, "quality_requires_human_review": False,
         "requires_human_review": True},
    ]


def _patch_inputs(monkeypatch, decisions=None):
    monkeypatch.setattr(report, "read_stage3_run", lambda raw: _run())
    monkeypatch.setattr(report, "bind_runs", lambda plan, runs: {})
    monkeypatch.setattr(report, "_validate_sidecar",
                        lambda sidecar, run, digest, oracle, manifest: decisions or _decisions())
    project = SimpleNamespace(project_id="project", expected_findings=[
        SimpleNamespace(id="ISSUE-001"), SimpleNamespace(id="ISSUE-002")])
    return project


def test_resolved_hit_wins_over_queued_and_votes_are_counted(monkeypatch):
    project = _patch_inputs(monkeypatch)
    sidecar = _sidecar()
    sidecar["findings"][1]["evaluations"][0] = {
        "status": "completed", "result": {"detection": "match", "matched_issue_id": "ISSUE-002"}}
    result = report.build_adjudication_report({}, [project], [b"run"], [sidecar],
                                              manifests={"run-1": "manifest"})
    assert result["oracle_detection"] == {
        "hit": 1, "unresolved": 1, "denominator": 2}
    assert result["metrics"]["technical_error_rate"]["numerator"] == 1
    assert result["metrics"]["detection_review_rate"]["numerator"] == 1
    assert result["metrics"]["any_human_review_rate"]["numerator"] == 2
    assert result["quality"]["location"]["count"] == 0
    assert result["metrics"]["accuracy"]["rate"] is None
    assert result["metrics"]["accuracy"]["point_estimate_status"] == "NOT_EVALUABLE"


def test_missing_sidecar_is_a_coverage_miss_and_failed_run_is_technical(monkeypatch):
    project = _patch_inputs(monkeypatch)
    runs = {
        b"passed": {**_run("passed"), "technical_result": {"status": "passed"}},
        b"failed": {**_run("failed"), "technical_result": {"status": "failed"}, "llm_analysis": None},
    }
    monkeypatch.setattr(report, "read_stage3_run", lambda raw: runs[raw])
    result = report.build_adjudication_report({}, [project], list(runs), [], manifests={})
    assert result["metrics"]["resolved_coverage"]["denominator"] == 2
    assert result["metrics"]["resolved_coverage"]["numerator"] == 0
    assert result["metrics"]["missing_sidecar_findings"] == 2
    assert result["counts"]["technical"]["run_failed"] == 1
    assert result["counts"]["findings"] == 0


def test_no_sidecar_distinguishes_empty_output_from_missing_adjudication(monkeypatch):
    project = SimpleNamespace(project_id="project", expected_findings=[SimpleNamespace(id="ISSUE-001")])
    runs = {
        b"empty": {**_run("empty"), "llm_analysis": {"issues": []}},
        b"found": {**_run("found"), "llm_analysis": {"issues": [{}]}},
    }
    monkeypatch.setattr(report, "read_stage3_run", lambda raw: runs[raw])
    monkeypatch.setattr(report, "bind_runs", lambda plan, values: {})
    result = report.build_adjudication_report({}, [project], list(runs), [], manifests={})
    assert result["oracle_detection"] == {"miss": 1, "missing": 1, "denominator": 2}


def test_three_failed_votes_remain_unresolved_single_oracle_opportunity(monkeypatch):
    project = SimpleNamespace(project_id="project", expected_findings=[SimpleNamespace(id="ISSUE-001")])
    monkeypatch.setattr(report, "read_stage3_run", lambda raw: {
        **_run(), "llm_analysis": {"issues": [{}]}})
    monkeypatch.setattr(report, "bind_runs", lambda plan, runs: {})
    decisions = [{"detection": None, "matched_issue_id": None, "quality": {},
                  "detection_requires_human_review": True, "requires_human_review": True}]
    monkeypatch.setattr(report, "_validate_sidecar", lambda *args: decisions)
    sidecar = _sidecar()
    sidecar["findings"] = [{"finding_index": 0, "expected_issue_ids": ["ISSUE-001"],
                            "evaluations": [{"status": "judge_error"}] * 3}]
    digest = report.hashlib.sha256(b"run").hexdigest()
    holdout = {"schema_version": 1, "author": "reviewer", "date": "2026-12-13", "findings": [
        {"run_id": "run-1", "run_sha256": digest, "finding_index": 0, "label": "match",
         "matched_issue_id": "ISSUE-001", "legitimate_novel": False}]}
    monkeypatch.setattr(report, "build_historical_report", lambda *args, **kwargs: {})
    previous = {"run_id": "run-1", "matcher_version": report.DIAGNOSTIC_MATCHER_VERSION,
                "source_metadata": {"mode": "full"}, "findings": [
        {"finding_index": 0,
         "consensus": {"verdict": "confirmed", "matched_issue_id": "ISSUE-001"}}]}
    result = report.build_adjudication_report({}, [project], [b"run"], [sidecar],
                                              manifests={"run-1": "manifest"}, holdout=holdout,
                                              previous=[previous])
    assert result["counts"]["findings"] == 1
    assert result["counts"]["unresolved_findings"] == 1
    assert result["oracle_detection"]["unresolved"] == 1
    assert result["metrics"]["technical_error_rate"]["denominator"] == 3
    assert result["metrics"]["accuracy"]["numerator"] == 0
    assert result["metrics"]["accuracy"]["denominator"] == 1
    assert result["manual"] == {"labelled_findings": 1, "unresolved": 1, "incorrect_id": 0}
    assert result["paired_previous"]["denominator"] == 1


def test_ambiguous_without_id_is_unattributed_not_a_miss(monkeypatch):
    project = _patch_inputs(monkeypatch)
    result = report.build_adjudication_report({}, [project], [b"run"], [_sidecar()],
                                              manifests={"run-1": "manifest"})
    assert result["oracle_detection"] == {
        "hit": 1, "unattributed": 1, "global_unattributed_uncertainty": 1, "denominator": 2}


def test_unresolved_oracle_ids_come_only_from_valid_match_voices(monkeypatch):
    project = _patch_inputs(monkeypatch)
    sidecar = _sidecar()
    sidecar["findings"][1]["evaluations"] = [
        {"status": "completed", "result": {"detection": "match", "matched_issue_id": "ISSUE-002"}},
        {"status": "completed", "result": {"detection": "no_match", "matched_issue_id": None}},
        {"status": "judge_error"},
    ]
    result = report.build_adjudication_report({}, [project], [b"run"], [sidecar],
                                              manifests={"run-1": "manifest"})
    assert result["oracle_detection"] == {"hit": 1, "unresolved": 1, "denominator": 2}


def test_manual_incorrect_id_is_false_confirmation_and_unresolved_is_penalized(monkeypatch):
    project = _patch_inputs(monkeypatch)
    digest = report.hashlib.sha256(b"run").hexdigest()
    holdout = {"schema_version": 1, "author": "reviewer", "date": "2026-12-13", "findings": [
        {"run_id": "run-1", "run_sha256": digest, "finding_index": 0, "label": "match",
         "matched_issue_id": "ISSUE-002", "legitimate_novel": False},
        {"run_id": "run-1", "run_sha256": digest, "finding_index": 1, "label": "no_match",
         "matched_issue_id": None, "legitimate_novel": True},
    ]}
    result = report.build_adjudication_report({}, [project], [b"run"], [_sidecar()],
                                              manifests={"run-1": "manifest"}, holdout=holdout)
    assert result["metrics"]["accuracy"]["numerator"] == 0
    assert result["metrics"]["accuracy"]["denominator"] == 2
    assert result["metrics"]["false_confirmation_rate"] == {
        "numerator": 1, "denominator": 1, "rate": 1.0,
        "threshold": {"operator": "<=", "value": .05}, "point_estimate_status": "FAIL"}
    assert result["manual"]["incorrect_id"] == 1
    assert result["manual"]["unresolved"] == 1


def test_holdout_requires_complete_stably_bound_selected_run(monkeypatch):
    project = _patch_inputs(monkeypatch)
    digest = report.hashlib.sha256(b"run").hexdigest()
    incomplete = {"schema_version": 1, "author": "reviewer", "date": "2026-12-13", "findings": [
        {"run_id": "run-1", "run_sha256": digest, "finding_index": 0, "label": "no_match",
         "matched_issue_id": None, "legitimate_novel": False}]}
    with pytest.raises(ValueError, match="every finding"):
        report.build_adjudication_report({}, [project], [b"run"], [_sidecar()],
                                         manifests={"run-1": "manifest"}, holdout=incomplete)


def test_paired_counts_use_same_manual_findings(monkeypatch):
    project = _patch_inputs(monkeypatch)
    monkeypatch.setattr(report, "build_historical_report", lambda *args, **kwargs: {})
    digest = report.hashlib.sha256(b"run").hexdigest()
    holdout = {"schema_version": 1, "author": "reviewer", "date": "2026-12-13", "findings": [
        {"run_id": "run-1", "run_sha256": digest, "finding_index": 0, "label": "match",
         "matched_issue_id": "ISSUE-001", "legitimate_novel": False},
        {"run_id": "run-1", "run_sha256": digest, "finding_index": 1, "label": "no_match",
         "matched_issue_id": None, "legitimate_novel": False}]}
    previous = {"run_id": "run-1", "matcher_version": report.DIAGNOSTIC_MATCHER_VERSION,
                "source_metadata": {"mode": "full"}, "findings": [
        {"finding_index": 0, "requires_human_review": True,
         "consensus": {"verdict": "confirmed", "matched_issue_id": "ISSUE-001"}},
        {"finding_index": 1, "consensus": {"verdict": "unsupported", "matched_issue_id": None}}]}
    result = report.build_adjudication_report({}, [project], [b"run"], [_sidecar()],
                                              manifests={"run-1": "manifest"}, holdout=holdout,
                                              previous=[previous])
    assert result["paired_previous"] == {"denominator": 2, "new_correct": 1,
                                           "previous_correct": 1, "both_correct": 0,
                                          "new_only_correct": 1, "previous_only_correct": 1,
                                          "both_incorrect_or_unresolved": 0}
