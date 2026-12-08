import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from benchmarks.calibration import load_calibration_corpus
from benchmarks.config import load_config
from benchmarks.evaluators.judge_client import JudgeTechnicalResult
from benchmarks.stage4_calibration import _summary, calibrate, review_template, validate_human_review


ROOT = Path(__file__).resolve().parents[1]


def _approved_review():
    corpus = load_calibration_corpus()
    rubric = ROOT / "prompts" / "judge.md"
    review = review_template(corpus, rubric)
    review["reviewer"] = "Human Reviewer"
    review["reviewed_at"] = "2026-12-08T12:00:00Z"
    for row in review["cases"]:
        row["accepted"] = True
    return corpus, rubric, review


def _review_file(tmp_path):
    corpus, _, review = _approved_review()
    path = tmp_path / "review.json"
    path.write_text(json.dumps(review), encoding="utf-8")
    return corpus, path


def test_review_template_is_never_prefilled_as_human_approval():
    corpus = load_calibration_corpus()
    template = review_template(corpus, ROOT / "prompts" / "judge.md")
    assert template["reviewer"] is None
    assert len(template["cases"]) == 20
    assert all(row["accepted"] is None for row in template["cases"])


def test_review_requires_exact_full_pinned_explicit_cohort():
    corpus, rubric, review = _approved_review()
    validate_human_review(review, corpus, rubric)
    for mutation in ("missing", "unaccepted", "hash"):
        invalid = deepcopy(review)
        if mutation == "missing":
            invalid["cases"].pop()
        elif mutation == "unaccepted":
            invalid["cases"][0]["accepted"] = False
        else:
            invalid["corpus_sha256"] = "0" * 64
        with pytest.raises(ValueError):
            validate_human_review(invalid, corpus, rubric)


class FakeClient:
    instances = []

    def __init__(self, config):
        self.messages = []
        self.entered = False
        self.instances.append(self)

    async def __aenter__(self):
        self.entered = True
        return self

    async def __aexit__(self, *args):
        return None

    async def evaluate(self, messages):
        self.messages.append(messages)
        decision = {"verdict": "confirmed", "matched_issue_id": "ISSUE-001", "category_score": 2, "location_score": 2, "evidence_score": 3, "severity_score": 2, "recommendation_score": 2, "unsupported_claims": [], "confidence": 0.9}
        return JudgeTechnicalResult("completed", decision, None, "fake", "secret-provider-id", {}, 0.01, 0)


def test_fake_calibration_has_three_calls_no_oracle_answer_leak_and_sanitized_output(tmp_path):
    corpus, review = _review_file(tmp_path)
    config = load_config().judge
    config = replace(config, enabled=True, url="https://invalid.example", model="fake")
    output = tmp_path / "result.json"
    document = asyncio.run(calibrate(config=config, corpus=corpus, case_ids=["tags-correct"], output=output,
                                     review=review, client_factory=FakeClient))
    client = FakeClient.instances[-1]
    assert client.entered and len(client.messages) == 3
    query = client.messages[0][1]["content"]
    case = corpus["cases"][0]
    assert case["rationale"] not in query
    assert json.dumps(case["expected"], sort_keys=True) not in query
    assert all("response_id" not in envelope for envelope in document["cases"][0]["envelopes"])
    assert document["status"] == "calibration_run_not_automatically_calibrated"
    assert document["provenance"]["review"]["reviewer"] == "Human Reviewer"


def test_output_collision_is_rejected_before_client_entry(tmp_path):
    corpus, review = _review_file(tmp_path)
    config = load_config().judge
    output = tmp_path / "exists.json"
    output.write_text("occupied", encoding="utf-8")
    FakeClient.instances.clear()
    with pytest.raises(FileExistsError):
        asyncio.run(calibrate(config=config, corpus=corpus, case_ids=["tags-correct"], output=output,
                              review=review, client_factory=FakeClient))
    assert not FakeClient.instances


def _row(verdict, issue_id, expected_verdict, expected_id, statuses, review=False, score=2):
    consensus = {"verdict": verdict, "matched_issue_id": issue_id,
                 "requires_human_review": review,
                 **{field: score for field in ("category_score", "location_score", "evidence_score",
                                                "severity_score", "recommendation_score")}}
    expected = {"verdict": expected_verdict, "matched_issue_id": expected_id,
                **{field: 2 for field in ("category_score", "location_score", "evidence_score",
                                          "severity_score", "recommendation_score")}}
    return {"consensus": consensus, "expected": expected,
            "envelopes": [{"status": status} for status in statuses]}


def test_agreement_reports_pair_counterexamples_and_explicit_denominators():
    rows = [
        _row("confirmed", "I-1", "confirmed", "I-1", ["completed"] * 3),
        _row("partial", "I-2", "partial", "I-2", ["completed", "completed", "judge_error"]),
        _row(None, None, "confirmed", "I-3", ["completed", "judge_error", "judge_error"], True),
        _row("abstain", None, "confirmed", "I-4", ["completed"] * 3, True),
        _row("unsupported", None, "novel", None, ["completed"] * 3),
    ]
    agreement = _summary(rows)
    assert agreement["attempted_cases"] == 5
    assert agreement["all_three_technical_completions"] == 3
    assert agreement["resolved_without_review"] == 3 and agreement["unresolved"] == 2
    assert agreement["technical_status_counts"] == {"completed": 12, "judge_error": 3}
    assert agreement["exact_verdict_and_issue_id"] == {"matches": 2, "denominator": 5, "rate": 0.4}
    assert agreement["exact_verdict_and_issue_id_resolved"] == {
        "matches": 2, "denominator": 3, "rate": 2 / 3}
    assert all(value == {"value": 0.0, "denominator": 3}
               for value in agreement["score_mae_resolved"].values())


def test_unresolved_exact_pair_is_not_counted_in_unconditional_numerator():
    agreement = _summary([_row("confirmed", "I-1", "confirmed", "I-1", ["completed"] * 3, True)])
    assert agreement["exact_verdict_and_issue_id"] == {"matches": 0, "denominator": 1, "rate": 0.0}


def test_required_import_cycle_evidence_uses_explicit_bundle_root(tmp_path):
    corpus = {"cases": [{"id": "cycle", "project": "import_cycle",
                         "source_refs": [{"path": "package_a/service.py", "line": 1,
                                          "anchor": "from package_b import repository"}],
                         "finding": "Dependency cycle",
                         "expected": {"verdict": "confirmed", "matched_issue_id": "ISSUE-001",
                                      "category_score": 2, "location_score": 2, "evidence_score": 3,
                                      "severity_score": 2, "recommendation_score": 2}}]}
    config = replace(load_config().judge, enabled=True, url="https://invalid.example", model="fake")
    _, review = _review_file(tmp_path)
    review_document = json.loads(review.read_text(encoding="utf-8"))
    review_document["cases"] = [{"id": "cycle", "accepted": True, "notes": ""}]
    review.write_text(json.dumps(review_document), encoding="utf-8")
    with pytest.raises(ValueError, match="explicit --bundle-root"):
        asyncio.run(calibrate(config=config, corpus=corpus, case_ids=[], output=tmp_path / "result.json",
                              review=review, client_factory=FakeClient))
    document = asyncio.run(calibrate(
        config=config, corpus=corpus, case_ids=[], output=tmp_path / "bundled.json",
        review=review, bundle_root=ROOT / "producer_exports", client_factory=FakeClient))
    payload = json.loads(FakeClient.instances[-1].messages[0][1]["content"])
    assert payload["relevant_evidence"]["graph"]["status"] == "available"
    assert document["provenance"]["selected_case_count"] == 1


def test_entire_corpus_is_preflighted_before_client_creation(tmp_path):
    corpus = deepcopy(load_calibration_corpus())
    corpus["cases"][-1]["source_refs"][0]["anchor"] = "not the source line"
    FakeClient.instances.clear()
    _, review = _review_file(tmp_path)
    with pytest.raises(ValueError, match="source reference"):
        asyncio.run(calibrate(config=load_config().judge, corpus=corpus, case_ids=[],
                               output=tmp_path / "result.json", review=review, client_factory=FakeClient))
    assert not FakeClient.instances


def test_real_20_case_corpus_preflights_with_substring_anchors_and_fake_client(tmp_path):
    corpus, review = _review_file(tmp_path)
    config = replace(load_config().judge, enabled=True, url="https://invalid.example", model="fake")
    FakeClient.instances.clear()

    document = asyncio.run(calibrate(
        config=config, corpus=corpus, case_ids=[], output=tmp_path / "result.json",
        review=review, bundle_root=ROOT / "producer_exports", client_factory=FakeClient))

    assert document["provenance"]["selected_case_count"] == 20
    assert len(document["cases"]) == 20
    assert len(FakeClient.instances) == 1
    assert len(FakeClient.instances[0].messages) == 60


def test_source_anchor_is_case_sensitive_substring_on_exact_line_without_fallback(tmp_path):
    corpus = deepcopy(load_calibration_corpus())
    ref = corpus["cases"][0]["source_refs"][0]
    ref["line"] += 1
    FakeClient.instances.clear()
    _, review = _review_file(tmp_path)

    with pytest.raises(ValueError, match="source reference"):
        asyncio.run(calibrate(config=load_config().judge, corpus=corpus, case_ids=["tags-correct"],
                               output=tmp_path / "wrong-line.json", review=review, client_factory=FakeClient))

    ref["line"] -= 1
    ref["anchor"] = ref["anchor"].upper()
    with pytest.raises(ValueError, match="source reference"):
        asyncio.run(calibrate(config=load_config().judge, corpus=corpus, case_ids=["tags-correct"],
                               output=tmp_path / "wrong-case.json", review=review, client_factory=FakeClient))
    assert not FakeClient.instances


def test_review_output_parent_and_url_are_preflighted_before_client(tmp_path):
    corpus, review = _review_file(tmp_path)
    config = replace(load_config().judge, url="https://localhost:not-a-port")
    FakeClient.instances.clear()
    with pytest.raises(ValueError):
        asyncio.run(calibrate(config=config, corpus=corpus, case_ids=["tags-correct"],
                              output=tmp_path / "result.json", review=review, client_factory=FakeClient))
    with pytest.raises(ValueError, match="output parent"):
        asyncio.run(calibrate(config=load_config().judge, corpus=corpus, case_ids=["tags-correct"],
                              output=tmp_path / "missing" / "result.json", review=review,
                              client_factory=FakeClient))
    rejected = json.loads(review.read_text(encoding="utf-8"))
    rejected["cases"][0]["accepted"] = False
    review.write_text(json.dumps(rejected), encoding="utf-8")
    with pytest.raises(ValueError, match="not explicitly accepted"):
        asyncio.run(calibrate(config=load_config().judge, corpus=corpus, case_ids=["tags-correct"],
                              output=tmp_path / "rejected.json", review=review, client_factory=FakeClient))
    assert not FakeClient.instances
