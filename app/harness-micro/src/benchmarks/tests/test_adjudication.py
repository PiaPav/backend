import json

from benchmarks.evaluators.adjudication import (adjudication_prompt_resources, consensus,
                                                validate_adjudication, validate_finding)
from benchmarks.saved_judging import _safe_adjudication_envelope, write_judge_evidence


def _decision(detection="match", issue_id="ISSUE-001", scores=None):
    return {"detection": detection, "matched_issue_id": issue_id, "novel": False,
            "quality": scores or {"factual": 2, "evidence": 1, "location": 0,
                                  "severity": 2, "recommendation": None}}


def _completed(value):
    return {"status": "completed", "result": value}


def test_two_votes_survive_third_technical_error_and_quality_is_independent():
    votes = [_completed(_decision()), _completed(_decision(scores={
        "factual": 0, "evidence": 2, "location": 2, "severity": 1, "recommendation": 2})),
        {"status": "judge_error", "result": None}]
    result = consensus(votes, ["ISSUE-001"])
    assert result["detection"] == "match" and result["matched_issue_id"] == "ISSUE-001"
    assert not result["detection_requires_human_review"]
    assert result["quality"] == {"factual": 1.0, "evidence": 1.5, "location": 1.0,
                                 "severity": 1.5, "recommendation": None}
    assert result["quality_requires_human_review"]


def test_uncertain_and_no_majority_require_review():
    uncertain = _decision("uncertain", None)
    no_match = _decision("no_match", None)
    assert consensus([_completed(uncertain), _completed(uncertain)], ["ISSUE-001"])[
        "detection_requires_human_review"]
    assert consensus([_completed(_decision()), _completed(no_match)], ["ISSUE-001"])[
        "detection"] is None


def test_schema_and_oracle_allowlist_reject_invalid_id():
    assert validate_adjudication(_decision(), ["ISSUE-001"])
    assert not validate_adjudication(_decision(issue_id="OTHER"), ["ISSUE-001"])
    assert not validate_adjudication({**_decision(), "explanation": "must not be accepted"}, ["ISSUE-001"])


def test_system_prompt_contains_schema_and_hashes_exact_payload():
    prompt, digest, schema = adjudication_prompt_resources()
    assert '"additionalProperties":false' in prompt
    assert schema["additionalProperties"] is False
    import hashlib
    assert digest == hashlib.sha256(prompt.encode("utf-8")).hexdigest()


def test_v3_payload_is_write_once_and_contains_no_response_text(tmp_path):
    payload = {"schema_version": 3, "findings": [{"evaluations": [_completed(_decision())]}]}
    target = write_judge_evidence(tmp_path / "adjudication.json", payload)
    assert json.loads(target.read_text(encoding="utf-8")) == payload
    try:
        write_judge_evidence(target, {})
    except FileExistsError:
        pass
    else:
        raise AssertionError("write-once publication replaced an existing sidecar")
    assert "explanation" not in target.read_text(encoding="utf-8")


def test_persisted_finding_validator_requires_exactly_three_ordered_votes():
    finding = {"finding_index": 0, "expected_issue_ids": ["ISSUE-001"],
               "evaluations": [{"evaluation_repeat": repeat, **_completed(_decision())}
                               for repeat in range(1, 4)]}
    assert validate_finding(finding)
    assert not validate_finding({**finding, "evaluations": finding["evaluations"][:2]})


def test_new_telemetry_status_and_code_are_allowlisted():
    row = _safe_adjudication_envelope(
        {"status": "provider-specific", "error": {"type": "arbitrary-provider-text"}}, 1)
    assert row == {"evaluation_repeat": 1, "status": "infrastructure_error", "result": None,
                   "error_code": "judge_error"}
