import asyncio
import hashlib
import json
import socket
from dataclasses import replace
from pathlib import Path

import pytest

from benchmarks.config import load_config
from benchmarks.experiment_plan import build_plan
from benchmarks.project import load_project
from benchmarks.reports.build_report import build_report, render_json
from benchmarks.run_result import build_run_result
from benchmarks.run_store import save_direct_technical_run
from benchmarks.saved_judging import judge_saved_run, write_judge_evidence
from benchmarks.tests.test_stage3_result import inputs  # noqa: F401 - Stage3 producer inputs


@pytest.fixture
def offline_loop(monkeypatch):
    # Windows initializes the event loop's internal wakeup socket pair first.
    loop = asyncio.new_event_loop()

    def deny_network(*args, **kwargs):
        pytest.fail("Unexpected network access in saved Stage3 replay")

    try:
        with monkeypatch.context() as guard:
            for name in ("connect", "connect_ex", "bind", "listen", "send", "sendall", "sendto"):
                guard.setattr(socket.socket, name, deny_network)
            for name in ("create_connection", "getaddrinfo", "gethostbyname", "gethostbyname_ex"):
                guard.setattr(socket, name, deny_network)
            yield loop
    finally:
        loop.close()


@pytest.mark.parametrize("project_id", ["import_cycle", "mixed_project"])
def test_saved_stage3_artifacts_replay_offline(offline_loop, inputs, tmp_path, project_id):
    oracle, resolved, envelope, telemetry = inputs
    root = Path(__file__).resolve().parents[1] / "projects"
    requires_graph = project_id == "import_cycle"
    issue = envelope.llm_analysis["issues"][0]
    if requires_graph:
        issue = dict(issue, title="Dependency cycle",
                     evidence=("imports:package_a/service.py->package_b/repository.py; "
                               "the files form a mutual dependency"))
    else:
        oracle = load_project(root / project_id)
        issue = dict(title="Shared mutable default in add_tag", severity="medium",
                     description="Mutable default shares tags across calls that omit the list.",
                     location="defaults.py", evidence="In defaults.py, tags.append(tag) mutates the default list.",
                     recommendation="Default to None and allocate a list only when tags is None.")
    envelope = replace(envelope, project_id=project_id, llm_analysis=dict(issues=[issue], strengths=[]))
    telemetry = dict(telemetry, project_id=project_id)
    run = build_run_result(oracle, resolved, envelope, telemetry)
    saved = save_direct_technical_run(envelope, tmp_path, telemetry=telemetry, run_result=run)
    run_path = saved.with_name("run_result.json")
    raw = run_path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    deterministic = json.loads(raw)["deterministic_evaluation"]
    assert deterministic["candidate_matches"] == [dict(finding_index=0, expected_issue_ids=["ISSUE-001"])]
    assert deterministic["violations"] == []
    config = load_config()
    projects = [load_project(path.parent) for path in root.glob("*/benchmark.yml")]
    plan = build_plan(config, projects)
    calls = []

    class Evaluator:
        async def evaluate(self, messages):
            payload = json.loads(messages[1]["content"])
            card, = payload["candidate_expected_cards"]
            calls.append(card["id"])
            assert card["required_data"]["graph"] is requires_graph
            if not requires_graph:
                assert card["required_data"]["source"] is True
                source = payload["relevant_evidence"]["source"]
                assert (source["status"], source["path"]) == ("available", "defaults.py")
                assert "tags: list[str] = []" in source["text"]
                assert "tags.append(tag)" in source["text"]
            return dict(matched_issue_id="ISSUE-001", verdict="confirmed", category_score=2,
                        location_score=2, evidence_score=3, severity_score=2,
                        recommendation_score=2, unsupported_claims=[], confidence=1)

    evidence = offline_loop.run_until_complete(judge_saved_run(
        run_path, oracle.project_dir, effective=resolved, config=config.judge, evaluator=Evaluator()))
    assert calls == ["ISSUE-001"] * evidence["rubric"]["evaluations_per_finding"]
    assert calls and evidence["run_sha256"] == digest
    finding, = evidence["findings"]
    assert finding["evidence"]["graph"] == dict(status="missing", reason="not_replayed")
    assert finding["consensus"]["verdict"] == "confirmed"
    assert finding["consensus"]["matched_issue_id"] == "ISSUE-001"
    assert finding["consensus"]["requires_human_review"] is False
    reasons = ["required_graph_missing"] if requires_graph else []
    assert evidence["reviewer_queue"] == (
        [dict(finding_index=0, expected_issue_ids=["ISSUE-001"], reasons=reasons)] if reasons else [])
    evidence_path = write_judge_evidence(saved.with_name("judge_evidence.json"), evidence)

    def report(paths):
        return build_report(plan, projects, [run_path], paths,
                            baseline_configuration_id=resolved.configuration_id)

    before = report([])["configurations"][resolved.configuration_id]
    assert before["adjudication"]["assessed"] == 0
    replay = report([evidence_path])
    group = replay["configurations"][resolved.configuration_id]
    assert group["technical"]["observed"] == group["technical"]["passed"] == 1
    assessed = int(not requires_graph)
    assert group["adjudication"] == dict(eligible=1, judge_artifacts=1, assessed=assessed, coverage=float(assessed))
    slot, = [slot for slot in group["slots"] if slot["run_id"] == envelope.run_id]
    assert (slot["project_id"], slot["run_sha256"]) == (project_id, digest)
    assert slot["quality_status"] == ("incomplete_judge" if requires_graph else "assessed")
    assert slot["reviewer_queue"] == (
        [dict(finding_index=0, expected_issue_ids=["ISSUE-001"], reasons=reasons)] if reasons else [])
    assert group["quality"]["counts"]["confirmed_findings"] == assessed
    if requires_graph:
        assert slot["q"] is None
        assert group["quality"]["precision"] is None
    else:
        assert group["quality"]["precision"] == 1.0
        assert group["quality"]["unsupported_proxy"] == 0.0
    assert render_json(replay) == render_json(report([evidence_path]))
    assert run_path.read_bytes() == raw


@pytest.mark.parametrize("embedded", [dict(judge_evaluations=[{"status": "completed", "result": {}}]),
                                     dict(aggregated_evaluation={}), dict(judge_evaluations=None)])
def test_both_consumers_reject_embedded_judgement_offline(offline_loop, inputs, tmp_path, embedded):
    oracle, resolved, _, _ = inputs
    run = dict(build_run_result(*inputs), **embedded)
    path = tmp_path / "run_result.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    plan = dict(schema_version=1, slots=[{key: run[key] for key in (
        "project_id", "project_version", "project_sha256", "configuration_id", "configuration_sha256", "repeat")}])

    class Evaluator:
        async def evaluate(self, messages):
            pytest.fail("unexpected evaluator call")

    with pytest.raises(ValueError, match="invalid Stage 3 run_result"):
        offline_loop.run_until_complete(judge_saved_run(path, oracle.project_dir, effective=resolved,
                                                        config=load_config().judge, evaluator=Evaluator()))
    with pytest.raises(ValueError, match="invalid Stage 3 run_result"):
        build_report(plan, [oracle], [path])


def test_clean_finding_reaches_false_positive_metric_offline(offline_loop, inputs, tmp_path):
    _, resolved, envelope, telemetry = inputs
    oracle = load_project(Path(__file__).resolve().parents[1] / "projects" / "clean_project")
    envelope = replace(envelope, project_id=oracle.project_id, llm_analysis=dict(
        issues=[envelope.llm_analysis["issues"][0]], strengths=[]))
    run = build_run_result(oracle, resolved, envelope, dict(telemetry, project_id=oracle.project_id))
    path = tmp_path / "run_result.json"
    path.write_text(json.dumps(run), encoding="utf-8")
    plan = dict(schema_version=1, slots=[{key: run[key] for key in (
        "project_id", "project_version", "project_sha256", "configuration_id", "configuration_sha256", "repeat")}])

    class Evaluator:
        async def evaluate(self, messages):
            assert json.loads(messages[1]["content"])["candidate_expected_cards"] == []
            return dict(matched_issue_id=None, verdict="unsupported", category_score=0, location_score=0,
                        evidence_score=0, severity_score=0, recommendation_score=0, unsupported_claims=[], confidence=1)

    evidence = offline_loop.run_until_complete(judge_saved_run(path, oracle.project_dir, effective=resolved,
                                                               config=load_config().judge, evaluator=Evaluator()))
    assert evidence["reviewer_queue"] == []
    sidecar = write_judge_evidence(tmp_path / "judge_evidence.json", evidence)
    group = build_report(plan, [oracle], [path], [sidecar])["configurations"][resolved.configuration_id]
    assert group["adjudication"]["assessed"] == 1
    assert group["quality"]["clean_fp_rate"] == 1
