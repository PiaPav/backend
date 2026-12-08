import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.config import load_config
from benchmarks.run_result import build_run_result
from benchmarks.reports.build_report import build_report
from benchmarks.saved_judging import _source, judge_saved_run, review_reasons, write_judge_evidence
from benchmarks.tests.test_stage3_result import inputs  # noqa: F401 - shared fixture


class Scripted:
    def __init__(self, matched_id="ISSUE-001"):
        self.payloads = []
        self.matched_id = matched_id

    async def evaluate(self, messages):
        self.payloads.append(json.loads(messages[1]["content"]))
        return dict(matched_issue_id=self.matched_id, verdict="confirmed", category_score=2,
                    location_score=2, evidence_score=3, severity_score=2, recommendation_score=2,
                    unsupported_claims=["fixture-private-text"], confidence=1)


def _judge(path, inputs, evaluator, config=None, manifest_path=None):
    oracle, effective, _, _ = inputs
    return asyncio.run(judge_saved_run(path, oracle.project_dir, effective=effective,
                                       config=config or load_config().judge, evaluator=evaluator,
                                       manifest_path=manifest_path))


def test_fixture_sidecar_is_write_once_and_preserves_run_bytes(inputs, tmp_path):
    oracle, resolved, envelope, telemetry = inputs
    issue = dict(envelope.llm_analysis["issues"][0], title="Dependency cycle",
                 evidence=("import: package_a/service.py and package_b/repository.py "
                           "form a mutual dependency"))
    envelope = replace(envelope, llm_analysis=dict(
        issues=[issue, envelope.llm_analysis["issues"][1]], strengths=[]))
    inputs = oracle, resolved, envelope, telemetry
    run_path = tmp_path / "run_result.json"
    raw = json.dumps(build_run_result(*inputs), indent=2).encode() + b"\n"
    run_path.write_bytes(raw)
    evaluator = Scripted()
    evidence = _judge(run_path, inputs, evaluator)
    assert evidence["schema_version"] == 1 and evidence["matcher_version"] == 3
    assert evidence["mode"] == "fixture"
    assert evidence["run_sha256"] == hashlib.sha256(raw).hexdigest()
    assert evidence["run_id"] == "stage3"
    judged, unmatched = evidence["findings"]
    assert (judged["finding_index"], unmatched["finding_index"]) == (0, 1)
    assert judged["consensus"]["matched_issue_id"] == "ISSUE-001"
    assert unmatched["expected_issue_ids"] == []
    assert unmatched["consensus"]["requires_human_review"]
    assert all(vote["status"] == "judge_error" for vote in unmatched["evaluations"])
    assert any(row["finding_index"] == 1 for row in evidence["reviewer_queue"])
    repeats = evidence["rubric"]["evaluations_per_finding"]
    assert len(evaluator.payloads) == 2 * repeats
    assert evaluator.payloads[repeats]["candidate_expected_cards"] == []
    payload = evaluator.payloads[0]
    assert [card["id"] for card in payload["candidate_expected_cards"]] == ["ISSUE-001"]
    assert "strengths" not in payload
    assert set(payload) == {"finding", "candidate_expected_cards", "relevant_evidence"}
    assert set(payload["relevant_evidence"]) == {"source", "graph", "metrics"}
    assert payload["relevant_evidence"]["source"]["status"] == "available"
    assert "text" not in judged["evidence"]["source"]
    assert "fixture-private-text" not in json.dumps(evidence)
    target = write_judge_evidence(tmp_path / "judge_evidence.json", evidence)
    assert json.loads(target.read_bytes()) == evidence
    with pytest.raises(FileExistsError):
        write_judge_evidence(target, {})
    with pytest.raises(FileExistsError):
        write_judge_evidence(run_path, evidence)
    assert run_path.read_bytes() == raw


@pytest.mark.parametrize("field, message", [
    ("oracle", "oracle identity"), ("indices", "candidate indices"), ("ids", "candidate indices"),
    ("rubric", "rubric"), ("scope", "effective configuration"), ("schema", "invalid Stage 3 run_result"),
])
def test_rejects_invalid_input_before_evaluator(inputs, tmp_path, field, message):
    run = build_run_result(*inputs)
    rows = run["deterministic_evaluation"]["candidate_matches"]
    if field == "oracle":
        run["project_sha256"] = "0" * 64
    elif field == "indices":
        rows.reverse()
    elif field == "ids":
        rows[0]["expected_issue_ids"] = ["ISSUE-999"]
    elif field == "rubric":
        run["judge_config"]["prompt_sha256"] = "0" * 64
    elif field == "scope":
        run["configuration_sha256"] = "0" * 64
    else:
        run["schema_version"] = 2
    path = tmp_path / "run_result.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    evaluator = Scripted()
    with pytest.raises(ValueError, match=message):
        _judge(path, inputs, evaluator)
    assert not evaluator.payloads


def test_out_of_candidate_decision_is_unresolved(inputs, tmp_path):
    path = tmp_path / "run_result.json"
    path.write_text(json.dumps(build_run_result(*inputs)), encoding="utf-8")
    evidence = _judge(path, inputs, Scripted("ISSUE-999"))
    finding = evidence["findings"][0]
    assert all(item["status"] == "judge_error" for item in finding["evaluations"])
    assert finding["consensus"]["requires_human_review"]
    assert "unresolved_consensus" in evidence["reviewer_queue"][0]["reasons"]


@pytest.mark.parametrize("verdict, review", [("unsupported", False), ("novel", True), ("abstain", True)])
def test_unmatched_finding_uses_evaluator_verdict(inputs, tmp_path, verdict, review):
    class UnmatchedEvaluator(Scripted):
        async def evaluate(self, messages):
            result = await super().evaluate(messages)
            if not self.payloads[-1]["candidate_expected_cards"]:
                result.update(matched_issue_id=None, verdict=verdict)
            return result

    path = tmp_path / "run_result.json"
    path.write_text(json.dumps(build_run_result(*inputs)), encoding="utf-8")
    artifact = _judge(path, inputs, UnmatchedEvaluator())
    decision = artifact["findings"][1]["consensus"]
    assert decision["verdict"] == verdict
    assert decision["requires_human_review"] is review
    assert [row["reasons"] for row in artifact["reviewer_queue"] if row["finding_index"] == 1] == (
        [["unresolved_consensus"]] if review else [])


def test_source_is_anchored_bounded_and_scope_gated(tmp_path):
    (tmp_path / "source.py").write_text("# filler\n" * 25 + "def relevant(): pass\n" + "# end\n" * 25)
    result = _source(tmp_path, "source.py", True, ["package.relevant"])
    assert result["start_line"] <= 26 <= result["end_line"]
    assert result["end_line"] - result["start_line"] < 16
    assert "def relevant" in result["text"]
    assert _source(tmp_path, "source.py", True, [])["reason"] == "no_snippet_anchor"
    assert _source(tmp_path, "source.py", False, [])["reason"] == "outside_effective_scope"
    assert _source(tmp_path, "../source.py", True, [])["status"] == "missing"


def test_v2_evidence_is_reextracted_for_report_replay(inputs, tmp_path):
    oracle, resolved, envelope, telemetry = inputs
    issue = dict(envelope.llm_analysis["issues"][0], title="Dependency cycle",
                 evidence=("import: package_a/service.py and package_b/repository.py "
                           "form a mutual dependency"))
    envelope = replace(envelope, llm_analysis=dict(
        issues=[issue, envelope.llm_analysis["issues"][1]], strengths=[]))
    inputs = oracle, resolved, envelope, telemetry
    run = build_run_result(*inputs)
    run_path = tmp_path / "run.json"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    manifest = Path(__file__).resolve().parents[1] / "producer_exports" / "import_cycle" / "manifest.json"
    sidecar = _judge(run_path, inputs, Scripted(), manifest_path=manifest)

    assert sidecar["schema_version"] == 2
    assert sidecar["findings"][0]["evidence"]["graph"]["status"] == "available"
    assert sidecar["findings"][1]["evidence"]["graph"]["status"] == "missing"
    slot = {key: run[key] for key in ("project_id", "project_version", "project_sha256",
                                      "configuration_id", "configuration_sha256", "repeat")}
    plan = {"schema_version": 1, "slots": [slot]}
    report = build_report(plan, [oracle], [run_path], [sidecar], manifests={run["run_id"]: manifest})
    assert report["configurations"][run["configuration_id"]]["adjudication"]["judge_artifacts"] == 1

    with pytest.raises(ValueError, match="requires a bound evidence manifest"):
        build_report(plan, [oracle], [run_path], [sidecar])
    sidecar["findings"][0]["evidence"]["graph"]["findings"][0]["rows"] = []
    with pytest.raises(ValueError, match="replay evidence"):
        build_report(plan, [oracle], [run_path], [sidecar], manifests={run["run_id"]: manifest})


def test_v2_required_evidence_is_checked_per_card_not_by_aggregate_availability(inputs):
    oracle = inputs[0]
    required = next(card for card in oracle.expected_findings if card.required_data.graph)
    other = replace(required, id="ISSUE-OTHER",
                    required_data=replace(required.required_data, graph=False))
    cards = [required, other]
    evidence = {
        "source": {"status": "available"},
        "graph": {"status": "available", "schema_version": 1, "findings": [
            {"finding_id": other.id, "status": "available", "rows": []},
            {"finding_id": required.id, "status": "unavailable", "reason": "evidence_not_found"},
        ]},
        "metrics": {"status": "missing", "reason": "evidence_not_found",
                    "schema_version": 1, "findings": []},
    }
    unresolved = SimpleNamespace(requires_human_review=False, matched_issue_id=None)
    assert "required_graph_missing" in review_reasons(unresolved, cards, evidence)
    matched_other = SimpleNamespace(requires_human_review=False, matched_issue_id=other.id)
    assert "required_graph_missing" not in review_reasons(matched_other, cards, evidence)
