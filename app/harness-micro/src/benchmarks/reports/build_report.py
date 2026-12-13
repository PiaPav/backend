"""Offline replay of a v1 experiment plan and its saved benchmark artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from pathlib import Path
from statistics import median

from benchmarks.evaluators.judge import consensus
from benchmarks.evaluators.judge_client import is_valid_judge_result
from benchmarks.evaluators.matcher import (LEGACY_MATCHER_VERSION, SUPPORTED_MATCHER_VERSIONS,
                                             DIAGNOSTIC_MATCHER_VERSION,
                                             candidate_matches, matcher_diagnostics)
from benchmarks.config import load_config
from benchmarks.experiment_plan import bind_runs, build_plan
from benchmarks.evidence import load_evidence_bundle
from benchmarks.project import ProjectOracle, load_project
from benchmarks.run_store import _validate_run_id
from benchmarks.saved_judging import EVIDENCE_KINDS, ORACLE_KEYS, RUBRIC_KEYS, SCOPE_KEYS, review_reasons
from benchmarks.stage3_validation import read_stage3_run
from response_models.models import LLMAnalysis


_SEVERITY = {"critical": 4, "high": 3, "medium": 2, "low": 1}
_SCORES = dict(category_score=2, location_score=2, evidence_score=3,
               severity_score=2, recommendation_score=2)
_TOKENS = ("prompt_tokens", "completion_tokens", "total_tokens",
           "prompt_cache_hit_tokens", "prompt_cache_miss_tokens")
_Q = dict(recall=.45, precision=.25, evidence_score=.15,
          location_score=.10, recommendation_score=.05)
_STATUSES = ("passed", "failed", "infrastructure_error")
_CLI_ERROR = "build_report: report generation failed\n"


class _SafeArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError("invalid command line")


def _object(value: object, label: str) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    return value


def _version(value: object, label: str) -> dict:
    row = _object(value, label)
    if type(row.get("schema_version")) is not int or row["schema_version"] != 1:
        raise ValueError(f"invalid {label} schema_version")
    return row


def _judge_version(value: object) -> dict:
    row = _object(value, "judge")
    if type(row.get("schema_version")) is not int or row["schema_version"] not in (1, 2):
        raise ValueError("invalid judge schema_version")
    return row


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _bad_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _decode(raw: bytes) -> dict:
    return _object(json.loads(raw, object_pairs_hook=_unique_pairs,
                              parse_constant=_bad_constant), "artifact")


def _pattern(value: object, pattern: str, label: str) -> str:
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        raise ValueError(f"invalid {label}")
    return value


def _sha(value: object) -> str:
    return _pattern(value, r"[0-9a-f]{64}", "SHA-256")


def _run_id(row: dict) -> str:
    value = row.get("run_id")
    if not isinstance(value, str) or value != value.strip():
        raise ValueError("invalid run_id")
    _validate_run_id(value)
    return value


def _slot(row: dict) -> tuple[str, str, int]:
    project = _pattern(row.get("project_id"), r"[a-z][a-z0-9_]*", "project_id")
    configuration = _pattern(row.get("configuration_id"), r"[A-Za-z0-9][A-Za-z0-9_.-]*",
                             "configuration_id")
    repeat = row.get("repeat")
    if type(repeat) is not int or repeat < 1:
        raise ValueError("invalid repeat")
    _sha(row.get("project_sha256"))
    _sha(row.get("configuration_sha256"))
    return project, configuration, repeat


def _array(value: object, label: str) -> list:
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    return value


def _candidates(run: dict, oracle: ProjectOracle) -> list[list[str]]:
    if run["technical_result"]["status"] != "passed":
        return []
    count = len(run["llm_analysis"]["issues"])
    evaluation = run["deterministic_evaluation"]
    rows = evaluation["candidate_matches"]
    if (not _same(rows, candidate_matches(LLMAnalysis.model_validate(run["llm_analysis"]), oracle,
                                          version=LEGACY_MATCHER_VERSION))
            or any(row["finding_index"] is not None and row["finding_index"] >= count
                   for row in evaluation["violations"])):
        raise ValueError("invalid run candidate indices or IDs")
    return [row["expected_issue_ids"] for row in rows]


def _number(value: object, maximum: float) -> bool:
    return type(value) in (int, float) and 0 <= value <= maximum and math.isfinite(value)


def _same(actual, expected) -> bool:
    # Unlike Python equality, JSON distinguishes booleans from numbers.
    return json.dumps(actual, sort_keys=True, allow_nan=False) == json.dumps(expected, sort_keys=True, allow_nan=False)


def _scope(artifact: dict, run: dict) -> dict:
    if not _same(artifact.get("oracle"), {key: run[key] for key in ORACLE_KEYS}):
        raise ValueError("judge oracle does not match run")
    rubric = _object(artifact.get("rubric"), "rubric")
    expected = {key: run["judge_config"][key] for key in RUBRIC_KEYS}
    threshold = rubric.get("confidence_threshold")
    if (not _number(threshold, 1) or threshold != expected["confidence_threshold"]
            or not _same(dict(rubric, confidence_threshold=threshold),
                         dict(expected, confidence_threshold=threshold))):
        raise ValueError("judge rubric does not match run")
    scope = _object(artifact.get("effective_scope"), "effective_scope")
    if (set(scope) != {*SCOPE_KEYS, "tools", "source_access_configured", "graph_profile_id", "metrics_profile_id"}
            or not _same({key: scope[key] for key in SCOPE_KEYS}, {key: run[key] for key in SCOPE_KEYS})):
        raise ValueError("judge effective_scope does not match run")
    tools = _array(scope["tools"], "tools")
    # Stage 3 stores the scope IDs and configuration fingerprint, not the profile
    # contents or expanded tool list. Check the latter for self-consistency only.
    if (any(not isinstance(tool, str) or not tool for tool in tools) or len(set(tools)) != len(tools)
            or any(not isinstance(scope[key], str) or not scope[key] for key in ("graph_profile_id", "metrics_profile_id"))
            or scope["source_access_configured"] is not (run["tool_budget"] > 0 and
                                                        bool({"GET-CONTENT", "GET-CODE-RANGE"}.intersection(tools)))):
        raise ValueError("invalid judge effective_scope")
    return scope


def _evidence(value, scope: dict, location: str | None, replayed: dict | None = None,
              full_source: dict | None = None) -> dict:
    evidence = _object(value, "evidence")
    missing = {"status": "missing", "reason": "not_replayed"}
    expected_replay = replayed or {"graph": missing, "metrics": missing}
    if (set(evidence) != set(EVIDENCE_KINDS) or
            any(not _same(evidence[k], expected_replay[k]) for k in ("graph", "metrics"))):
        raise ValueError("invalid replay evidence")
    source = _object(evidence["source"], "source evidence")
    if full_source is not None:
        valid = source == {"mode": "full"}
    elif not scope["source_access_configured"]:
        valid = source == {"status": "missing", "reason": "outside_effective_scope"}
    elif location is None:
        valid = source == {"status": "missing", "reason": "no_exact_location"}
    elif source.get("status") == "missing":
        valid = set(source) == {"status", "reason"} and source["reason"] in (
            "source_file_limit", "source_unavailable", "empty_source", "no_snippet_anchor", "snippet_character_limit")
    else:
        start, end = source.get("start_line"), source.get("end_line")
        valid = (set(source) == {"status", "path", "start_line", "end_line", "file_sha256", "snippet_sha256"}
                 and source["status"] == "available" and source["path"] == location
                 and type(start) is int and type(end) is int and 1 <= start <= end < start + 16)
        if valid:
            _sha(source["file_sha256"])
            _sha(source["snippet_sha256"])
    if not valid:
        raise ValueError("invalid source evidence")
    return evidence


def _judgments(artifact: dict, run: dict, candidates: list[list[str]],
                  oracle: ProjectOracle, bundle=None, *, mode: str) -> tuple[list[dict], list[dict], int]:
    matcher_version = artifact.get("matcher_version", LEGACY_MATCHER_VERSION)
    if type(matcher_version) is not int or matcher_version not in SUPPORTED_MATCHER_VERSIONS:
        raise ValueError("invalid judge matcher_version")
    diagnostics = None
    if matcher_version == DIAGNOSTIC_MATCHER_VERSION:
        analysis = LLMAnalysis.model_validate(run["llm_analysis"])
        diagnostics = matcher_diagnostics(analysis, oracle, run["deterministic_evaluation"])
        all_ids = [card.id for card in oracle.expected_findings]
        candidates = [list(all_ids) for _ in analysis.issues]
    elif matcher_version != LEGACY_MATCHER_VERSION:
        candidates = [row["expected_issue_ids"] for row in candidate_matches(
            LLMAnalysis.model_validate(run["llm_analysis"]), oracle, version=matcher_version)]
    scope = _scope(artifact, run)
    source_metadata = None
    if "source_metadata" in artifact:
        source_metadata = artifact["source_metadata"]
        if matcher_version != DIAGNOSTIC_MATCHER_VERSION or bundle is None:
            raise ValueError("full source metadata requires diagnostic v5 and a verified manifest")
        files = bundle.binding["source"]["files"]
        expected_source = {"mode": "full", "file_count": len(files),
                           "size_bytes": sum(row["size_bytes"] for row in files),
                           "source_snapshot_sha256": bundle.binding["source_snapshot_sha256"]}
        if not _same(source_metadata, expected_source):
            raise ValueError("invalid full source metadata")
    settings = run["judge_config"]
    repeats = settings["evaluations_per_finding"]
    if type(repeats) is not int:
        raise ValueError("invalid evaluation repeat setting")
    cards = {card.id: card for card in oracle.expected_findings}
    findings = _array(artifact.get("findings"), "judge findings")
    if len(findings) != len(candidates):
        raise ValueError("invalid finding_index coverage")
    rows, queue = [], []
    for index, (item, ids) in enumerate(zip(findings, candidates)):
        item = _object(item, "judge finding")
        if type(item.get("finding_index")) is not int or item["finding_index"] != index:
            raise ValueError("invalid finding_index order")
        if item.get("expected_issue_ids") != ids or item.get("status") != "judged":
            raise ValueError("invalid judge finding status or candidates")
        if diagnostics is not None:
            if not _same(item.get("matcher_diagnostics"), diagnostics[index]):
                raise ValueError("matcher diagnostics are not reproducible")
        elif "matcher_diagnostics" in item:
            raise ValueError("historical sidecar cannot contain matcher diagnostics")
        replayed = bundle.select_for_judging([cards[key] for key in ids]) if bundle is not None else None
        evidence = _evidence(item.get("evidence"), scope,
                              run["llm_analysis"]["issues"][index]["location"], replayed,
                              source_metadata)
        evaluations = _array(item.get("evaluations"), "evaluations")
        if len(evaluations) != repeats:
            raise ValueError("invalid evaluation repeat count")
        votes = []
        for repeat, evaluation in enumerate(evaluations, 1):
            evaluation = _object(evaluation, "evaluation")
            if not _same([evaluation.get("finding_index"), evaluation.get("evaluation_repeat")], [index, repeat]):
                raise ValueError("invalid evaluation repeat order or finding_index")
            base = {"finding_index", "evaluation_repeat", "status", "result"}
            result = evaluation.get("result")
            if evaluation.get("status") == "completed":
                claims = evaluation.get("unsupported_claim_count")
                if (set(evaluation) != base | {"unsupported_claim_count"} or not is_valid_judge_result(result)
                        or result["unsupported_claims"] != [] or type(claims) is not int or claims < 0
                        or not _number(result["confidence"], 1)
                        or (result["matched_issue_id"] is not None and result["matched_issue_id"] not in ids)):
                    raise ValueError("invalid completed evaluation")
                votes.append(claims > 0)
            elif (set(evaluation) != base | {"reason"} or evaluation.get("status") != "judge_error"
                  or result is not None or evaluation["reason"] not in (
                      ("fixture_evaluation_failed", "invalid_fixture_decision") if mode == "fixture" else
                      ("live_judge_error", "live_infrastructure_error", "invalid_live_decision"))):
                raise ValueError("invalid evaluation error envelope")
        decision = consensus(evaluations, settings["confidence_threshold"], repeats)
        if not _same(item.get("consensus"), asdict(decision)):
            raise ValueError("saved consensus does not match evaluations")
        reasons = ((["unresolved_consensus"] if decision.requires_human_review else [])
                   if diagnostics is not None
                   else review_reasons(decision, [cards[key] for key in ids], evidence))
        if reasons:
            queue.append(dict(finding_index=index, expected_issue_ids=ids, reasons=reasons))
        rows.append(dict(asdict(decision), unsupported_proxy=(decision.verdict == "unsupported"
                                                              or 2 * sum(votes) > len(votes))))
    if not _same(artifact.get("reviewer_queue"), queue):
        raise ValueError("reviewer_queue does not match derived review reasons")
    return rows, queue, matcher_version


def _ratio(numerator: int | float, denominator: int):
    return numerator / denominator if denominator else None


def _hits(rows: list[dict]) -> set[str]:
    return {row["matched_issue_id"] for row in rows if row["verdict"] == "confirmed"}


def _mvp_row() -> dict:
    return dict(eligible=0, detected=0, unresolved=0, missing_judge=0, not_detected=0)


def _finish_mvp(row: dict) -> None:
    row["detection_rate"] = _ratio(row["detected"], row["eligible"])


def _mvp_outcome(issue_id: str, candidates: list[list[str]], judged_run) -> str:
    if judged_run is None:
        return "missing_judge" if any(issue_id in ids for ids in candidates) else "not_detected"
    rows, queue, matcher_version = judged_run
    queued = {item["finding_index"] for item in queue}
    if any(index not in queued and row["verdict"] in ("confirmed", "partial")
           and row["matched_issue_id"] == issue_id for index, row in enumerate(rows)):
        return "detected"
    if matcher_version == DIAGNOSTIC_MATCHER_VERSION:
        for item in queue:
            row = rows[item["finding_index"]]
            matched = row["matched_issue_id"]
            if matched is not None and matched == issue_id:
                return "unresolved"
            if matched is None and issue_id in item["expected_issue_ids"]:
                return "unresolved"
        return "not_detected"
    if any(issue_id in item["expected_issue_ids"] for item in queue):
        return "unresolved"
    return "not_detected"


def _quality(cohort: list[tuple[dict, list[dict], bool]]) -> dict:
    expected = found = clean = clean_fp = 0
    decisions = []
    for weights, rows, is_clean in cohort:
        hits = _hits(rows)
        expected += sum(weights.values())
        found += sum(weights[issue_id] for issue_id in hits)
        clean += is_clean
        clean_fp += is_clean and any(row["verdict"] == "unsupported" for row in rows)
        decisions.extend(rows)
    count = len(decisions)
    confirmed_rows = [row for row in decisions if row["verdict"] == "confirmed"]
    confirmed = len(confirmed_rows)
    unsupported = sum(row["verdict"] == "unsupported" for row in decisions)
    # This is an adjudication proxy, not a proven hallucination rate.
    proxy_count = sum(row["unsupported_proxy"] for row in decisions)
    recall = _ratio(found, expected)
    precision = _ratio(confirmed, count)
    proxy = _ratio(proxy_count, count)
    fp_rate = _ratio(clean_fp, clean)
    scores = {name: _ratio(math.fsum(row[name] for row in confirmed_rows), count * maximum)
              for name, maximum in _SCORES.items()}
    components = {"recall": recall, "precision": precision,
                  **{field: scores[field] for field in _Q if field in scores}}
    q = None if None in components.values() else math.fsum(
        weight * components[name] for name, weight in _Q.items())
    return dict(recall=recall, precision=precision, unsupported_proxy=proxy, clean_fp_rate=fp_rate,
                scores=scores, components=components, q=q,
                counts=dict(expected_weight=expected, confirmed_weight=found, findings=count,
                             confirmed_findings=confirmed, unsupported_findings=unsupported,
                             unsupported_proxy_findings=proxy_count,
                            clean_runs=clean, clean_fp_runs=clean_fp))


def _usage(observed: list[dict]) -> dict:
    usage = [_object(run.get("usage", {}), "usage") for run in observed]
    tokens = {}
    for field in _TOKENS:
        values = [row[field] for row in usage if row.get(field) is not None]
        if any(type(value) is not int or value < 0 for value in values):
            raise ValueError(f"invalid usage {field}")
        tokens[field] = dict(observed_runs=len(values), observed_total=sum(values) if values else None)
    costs = [row.get("cost") for row in usage]
    currencies = [row.get("currency") for row in usage]
    if any(value is not None and not _number(value, math.inf) for value in costs):
        raise ValueError("invalid usage cost")
    currency = currencies[0] if currencies else None
    known = (bool(costs) and None not in costs and isinstance(currency, str) and bool(currency.strip())
             and all(value == currency for value in currencies))
    return dict(tokens=tokens, cost=math.fsum(costs) if known else None,
                currency=currency if known else None)


def build_report(
    plan: dict,
    projects: Iterable[ProjectOracle],
    runs: Iterable[str | Path | bytes],
    judges: Iterable[str | Path | dict] = (),
    *,
    baseline_configuration_id: str = "baseline",
    manifests: Mapping[str, str | Path] | None = None,
) -> dict:
    """Replay run paths or raw bytes, computing the digest from the validated bytes.

    Matching uses the plan's (project_id, configuration_id, repeat) key and all
    fingerprints. Missing artifacts are coverage gaps; mismatched ones are errors.
    Pooled quality and issue detection use fully assessed runs only. Per-run Q
    summarizes defined scores only; its spread is max minus min.
    This fixture-only API never chooses or recommends a configuration.
    """
    slots, oracles, configuration_hashes = {}, {}, {}
    for project in projects:
        if project.project_id in oracles:
            raise ValueError("duplicate project oracle")
        weights = {}
        for issue in project.expected_findings:
            _pattern(issue.id, r"ISSUE-[0-9]{3,}", "expected issue ID")
            if issue.id in weights or issue.severity_max not in _SEVERITY:
                raise ValueError("duplicate issue ID or invalid severity_max")
            weights[issue.id] = _SEVERITY[issue.severity_max]
        oracles[project.project_id] = (project, weights)
    for row in _array(_version(plan, "plan").get("slots"), "slots"):
        row = _object(row, "slot")
        key = _slot(row)
        oracle = oracles.get(key[0])
        if (oracle is None or oracle[0].project_version != row.get("project_version")
                or oracle[0].project_sha256 != row["project_sha256"]):
            raise ValueError("slot does not match project oracle")
        sha = row["configuration_sha256"]
        if key in slots or configuration_hashes.setdefault(key[1], sha) != sha:
            raise ValueError("duplicate slot or inconsistent configuration fingerprint")
        slots[key] = row

    loaded, by_id = [], {}
    for source in runs:
        if not isinstance(source, (str, Path, bytes)):
            raise ValueError("expected a run path or raw bytes")
        raw = source if isinstance(source, bytes) else Path(source).read_bytes()
        run, digest = read_stage3_run(raw), hashlib.sha256(raw).hexdigest()
        key = _slot(_version(run, "run"))
        identity = _run_id(run)
        if identity in by_id:
            raise ValueError("duplicate run_id")
        loaded.append(run)
        by_id[identity] = (key, digest)
    bound = bind_runs(plan, loaded)
    candidates = {key: _candidates(run, oracles[key[0]][0]) for key, run in bound.items()}

    manifests = {} if manifests is None else dict(manifests)
    if any(not isinstance(key, str) or not isinstance(value, (str, Path))
           for key, value in manifests.items()):
        raise ValueError("manifests must map run_id to a manifest path")
    used_manifests = set()
    judged = {}
    report_mode = None
    matcher_family = None
    source_mode = None
    live_snapshot = None
    for source in judges:
        judge = _judge_version(source if isinstance(source, dict) else _decode(Path(source).read_bytes()))
        identity = _run_id(judge)
        if identity in judged or identity not in by_id:
            raise ValueError("duplicate or unbound judge run_id")
        key, digest = by_id[identity]
        mode = judge.get("mode")
        if mode not in ("fixture", "live") or _sha(judge.get("run_sha256")) != digest:
            raise ValueError("judge mode or run-byte hash mismatch")
        if mode == "live" and judge["schema_version"] != 2:
            raise ValueError("live judge sidecars require schema v2")
        if report_mode is not None and report_mode != mode:
            raise ValueError("cannot mix judge modes in one report")
        report_mode = mode
        version = judge.get("matcher_version", LEGACY_MATCHER_VERSION)
        family = "diagnostic-v5" if version == DIAGNOSTIC_MATCHER_VERSION else "historical"
        if matcher_family is not None and matcher_family != family:
            raise ValueError("cannot mix diagnostic v5 and historical scorer sidecars")
        matcher_family = family
        current_source_mode = "full" if "source_metadata" in judge else "snippet"
        if source_mode is not None and source_mode != current_source_mode:
            raise ValueError("cannot mix v5 snippet and full source sidecars")
        source_mode = current_source_mode
        if mode == "live":
            snapshot_value = _object(judge.get("judge_config"), "judge_config")
            if not _same(snapshot_value, bound[key]["judge_config"]):
                raise ValueError("live judge_config does not match run")
            snapshot = json.dumps(snapshot_value, sort_keys=True, allow_nan=False)
            if live_snapshot is not None and live_snapshot != snapshot:
                raise ValueError("live judge snapshots do not match")
            live_snapshot = snapshot
        if bound[key]["technical_result"]["status"] != "passed":
            raise ValueError("judge supplied for a non-passing run")
        bundle = None
        if judge["schema_version"] == 2:
            if identity not in manifests:
                raise ValueError("schema v2 judge requires a bound evidence manifest")
            bundle = load_evidence_bundle(Path(manifests[identity]), oracles[key[0]][0])
            used_manifests.add(identity)
            if not _same(judge.get("evidence_binding"), bundle.binding):
                raise ValueError("judge evidence binding does not match verified bundle")
        elif "evidence_binding" in judge:
            raise ValueError("schema v1 judge cannot contain evidence binding")
        judged[identity] = _judgments(judge, bound[key], candidates[key], oracles[key[0]][0], bundle,
                                      mode=mode)
    if set(manifests) != used_manifests:
        raise ValueError("unbound evidence manifest")

    groups = {name: [] for name in sorted(configuration_hashes)}
    for key in sorted(slots):
        groups[key[1]].append(key)
    configurations = {}
    for name, keys in groups.items():
        observed, cohort, coverage = [], [], []
        status_counts = dict.fromkeys(_STATUSES, 0)
        judge_artifacts = 0
        run_scores = []
        detection = {project_id: {issue: dict(assessed_runs=0, detected_runs=0)
                                  for issue in oracles[project_id][1]}
                     for project_id in sorted({key[0] for key in keys})}
        mvp_projects = {
            project_id: dict(
                summary=_mvp_row(),
                issues={issue: _mvp_row() for issue in oracles[project_id][1]},
            )
            for project_id in sorted({key[0] for key in keys})
        }
        mvp_summary = _mvp_row()
        clean_project = dict(eligible_runs=0, emitted_runs=0, emission_rate=None,
                             judge_artifacts=0, fully_adjudicated_runs=0,
                             adjudication_coverage=None, resolved_unsupported_runs=0)
        for key in keys:
            run = bound.get(key)
            status, state, identity, digest = None, "missing_run", None, None
            run_q, queue = None, []
            if run is not None:
                observed.append(run)
                identity = run["run_id"]
                _, digest = by_id[identity]
                status = run["technical_result"]["status"]
                status_counts[status] += 1
                state = "technical_nonpass"
                if status == "passed":
                    judge_artifacts += identity in judged
                    judged_run = judged.get(identity)
                    rows, queue = judged_run[:2] if judged_run is not None else ([], [])
                    state = "missing_judge" if identity not in judged else "incomplete_judge"
                    diagnostic_report = matcher_family == "diagnostic-v5"
                    has_findings = bool(run["llm_analysis"]["issues"])
                    assessed = not queue and (identity in judged or not has_findings
                                              if diagnostic_report else
                                              identity in judged or not candidates[key])
                    if assessed:
                        observation = (oracles[key[0]][1], rows, key[0] == "clean_project")
                        cohort.append(observation)
                        state = "assessed"
                        hits = _hits(rows)
                        for issue, counts in detection[key[0]].items():
                            counts["assessed_runs"] += 1
                            counts["detected_runs"] += issue in hits
                        run_q = _quality([observation])["q"]
                        if run_q is not None:
                            run_scores.append(run_q)
                    if key[0] == "clean_project":
                        clean_project["eligible_runs"] += 1
                        clean_project["emitted_runs"] += bool(run["llm_analysis"]["issues"])
                        clean_project["judge_artifacts"] += identity in judged
                        clean_project["fully_adjudicated_runs"] += assessed
                        queued = {item["finding_index"] for item in queue}
                        clean_project["resolved_unsupported_runs"] += any(
                            index not in queued and row["verdict"] == "unsupported"
                            for index, row in enumerate(rows))
                    for issue, issue_row in mvp_projects[key[0]]["issues"].items():
                        outcome_candidates = candidates[key]
                        if diagnostic_report and has_findings:
                            all_ids = list(oracles[key[0]][1])
                            outcome_candidates = [all_ids for _ in run["llm_analysis"]["issues"]]
                        outcome = _mvp_outcome(issue, outcome_candidates, judged_run)
                        for aggregate in (issue_row, mvp_projects[key[0]]["summary"], mvp_summary):
                            aggregate["eligible"] += 1
                            aggregate[outcome] += 1
            coverage.append(dict(project_id=key[0], repeat=key[2], run_id=identity,
                                  run_sha256=digest, technical_status=status, quality_status=state,
                                  q=run_q, reviewer_queue=queue,
                                  judge_origin=(report_mode if identity in judged else None)))
        for issues in detection.values():
            for counts in issues.values():
                counts["detection_rate"] = _ratio(counts["detected_runs"], counts["assessed_runs"])
        for project in mvp_projects.values():
            _finish_mvp(project["summary"])
            for issue in project["issues"].values():
                _finish_mvp(issue)
        _finish_mvp(mvp_summary)
        clean_project["emission_rate"] = _ratio(clean_project["emitted_runs"],
                                                clean_project["eligible_runs"])
        clean_project["adjudication_coverage"] = _ratio(clean_project["fully_adjudicated_runs"],
                                                        clean_project["eligible_runs"])
        passed = status_counts["passed"]
        configurations[name] = dict(
            configuration_sha256=configuration_hashes[name], slots=coverage,
            technical=dict(planned=len(keys), observed=len(observed), passed=passed,
                           status_counts=status_counts, missing=len(keys) - len(observed),
                           artifact_coverage=_ratio(len(observed), len(keys)),
                           success_rate=_ratio(passed, len(observed))),
            adjudication=dict(eligible=passed, judge_artifacts=judge_artifacts, assessed=len(cohort),
                              coverage=_ratio(len(cohort), passed)),
            quality=_quality(cohort), analyzer_usage=_usage(observed),
            detection_by_issue=detection,
            mvp_detection=dict(summary=mvp_summary, projects=mvp_projects,
                               clean_project=clean_project),
            per_run_q=dict(scored_runs=len(run_scores), mean=_ratio(math.fsum(run_scores), len(run_scores)),
                           median=median(run_scores) if run_scores else None,
                           spread=max(run_scores) - min(run_scores) if run_scores else None),
        )

    baseline = configurations.get(baseline_configuration_id)
    deltas = {}
    if baseline is not None:
        for name, group in configurations.items():
            if name == baseline_configuration_id:
                continue
            metrics = {}
            for field in ("recall", "precision", "unsupported_proxy", "clean_fp_rate", "q"):
                value, reference = group["quality"][field], baseline["quality"][field]
                metrics[field] = None if value is None or reference is None else value - reference
            deltas[name] = metrics
    return dict(schema_version=1, mode=report_mode, judge_origin=report_mode,
                configurations=configurations,
                baseline_configuration_id=baseline_configuration_id,
                baseline_delta_method="descriptive_unmatched_cohorts", baseline_deltas=deltas,
                quality_weights=dict(_Q), selection=None, recommendation=None)


def render_json(report: dict) -> str:
    """Return a stable JSON report, suitable for UTF-8 persistence by the caller."""
    return json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _arguments(argv: list[str] | None = None) -> argparse.Namespace:
    parser = _SafeArgumentParser(description="Build an offline benchmark report")
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--projects-root", type=Path, required=True)
    parser.add_argument("--baseline-only", action="store_true")
    parser.add_argument("--run", type=Path, action="append", default=[])
    parser.add_argument("--judge", type=Path, action="append", default=[])
    parser.add_argument("--manifest", nargs=2, action="append", metavar=("RUN_ID", "PATH"), default=[])
    parser.add_argument("--output", type=Path)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; all inputs are local and output is write-once."""
    try:
        args = _arguments(argv)
        config = load_config(args.config_dir)
        root = args.projects_root.resolve(strict=True)
        projects = [load_project(path.parent) for path in sorted(root.glob("*/benchmark.yml"))]
        plan = build_plan(config, projects)
        if args.baseline_only:
            baseline = config.baseline.configuration_id
            plan = dict(plan, slots=[slot for slot in plan["slots"]
                                     if slot["configuration_id"] == baseline])
        manifests = {}
        for run_id, path in args.manifest:
            if run_id in manifests:
                raise ValueError(f"duplicate manifest run_id: {run_id}")
            manifests[run_id] = Path(path)
        inputs = {*args.run, *args.judge, *manifests.values()}
        if args.output is not None and args.output in inputs:
            raise ValueError("output must not overwrite an input")
        rendered = render_json(build_report(plan, projects, args.run, args.judge,
                                             baseline_configuration_id=config.baseline.configuration_id,
                                             manifests=manifests))
        if args.output is None:
            sys.stdout.write(rendered)
        else:
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(rendered)
    except (OSError, ValueError):
        sys.stderr.write(_CLI_ERROR)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
