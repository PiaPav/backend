import json

import pytest

from benchmarks.calibration import load_acceptance_control, load_calibration_corpus
from benchmarks.reports.calibration_report import build_calibration_report, main, render_json
from benchmarks.stage4_calibration import _TARGETED_IDS, _corpus_path, _sha256


def _report(case_ids=("tags-correct",), *, role="rubric_tuning", model="judge", error=None,
            schema_version=2, rubric=None, config_version="2.0.0"):
    rubric = rubric or "a" * 64
    corpus = load_acceptance_control() if role == "acceptance_control" else load_calibration_corpus()
    expected_by_id = {case["id"]: case["expected"] for case in corpus["cases"]}
    cases = []
    for case_id in case_ids:
        expected = expected_by_id[case_id]
        pair = {"verdict": expected["verdict"], "matched_issue_id": expected["matched_issue_id"]}
        result = None if error else dict(pair)
        envelope = {"status": "judge_error" if error else "completed", "result": result,
                    "error": {"type": error, "secret": "x"} if error else None}
        cases.append({
            "case_id": case_id, "envelopes": [envelope],
            "expected": dict(expected),
            "consensus": {"verdict": None if error else pair["verdict"],
                          "matched_issue_id": None if error else pair["matched_issue_id"],
                          "requires_human_review": bool(error)},
        })
    resolved = 0 if error else len(cases)
    status = "judge_error" if error else "completed"
    report = {
        "schema_version": schema_version,
        "status": "calibration_run_not_automatically_calibrated",
        "corpus_sha256": _sha256(_corpus_path(role)),
        "rubric_sha256": rubric,
        "provenance": {"rubric_sha256": rubric, "settings": {
            "model": model, "url": "https://example.test", "evaluations_per_finding": 1,
            "confidence_threshold": .7}},
        "agreement": {"attempted_cases": len(cases), "resolved_without_review": resolved,
                      "unresolved": len(cases) - resolved, "technical_status_counts": {status: len(cases)},
                      "exact_verdict_and_issue_id": {"matches": resolved, "denominator": len(cases),
                                                       "rate": resolved / len(cases)}},
        "diagnostics": {"technical_status_counts": {status: len(cases)},
                        "cases_requiring_human_review": len(cases) - resolved},
        "cases": cases,
    }
    if schema_version == 2:
        report.update(cohort_role=role, judge_config_version=config_version,
                      rubric_version="1.2.3")
        report["provenance"].update(selected_case_count=len(cases),
                                    corpus_case_count=9 if role == "acceptance_control" else 20)
        report["provenance"]["settings"].update(
            temperature=0.1, timeout_seconds=30, max_transport_retries=2)
    return report


def _write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def _observe(report, case_id, verdict, issue_id=None, *, unresolved=False):
    row = next(case for case in report["cases"] if case["case_id"] == case_id)
    row["consensus"] = {
        "verdict": None if unresolved else verdict,
        "matched_issue_id": None if unresolved else issue_id,
        "requires_human_review": unresolved,
    }
    row["envelopes"][0] = {
        "status": "judge_error" if unresolved else "completed",
        "result": None if unresolved else {"verdict": verdict, "matched_issue_id": issue_id},
        "error": {"type": "invalid_json"} if unresolved else None,
    }
    resolved = sum(not case["consensus"]["requires_human_review"] for case in report["cases"])
    matches = sum(
        not case["consensus"]["requires_human_review"]
        and tuple(case["consensus"][key] for key in ("verdict", "matched_issue_id"))
        == tuple(case["expected"][key] for key in ("verdict", "matched_issue_id"))
        for case in report["cases"]
    )
    statuses = {}
    for case in report["cases"]:
        status = case["envelopes"][0]["status"]
        statuses[status] = statuses.get(status, 0) + 1
    attempted = len(report["cases"])
    report["agreement"] = {
        "attempted_cases": attempted, "resolved_without_review": resolved,
        "unresolved": attempted - resolved, "technical_status_counts": statuses,
        "exact_verdict_and_issue_id": {
            "matches": matches, "denominator": attempted, "rate": matches / attempted},
    }
    report["diagnostics"] = {
        "technical_status_counts": statuses,
        "cases_requiring_human_review": attempted - resolved,
    }
    return report


def test_summary_keeps_unresolved_out_of_exact_errors_and_sanitizes_errors(tmp_path):
    good = _write(tmp_path / "good.json", _report())
    invalid = _write(tmp_path / "invalid.json", _report(error="invalid_json"))
    report = build_calibration_report([good, invalid])
    baseline = report["baseline"]
    assert baseline["counts"] == {"attempted": 2, "exact_matches": 1, "resolved": 1, "unresolved": 1}
    assert baseline["exact_pair"] == {"matches": 1, "denominator": 2, "rate": .5}
    assert baseline["exact_pair_resolved"] == {"matches": 1, "denominator": 1, "rate": 1.0}
    assert baseline["votes"]["invalid_reason_counts"] == {"invalid_json": 1}
    assert "secret" not in render_json(report)


def test_mvp_positive_recognition_counts_partial_wrong_real_issue_and_unresolved(tmp_path):
    hit = _observe(_report(), "tags-correct", "partial", "ISSUE-001")
    wrong = _observe(_report(), "tags-correct", "confirmed", "ISSUE-002")
    unresolved = _observe(_report(), "tags-correct", None, unresolved=True)
    report = build_calibration_report([
        _write(tmp_path / "hit.json", hit),
        _write(tmp_path / "wrong.json", wrong),
        _write(tmp_path / "unresolved.json", unresolved),
    ])
    metric = report["baseline"]["mvp_calibration"]
    assert metric["positive"] == {
        "denominator": 3, "hits": 1, "misses": 1, "wrong_issue_id": 1,
        "other_resolved": 0, "unresolved": 1, "recognition_rate": 1 / 3,
        "null_rate": 1 / 3,
    }
    assert report["baseline"]["per_case"]["tags-correct"]["mvp_calibration"] == metric


def test_mvp_negative_metric_separates_rejection_acceptance_other_and_null(tmp_path):
    ids = tuple(case["id"] for case in load_acceptance_control()["cases"])
    value = _report(ids, role="acceptance_control")
    _observe(value, "control-parse-unsupported", "unsupported")
    _observe(value, "control-checkout-unsupported", "confirmed", "ISSUE-001")
    _observe(value, "control-desk-unsupported", "novel")
    unresolved = _report(ids, role="acceptance_control")
    _observe(unresolved, "control-parse-unsupported", None, unresolved=True)
    report = build_calibration_report([
        _write(tmp_path / "negative.json", value),
        _write(tmp_path / "negative-unresolved.json", unresolved),
    ])
    negative = report["baseline"]["mvp_calibration"]["negative"]
    assert negative == {
        "denominator": 6, "rejected": 3, "false_acceptance": 1,
        "other_resolved": 1, "unresolved": 1, "rejection_rate": .5,
        "null_rate": 1 / 6,
    }


def test_mvp_comparison_reports_recognition_delta(tmp_path):
    baseline = _observe(_report(), "tags-correct", None, unresolved=True)
    candidate = _observe(_report(rubric="b" * 64), "tags-correct", "confirmed", "ISSUE-001")
    report = build_calibration_report(
        [_write(tmp_path / "baseline.json", baseline)],
        [_write(tmp_path / "candidate.json", candidate)])
    assert report["comparison"]["mvp_recognition_rate_delta"] == 1


def test_targeted_filters_full_baseline_and_compares_same_eight_ids(tmp_path):
    ids = _TARGETED_IDS
    baseline = _write(tmp_path / "baseline.json", _report(tuple(
        f"{project}-{kind}" for project in ("tags", "parse", "dedup", "checkout", "desk")
        for kind in ("correct", "partial", "false", "exaggerated"))))
    candidate = _write(tmp_path / "candidate.json", _report(ids))
    report = build_calibration_report([baseline], [candidate], targeted=True)
    assert report["baseline"]["case_ids"] == sorted(ids)
    assert report["comparison"]["exact_pair_rate_delta"] == 0


def test_targeted_full_historical_baseline_needs_no_candidate(tmp_path):
    full_ids = tuple(f"{project}-{kind}" for project in ("tags", "parse", "dedup", "checkout", "desk")
                     for kind in ("correct", "partial", "false", "exaggerated"))
    source = _write(tmp_path / "historic.json", _report(full_ids, schema_version=1))
    report = build_calibration_report([source], targeted=True)
    assert report["baseline"]["case_ids"] == sorted(_TARGETED_IDS)
    assert report["candidate"] is None


def test_actual_historical_v1_report_remains_readable_and_marks_unknown_settings():
    source = _corpus_path("rubric_tuning").parent / "runs" / "stage4-calibration-r5.json"
    report = build_calibration_report([source])
    unavailable = report["baseline"]["provenance"]["unavailable_legacy_parameters"]
    assert unavailable == ["temperature", "timeout_seconds", "max_transport_retries",
                           "rubric_version", "config_version"]


def test_compares_historic_v1_with_v2_using_different_rubric(tmp_path):
    baseline = _write(tmp_path / "v1.json", _report(schema_version=1, rubric="b" * 64))
    candidate = _write(tmp_path / "v2.json", _report(rubric="c" * 64, config_version="3.0.0"))
    report = build_calibration_report([baseline], [candidate])
    assert report["comparison"]["exact_pair_rate_delta"] == 0
    assert report["baseline"]["provenance"]["rubric_sha256"] == "b" * 64
    assert "temperature" in report["baseline"]["provenance"]["unavailable_legacy_parameters"]
    assert report["candidate"]["provenance"]["rubric_version"] == "1.2.3"


@pytest.mark.parametrize("mutation", ["temperature", "missing_setting", "rubric_version", "corpus"])
def test_v2_provenance_is_strictly_validated(tmp_path, mutation):
    value = _report()
    if mutation == "temperature":
        value["provenance"]["settings"]["temperature"] = 3
    elif mutation == "missing_setting":
        del value["provenance"]["settings"]["timeout_seconds"]
    elif mutation == "rubric_version":
        value["rubric_version"] = "latest"
    else:
        value["corpus_sha256"] = "0" * 64
    with pytest.raises(ValueError):
        build_calibration_report([_write(tmp_path / f"{mutation}.json", value)])


def test_v2_comparison_rejects_transport_setting_drift_but_allows_rubric_change(tmp_path):
    baseline = _report(rubric="b" * 64)
    candidate = _report(rubric="c" * 64, config_version="3.0.0")
    assert build_calibration_report(
        [_write(tmp_path / "baseline.json", baseline)],
        [_write(tmp_path / "candidate.json", candidate)])
    candidate["provenance"]["settings"]["max_transport_retries"] = 3
    with pytest.raises(ValueError, match="parameters differ"):
        build_calibration_report(
            [_write(tmp_path / "baseline-2.json", baseline)],
            [_write(tmp_path / "candidate-2.json", candidate)])


def test_rejects_duplicate_content_and_incomparable_or_mixed_roles(tmp_path):
    one = _write(tmp_path / "one.json", _report())
    duplicate = _write(tmp_path / "duplicate.json", _report())
    with pytest.raises(ValueError, match="duplicate calibration report"):
        build_calibration_report([one, duplicate])
    tuning = _write(tmp_path / "tuning.json", _report(
        ("control-tags-confirmed", "control-parse-confirmed", "control-desk-confirmed",
         "control-tags-partial", "control-dedup-partial", "control-checkout-partial",
         "control-parse-unsupported", "control-checkout-unsupported", "control-desk-unsupported"),
        role="acceptance_control"))
    with pytest.raises(ValueError):
        build_calibration_report([one], [tuning])
    other_model = _write(tmp_path / "other.json", _report(model="other"))
    with pytest.raises(ValueError, match="model"):
        build_calibration_report([one], [other_model])


def test_reader_rejects_partial_acceptance_control(tmp_path):
    with pytest.raises(ValueError, match="full cohort"):
        build_calibration_report([_write(
            tmp_path / "partial-control.json",
            _report(("control-tags-confirmed",), role="acceptance_control"))])


def test_cli_prints_only_json(tmp_path, capsys):
    source = _write(tmp_path / "run.json", _report())
    assert main(["--baseline", str(source)]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "offline_calibration_report"


@pytest.mark.parametrize("mutation", ["case", "status", "verdict", "votes", "summary"])
def test_rejects_untrusted_case_fields_and_inconsistent_summary(tmp_path, mutation):
    value = _report()
    if mutation == "case":
        value["cases"][0]["case_id"] = "attacker-controlled"
    elif mutation == "status":
        value["cases"][0]["envelopes"][0]["status"] = "made-up"
    elif mutation == "verdict":
        value["cases"][0]["consensus"]["verdict"] = "made-up"
    elif mutation == "votes":
        value["cases"][0]["envelopes"].append(value["cases"][0]["envelopes"][0])
    else:
        value["agreement"]["attempted_cases"] = 999
    with pytest.raises(ValueError):
        build_calibration_report([_write(tmp_path / f"{mutation}.json", value)])


def test_cli_failure_is_stable_and_does_not_echo_input(tmp_path, capsys):
    secret_name = tmp_path / "secret-token.json"
    assert main(["--baseline", str(secret_name)]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "error: invalid calibration input\n"
    assert "secret-token" not in captured.err
