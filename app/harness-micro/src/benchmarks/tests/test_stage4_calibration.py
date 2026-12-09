import asyncio
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

from benchmarks.calibration import load_acceptance_control, load_calibration_corpus
from benchmarks.config import load_config
from benchmarks.evaluators.judge_client import JudgeTechnicalResult
from benchmarks.project import load_project
from benchmarks.reports.calibration_report import build_calibration_report
from benchmarks.stage4_calibration import (_TARGETED_IDS, _parser, _summary, _technical_evidence,
                                           calibrate, review_template, validate_human_review)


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


def test_control_review_is_full_unapproved_and_bound_separately():
    rubric = ROOT / "prompts" / "judge.md"
    tuning = review_template(load_calibration_corpus(), rubric)
    control = review_template(load_acceptance_control(), rubric, "acceptance_control")
    assert len(control["cases"]) == 9
    assert all(row["accepted"] is None for row in control["cases"])
    assert control["corpus_sha256"] != tuning["corpus_sha256"]
    assert control["rubric_sha256"] == tuning["rubric_sha256"]


def test_targeted_selection_is_exact_and_mutually_exclusive_with_case():
    assert _TARGETED_IDS == ("tags-partial", "parse-partial", "dedup-partial", "checkout-partial",
                             "desk-partial", "dedup-false", "checkout-false", "desk-false")
    with pytest.raises(SystemExit):
        _parser().parse_args(["calibrate", "--config-dir", ".", "--review", "r", "--output", "o",
                              "--targeted", "--case", "tags-partial"])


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
    assert document["schema_version"] == 2
    assert document["cohort_role"] == "rubric_tuning"
    assert document["judge_config_version"] == config.judge_config_version
    assert document["rubric_version"] == config.prompt.version
    assert document["provenance"]["settings"]["confidence_threshold"] == config.confidence_threshold
    assert document["provenance"]["settings"]["temperature"] == config.temperature
    assert document["provenance"]["settings"]["timeout_seconds"] == config.timeout_seconds
    assert document["provenance"]["settings"]["max_transport_retries"] == config.max_transport_retries
    assert set(document["diagnostics"]) == {"technical_status_counts", "cases_requiring_human_review"}


def test_control_preflights_in_full_without_bundle_and_only_after_human_review(tmp_path):
    corpus = load_acceptance_control()
    config = replace(load_config().judge, enabled=True, url="https://invalid.example", model="fake")
    review_document = review_template(corpus, config.prompt.path, "acceptance_control")
    review_document["reviewer"] = "Human Reviewer"
    review_document["reviewed_at"] = "2026-12-09T12:00:00Z"
    for row in review_document["cases"]:
        row["accepted"] = True
    review = tmp_path / "control-review.json"
    review.write_text(json.dumps(review_document), encoding="utf-8")
    document = asyncio.run(calibrate(
        config=config, corpus=corpus, case_ids=[], output=tmp_path / "control-result.json",
        review=review, client_factory=FakeClient, cohort_role="acceptance_control"))
    assert document["cohort_role"] == "acceptance_control"
    assert document["provenance"]["selected_case_count"] == 9
    assert len(FakeClient.instances[-1].messages) == 27
    payload = json.loads(FakeClient.instances[-1].messages[0][1]["content"])
    assert payload["candidate_expected_cards"][0]["reference_basis"] == \
        "expected_finding_card_not_observed_evidence"


@pytest.mark.parametrize(("cohort_role", "loader"), [
    ("rubric_tuning", load_calibration_corpus),
    ("acceptance_control", load_acceptance_control),
])
def test_v2_writer_output_round_trips_through_offline_report_reader(
        tmp_path, cohort_role, loader):
    corpus = loader()
    config = replace(load_config().judge, enabled=True,
                     url="https://invalid.example", model="fake")
    review_document = review_template(corpus, config.prompt.path, cohort_role)
    review_document.update(reviewer="Human Reviewer", reviewed_at="2026-12-09T12:00:00Z")
    for row in review_document["cases"]:
        row["accepted"] = True
    review = tmp_path / f"{cohort_role}-review.json"
    review.write_text(json.dumps(review_document), encoding="utf-8")
    output = tmp_path / f"{cohort_role}-result.json"

    selected = [] if cohort_role == "acceptance_control" else [corpus["cases"][0]["id"]]
    written = asyncio.run(calibrate(
        config=config, corpus=corpus, case_ids=selected, output=output,
        review=review, client_factory=FakeClient, cohort_role=cohort_role))
    read = build_calibration_report([output])

    assert written["schema_version"] == 2
    assert written["cohort_role"] == cohort_role
    expected_ids = sorted(case["id"] for case in corpus["cases"]) if not selected else selected
    assert read["baseline"]["case_ids"] == expected_ids


def test_control_partial_selection_is_rejected_by_direct_api(tmp_path):
    corpus = load_acceptance_control()
    config = replace(load_config().judge, enabled=True, url="https://invalid.example", model="fake")
    review_document = review_template(corpus, config.prompt.path, "acceptance_control")
    review_document.update(reviewer="Human Reviewer", reviewed_at="2026-12-09T12:00:00Z")
    for row in review_document["cases"]:
        row["accepted"] = True
    review = tmp_path / "control-review.json"
    review.write_text(json.dumps(review_document), encoding="utf-8")
    with pytest.raises(ValueError, match="case selection"):
        asyncio.run(calibrate(config=config, corpus=corpus, case_ids=[corpus["cases"][0]["id"]],
                              output=tmp_path / "partial.json", review=review,
                              client_factory=FakeClient, cohort_role="acceptance_control"))


def test_review_and_run_reject_modified_or_wrong_bundled_corpus(tmp_path):
    rubric = ROOT / "prompts" / "judge.md"
    modified = deepcopy(load_calibration_corpus())
    modified["cases"][0]["finding"] += " changed"
    with pytest.raises(ValueError, match="exact bundled"):
        review_template(modified, rubric)
    with pytest.raises(ValueError, match="exact bundled"):
        review_template(load_acceptance_control(), rubric, "rubric_tuning")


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


def test_required_import_cycle_evidence_uses_explicit_bundle_root(tmp_path, monkeypatch):
    oracle = load_project(ROOT / "projects" / "import_cycle")
    cards = list(oracle.expected_findings)
    with pytest.raises(ValueError, match="explicit --bundle-root"):
        _technical_evidence(cards, oracle, None)

    requested = {}

    class BoundBundle:
        binding = {"manifest": "independently-verified"}

        def select_for_judging(self, selected):
            requested["cards"] = list(selected)
            return {"graph": {"status": "available", "findings": [
                {"finding_id": "ISSUE-001", "status": "available", "rows": []},
            ]}}

    def fake_loader(manifest, loaded_oracle):
        requested["manifest"] = manifest
        requested["oracle"] = loaded_oracle
        return BoundBundle()

    monkeypatch.setattr("benchmarks.evidence.load_evidence_bundle", fake_loader)
    bundle_root = tmp_path / "explicit-bundles"
    evidence = _technical_evidence(cards, oracle, bundle_root)

    assert requested["manifest"] == bundle_root / "import_cycle" / "manifest.json"
    assert requested["oracle"] is oracle
    assert requested["cards"] == cards
    assert evidence["graph"]["status"] == "available"


def test_entire_corpus_is_preflighted_before_client_creation(tmp_path):
    corpus = deepcopy(load_calibration_corpus())
    corpus["cases"][-1]["source_refs"][0]["anchor"] = "not the source line"
    FakeClient.instances.clear()
    _, review = _review_file(tmp_path)
    with pytest.raises(ValueError, match="exact bundled"):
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

    with pytest.raises(ValueError, match="exact bundled"):
        asyncio.run(calibrate(config=load_config().judge, corpus=corpus, case_ids=["tags-correct"],
                               output=tmp_path / "wrong-line.json", review=review, client_factory=FakeClient))

    ref["line"] -= 1
    ref["anchor"] = ref["anchor"].upper()
    with pytest.raises(ValueError, match="exact bundled"):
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
