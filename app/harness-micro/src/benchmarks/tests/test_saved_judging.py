import asyncio
import hashlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.config import load_config
from benchmarks.evaluators.judge_client import JudgeTechnicalResult
from benchmarks.evaluators.matcher import DIAGNOSTIC_MATCHER_VERSION, MATCHER_VERSION
from benchmarks.run_result import build_run_result
from benchmarks.reports.build_report import build_report
from benchmarks.saved_judging import (main, _source, judge_saved_run, judge_saved_run_live,
                                      review_reasons, write_judge_evidence)
from benchmarks.tests.test_artifacts import _write_opaque_export
from benchmarks.tests.test_stage3_result import inputs  # noqa: F401 - shared fixture
from benchmarks.reports import build_report as build_report_module
from benchmarks import saved_judging as saved_judging_module


class Scripted:
    def __init__(self, matched_id="ISSUE-001"):
        self.payloads = []
        self.system_prompts = []
        self.matched_id = matched_id

    async def evaluate(self, messages):
        self.system_prompts.append(messages[0]["content"])
        self.payloads.append(json.loads(messages[1]["content"]))
        return dict(matched_issue_id=self.matched_id, verdict="confirmed", category_score=2,
                    location_score=2, evidence_score=3, severity_score=2, recommendation_score=2,
                    unsupported_claims=["fixture-private-text"], confidence=1)


class ScriptedLiveClient:
    def __init__(self, config, events):
        self.events = events
        self.calls = 0

    async def __aenter__(self):
        self.events.append("connect")
        return self

    async def __aexit__(self, *args):
        self.events.append("close")

    async def evaluate(self, messages):
        payload = json.loads(messages[1]["content"])
        ids = [card["id"] for card in payload["candidate_expected_cards"]]
        self.calls += 1
        decision = dict(matched_issue_id=ids[0] if ids else None,
                        verdict="confirmed" if ids else "unsupported", category_score=2,
                        location_score=2, evidence_score=3, severity_score=2,
                        recommendation_score=2, unsupported_claims=["never persist me"], confidence=1)
        return JudgeTechnicalResult("completed", decision, None, "private-model",
                                    f"private-id-{self.calls}", {"total_tokens": 99}, .5, 0)


@pytest.fixture
def verified_test_bundle(tmp_path, monkeypatch):
    class Bundle:
        binding = {"fixture_bundle": "verified"}

        def select_for_judging(self, cards):
            rows = [{"finding_id": card.id, "status": "unavailable", "reason": "evidence_not_found"}
                    for card in cards]
            return {
                "graph": {"status": "missing", "reason": "evidence_not_found",
                          "schema_version": 1, "findings": rows},
                "metrics": {"status": "missing", "reason": "evidence_not_found",
                            "schema_version": 1, "findings": rows},
            }

    manifest = tmp_path / "verified-manifest.json"
    loader = lambda path, project: Bundle()
    monkeypatch.setattr("benchmarks.saved_judging.load_evidence_bundle", loader)
    monkeypatch.setattr(build_report_module, "load_evidence_bundle", loader)
    return manifest


@pytest.fixture
def synthetic_live_snapshot():
    config = replace(load_config().judge, enabled=True, url="https://judge.invalid/v1",
                     model="synthetic-judge-model")

    def make(run_inputs):
        run = build_run_result(*run_inputs)
        run["judge_config"].update(
            enabled=config.enabled, url=config.url, model=config.model,
            temperature=config.temperature, timeout_seconds=config.timeout_seconds,
            max_transport_retries=config.max_transport_retries,
        )
        return config, run

    return make


@pytest.fixture
def full_source_manifest(tmp_path, inputs):
    oracle = inputs[0]
    export = tmp_path / "full-source-export"
    export.mkdir()
    manifest, _ = _write_opaque_export(export)
    shutil.rmtree(export / "source")
    shutil.copytree(oracle.project_dir / "project", export / "source")
    return manifest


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
    assert evidence["schema_version"] == 1 and evidence["matcher_version"] == MATCHER_VERSION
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


def test_v5_diagnostics_are_advisory_reproducible_and_all_cards_are_judged(inputs, tmp_path):
    oracle, resolved, envelope, telemetry = inputs
    invalid_issue = dict(
        envelope.llm_analysis["issues"][0], location="missing/package_a/service.py")
    envelope = replace(envelope, llm_analysis=dict(
        envelope.llm_analysis,
        issues=[invalid_issue, *envelope.llm_analysis["issues"][1:]],
    ))
    inputs = oracle, resolved, envelope, telemetry
    run = build_run_result(*inputs)
    original_violations = json.loads(json.dumps(run["deterministic_evaluation"]["violations"]))
    path = tmp_path / "run.json"
    raw = json.dumps(run).encode()
    path.write_bytes(raw)
    evaluator = Scripted()

    sidecar = asyncio.run(judge_saved_run(
        path, oracle.project_dir, effective=resolved, config=load_config().judge,
        evaluator=evaluator, diagnostic_matcher=True,
    ))

    all_ids = [card.id for card in oracle.expected_findings]
    assert sidecar["matcher_version"] == DIAGNOSTIC_MATCHER_VERSION
    assert all(row["expected_issue_ids"] == all_ids for row in sidecar["findings"])
    assert all([card["id"] for card in payload["candidate_expected_cards"]] == all_ids
               for payload in evaluator.payloads)
    assert all("matcher_diagnostics" in payload for payload in evaluator.payloads)
    assert all("advisory routing signals only" in prompt for prompt in evaluator.system_prompts)
    assert run["deterministic_evaluation"]["violations"] == original_violations
    invalid = next(row for row in sidecar["findings"]
                   if "invalid_location" in row["matcher_diagnostics"]["violation_codes"])
    assert invalid["matcher_diagnostics"]["suggested_issue_ids"] == []
    assert invalid["evidence"]["source"]["status"] == "missing"
    assert path.read_bytes() == raw

    slot = {key: run[key] for key in ("project_id", "project_version", "project_sha256",
                                      "configuration_id", "configuration_sha256", "repeat")}
    plan = {"schema_version": 1, "slots": [slot]}
    report = build_report(plan, [oracle], [path], [sidecar])
    assert report["configurations"][run["configuration_id"]]["adjudication"]["judge_artifacts"] == 1
    assert report["configurations"][run["configuration_id"]]["mvp_detection"][
        "projects"][oracle.project_id]["issues"]["ISSUE-001"]["detected"] == 1

    damaged = json.loads(json.dumps(sidecar))
    damaged["findings"][0]["matcher_diagnostics"]["violation_codes"].append("invalid_location")
    with pytest.raises(ValueError, match="diagnostics"):
        build_report(plan, [oracle], [path], [damaged])


def test_v5_full_project_source_uses_verified_snapshot_without_persisting_text(
        inputs, tmp_path, full_source_manifest):
    oracle, resolved, envelope, telemetry = inputs
    run = build_run_result(*inputs)
    path = tmp_path / "run.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    manifest = full_source_manifest
    evaluator = Scripted()

    sidecar = asyncio.run(judge_saved_run(
        path, oracle.project_dir, effective=resolved, config=load_config().judge,
        evaluator=evaluator, manifest_path=manifest, diagnostic_matcher=True,
        full_project_source=True,
    ))

    source = evaluator.payloads[0]["relevant_evidence"]["source"]
    assert {row["path"] for row in source["files"]} >= {
        "package_a/service.py", "package_b/repository.py"}
    assert all(row["start_line"] == 1 for row in source["files"])
    def contains_text_key(value):
        if isinstance(value, dict):
            return "text" in value or any(contains_text_key(item) for item in value.values())
        if isinstance(value, list):
            return any(contains_text_key(item) for item in value)
        return False

    assert all(not contains_text_key(finding["evidence"]["source"])
               for finding in sidecar["findings"])
    assert not contains_text_key(sidecar["source_metadata"])
    assert sidecar["findings"][0]["evidence"]["source"] == {"mode": "full"}

    slot = {key: run[key] for key in ("project_id", "project_version", "project_sha256",
                                      "configuration_id", "configuration_sha256", "repeat")}
    plan = {"schema_version": 1, "slots": [slot]}
    build_report(plan, [oracle], [path], [sidecar], manifests={run["run_id"]: manifest})
    damaged = json.loads(json.dumps(sidecar))
    damaged["source_metadata"]["size_bytes"] += 1
    with pytest.raises(ValueError, match="full source metadata"):
        build_report(plan, [oracle], [path], [damaged], manifests={run["run_id"]: manifest})

    snippet_run = dict(run, run_id=f'{run["run_id"]}-snippet', repeat=run["repeat"] + 1)
    snippet_path = tmp_path / "snippet-run.json"
    snippet_path.write_text(json.dumps(snippet_run), encoding="utf-8")
    snippet = asyncio.run(judge_saved_run(
        snippet_path, oracle.project_dir, effective=resolved, config=load_config().judge,
        evaluator=Scripted(), manifest_path=manifest, diagnostic_matcher=True,
    ))
    snippet_slot = {key: snippet_run[key] for key in (
        "project_id", "project_version", "project_sha256", "configuration_id",
        "configuration_sha256", "repeat")}
    mixed_plan = {"schema_version": 1, "slots": [slot, snippet_slot]}
    manifests = {run["run_id"]: manifest, snippet_run["run_id"]: manifest}
    build_report({"schema_version": 1, "slots": [snippet_slot]}, [oracle],
                 [snippet_path], [snippet], manifests={snippet_run["run_id"]: manifest})
    with pytest.raises(ValueError, match="snippet and full source"):
        build_report(mixed_plan, [oracle], [path, snippet_path], [sidecar, snippet],
                     manifests=manifests)


def test_v5_full_project_source_overflow_fails_before_judge(
        inputs, tmp_path, monkeypatch, full_source_manifest):
    oracle, resolved, _, _ = inputs
    path = tmp_path / "run.json"
    path.write_text(json.dumps(build_run_result(*inputs)), encoding="utf-8")
    manifest = full_source_manifest
    evaluator = Scripted()
    monkeypatch.setattr(saved_judging_module, "_SOURCE_BYTES", 1)

    with pytest.raises(ValueError, match="byte limit"):
        asyncio.run(judge_saved_run(
            path, oracle.project_dir, effective=resolved, config=load_config().judge,
            evaluator=evaluator, manifest_path=manifest, diagnostic_matcher=True,
            full_project_source=True,
        ))
    assert not evaluator.payloads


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


def test_live_requires_explicit_flag(capsys):
    assert main(["judge", "--config-dir", "unused", "--run", "unused", "--project-dir", "unused",
                 "--manifest", "unused", "--output", "unused"]) != 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "saved_judging: live judging failed\n"


def test_cli_unknown_arguments_are_not_echoed(capsys):
    assert main(["--unknown", "secret-argument"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "saved_judging: live judging failed\n"
    assert "secret-argument" not in captured.err


def test_live_preflights_then_uses_lifecycle_and_writes_sanitized_v2(
        inputs, tmp_path, verified_test_bundle, synthetic_live_snapshot):
    oracle, effective, envelope, telemetry = inputs
    issue = dict(
        envelope.llm_analysis["issues"][0],
        title="Циклическая зависимость между пакетами package_a и package_b",
        description=("Модули ссылаются друг на друга встречными импортами: "
                     "package_a/service.py импортирует package_b.repository, а "
                     "package_b/repository.py импортирует package_a.service."),
        location="package_a/service.py; package_b/repository.py",
        evidence=("package_a/service.py: `from package_b import repository`; "
                  "package_b/repository.py: `from package_a import service`, "
                  "`return service.load_item(item_id)`."),
    )
    envelope = replace(envelope, llm_analysis=dict(
        issues=[issue, envelope.llm_analysis["issues"][1]], strengths=[]))
    inputs = oracle, effective, envelope, telemetry
    config, run = synthetic_live_snapshot(inputs)
    run_path = tmp_path / "run.json"
    raw = json.dumps(run).encode()
    run_path.write_bytes(raw)
    manifest = verified_test_bundle
    output = tmp_path / "live.json"
    events = []
    factory = lambda config: ScriptedLiveClient(config, events)

    result = asyncio.run(judge_saved_run_live(
        run_path, oracle.project_dir, effective=effective, config=config,
        manifest_path=manifest, output_path=output, client_factory=factory))

    assert events == ["connect", "close"]
    assert result["schema_version"] == 2 and result["mode"] == "live"
    assert result["evidence_binding"]
    assert [finding["expected_issue_ids"] for finding in result["findings"]] == [
        ["ISSUE-001"], [],
    ]
    assert result["judge_config"] == json.loads(raw)["judge_config"]
    assert "api_key_env" not in result["judge_config"]
    assert json.loads(output.read_text(encoding="utf-8")) == result
    encoded = output.read_text(encoding="utf-8")
    assert not any(value in encoded for value in ("never persist me", "private-model", "private-id", "total_tokens"))
    completed = result["findings"][0]["evaluations"][0]
    assert set(completed) == {"finding_index", "evaluation_repeat", "status", "result",
                              "unsupported_claim_count"}
    assert completed["unsupported_claim_count"] == 1
    assert completed["result"]["unsupported_claims"] == []
    slot = {key: json.loads(raw)[key] for key in (
        "project_id", "project_version", "project_sha256", "configuration_id",
        "configuration_sha256", "repeat",
    )}
    report = build_report(
        {"schema_version": 1, "slots": [slot]}, [oracle], [run_path], [output],
        manifests={envelope.run_id: manifest},
    )
    report_slot = report["configurations"][effective.configuration_id]["slots"][0]
    assert report["mode"] == report["judge_origin"] == "live"
    assert report_slot["judge_origin"] == "live"
    assert report_slot["run_sha256"] == hashlib.sha256(raw).hexdigest()
    assert run_path.read_bytes() == raw


@pytest.mark.parametrize("problem", ["output", "temperature_drift", "model_drift",
                                      "missing_snapshot_field", "disabled"])
def test_live_preflight_fails_before_connect(
        inputs, tmp_path, problem, verified_test_bundle, synthetic_live_snapshot):
    oracle, effective, envelope, telemetry = inputs
    config, run = synthetic_live_snapshot(inputs)
    if problem == "temperature_drift":
        run["judge_config"]["temperature"] += .1
    elif problem == "model_drift":
        run["judge_config"]["model"] += "-other"
    elif problem == "missing_snapshot_field":
        del run["judge_config"]["model"]
    run_path = tmp_path / "run.json"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    output = tmp_path / "live.json"
    if problem == "output":
        output.write_text("keep", encoding="utf-8")
    manifest = verified_test_bundle
    events = []
    if problem == "disabled":
        config = replace(config, enabled=False)
    expected = (
        "invalid Stage 3 run_result"
        if problem == "missing_snapshot_field"
        else "exact judge configuration snapshot"
        if problem in {"temperature_drift", "model_drift"}
        else None
    )
    with pytest.raises((ValueError, FileExistsError, FileNotFoundError), match=expected):
        asyncio.run(judge_saved_run_live(
            run_path, oracle.project_dir, effective=effective, config=config,
            manifest_path=manifest, output_path=output,
            client_factory=lambda config: ScriptedLiveClient(config, events)))
    assert events == []


def test_live_preflight_rejects_actual_missing_manifest(
        inputs, tmp_path, synthetic_live_snapshot):
    oracle, effective, _, _ = inputs
    config, run = synthetic_live_snapshot(inputs)
    run_path = tmp_path / "run.json"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    events = []

    with pytest.raises(FileNotFoundError):
        asyncio.run(judge_saved_run_live(
            run_path, oracle.project_dir, effective=effective, config=config,
            manifest_path=tmp_path / "missing-manifest.json",
            output_path=tmp_path / "live.json",
            client_factory=lambda client_config: ScriptedLiveClient(client_config, events)))
    assert events == []


def test_live_prepares_every_findings_evidence_before_creating_client(
        inputs, tmp_path, monkeypatch, synthetic_live_snapshot):
    oracle, effective, envelope, telemetry = inputs
    config, run = synthetic_live_snapshot(inputs)
    run_path = tmp_path / "run.json"
    run_path.write_text(json.dumps(run), encoding="utf-8")
    output = tmp_path / "live.json"
    events = []

    class LateFailureBundle:
        binding = {"fixture": "verified"}

        def __init__(self):
            self.calls = 0

        def select_for_judging(self, cards):
            self.calls += 1
            if self.calls == 2:
                raise ValueError("late extraction failure")
            return {"graph": {"status": "missing", "reason": "fixture"},
                    "metrics": {"status": "missing", "reason": "fixture"}}

    monkeypatch.setattr("benchmarks.saved_judging.load_evidence_bundle",
                        lambda path, project: LateFailureBundle())
    with pytest.raises(ValueError, match="late extraction failure"):
        asyncio.run(judge_saved_run_live(
            run_path, oracle.project_dir, effective=effective, config=config,
            manifest_path=tmp_path / "verified-manifest.json", output_path=output,
            client_factory=lambda config: ScriptedLiveClient(config, events)))
    assert events == []
    assert not output.exists()
