"""Offline report for protocol-v3 saved adjudication sidecars."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from benchmarks.config import load_config
from benchmarks.evaluators.adjudication import (QUALITY_AXES, adjudication_prompt_resources,
                                                recompute_finding, validate_finding)
from benchmarks.evaluators.matcher import DIAGNOSTIC_MATCHER_VERSION, matcher_diagnostics
from benchmarks.evidence import load_evidence_bundle
from benchmarks.experiment_plan import bind_runs, build_plan
from benchmarks.project import ProjectOracle, load_project
from benchmarks.reports.build_report import build_report as build_historical_report
from benchmarks.saved_judging import ORACLE_KEYS, SCOPE_KEYS
from benchmarks.stage3_validation import read_stage3_run
from response_models.models import LLMAnalysis

_THRESHOLDS = {"accuracy": (">=", .95), "technical_error_rate": ("<=", .02),
               "detection_review_rate": ("<=", .10), "any_review_rate": ("<=", .10),
                "resolved_coverage": (">=", .95), "false_confirmation_rate": ("<=", .05)}


def _load(source: str | Path | Mapping[str, object]) -> tuple[dict, str | None]:
    if isinstance(source, Mapping):
        return dict(source), None
    raw = Path(source).read_bytes()
    value = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    if not isinstance(value, dict):
        raise ValueError("JSON input must be an object")
    return value, hashlib.sha256(raw).hexdigest()


def _ratio(numerator: int | float, denominator: int) -> float | None:
    return numerator / denominator if denominator else None


def _metric(numerator: int, denominator: int, threshold: str | None = None) -> dict:
    rate = _ratio(numerator, denominator)
    row = {"numerator": numerator, "denominator": denominator, "rate": rate}
    if threshold is not None:
        operator, limit = _THRESHOLDS[threshold]
        row.update(threshold={"operator": operator, "value": limit},
                   point_estimate_status=("NOT_EVALUABLE" if rate is None else
                                          "PASS" if (rate >= limit if operator == ">=" else rate <= limit)
                                          else "FAIL"))
    return row


def _validate_sidecar(sidecar: dict, run: dict, raw_sha: str, oracle: ProjectOracle,
                      manifest: str | Path) -> list[dict]:
    if (sidecar.get("schema_version") != 3 or sidecar.get("matcher_version") != DIAGNOSTIC_MATCHER_VERSION
            or sidecar.get("mode") != "live_adjudication" or sidecar.get("run_id") != run.get("run_id")
            or sidecar.get("run_sha256") != raw_sha
            or sidecar.get("oracle") != {key: run[key] for key in ORACLE_KEYS}):
        raise ValueError("adjudication identity does not match run")
    rubric = sidecar.get("rubric")
    _, prompt_sha, _ = adjudication_prompt_resources()
    expected_rubric = {"version": "1.0.0", "sha256": prompt_sha,
                       "schema": "benchmarks/schemas/adjudication_result.schema.json"}
    if rubric != expected_rubric:
        raise ValueError("invalid adjudication rubric snapshot")
    transport = sidecar.get("judge_config")
    transport_keys = {"enabled", "url", "model", "api_key_env", "temperature", "timeout_seconds",
                      "max_transport_retries", "evaluations_per_finding"}
    if (not isinstance(transport, dict) or set(transport) != transport_keys
            or transport.get("enabled") is not True or transport.get("evaluations_per_finding") != 3
            or not isinstance(transport.get("url"), str) or not transport["url"]
            or not isinstance(transport.get("model"), str) or not transport["model"]
            or not isinstance(transport.get("api_key_env"), str) or not transport["api_key_env"]
            or type(transport.get("temperature")) not in (int, float)
            or not 0 <= transport["temperature"] <= 2
            or type(transport.get("timeout_seconds")) is not int or transport["timeout_seconds"] <= 0
            or type(transport.get("max_transport_retries")) is not int
            or transport["max_transport_retries"] < 0):
        raise ValueError("invalid transport snapshot")
    scope = sidecar.get("effective_scope")
    if (not isinstance(scope, dict) or any(scope.get(key) != run[key] for key in SCOPE_KEYS)
            or not isinstance(scope.get("tools"), list)
            or len(scope["tools"]) != len(set(scope["tools"]))
            or scope.get("source_access_configured") is not (
                run["tool_budget"] > 0 and bool({"GET-CONTENT", "GET-CODE-RANGE"} & set(scope["tools"])))):
        raise ValueError("invalid effective scope")
    bundle = load_evidence_bundle(Path(manifest), oracle)
    if sidecar.get("evidence_binding") != bundle.binding:
        raise ValueError("evidence binding does not match manifest")
    files = bundle.binding["source"]["files"]
    metadata = {"mode": "full", "file_count": len(files),
                "size_bytes": sum(row["size_bytes"] for row in files),
                "source_snapshot_sha256": bundle.binding["source_snapshot_sha256"]}
    if sidecar.get("source_metadata") != metadata:
        raise ValueError("source snapshot does not match manifest")
    analysis = LLMAnalysis.model_validate(run["llm_analysis"])
    findings = sidecar.get("findings")
    ids = [card.id for card in oracle.expected_findings]
    diagnostics = matcher_diagnostics(analysis, oracle, run["deterministic_evaluation"])
    expected_evidence = bundle.select_for_judging(list(oracle.expected_findings))
    if not isinstance(findings, list) or len(findings) != len(analysis.issues):
        raise ValueError("invalid finding coverage")
    result = []
    for index, finding in enumerate(findings):
        if (not validate_finding(finding) or finding["finding_index"] != index
                or finding["expected_issue_ids"] != ids
                or finding.get("matcher_diagnostics") != diagnostics[index]
                or finding.get("evidence") != {**expected_evidence, "source": {"mode": "full"}}):
            raise ValueError("invalid persisted finding")
        replayed = recompute_finding(finding)
        if finding.get("consensus") != replayed:
            raise ValueError("saved consensus does not match votes")
        result.append(replayed)
    return result


def _holdout(value: Mapping[str, object], runs: Mapping[str, tuple[dict, str]],
             finding_counts: Mapping[str, int]) -> dict[tuple[str, int], dict]:
    if value.get("schema_version") != 1 or not isinstance(value.get("author"), str) or not value["author"] \
            or not isinstance(value.get("date"), str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value["date"]):
        raise ValueError("invalid holdout metadata")
    rows = value.get("findings")
    if not isinstance(rows, list):
        raise ValueError("holdout findings must be an array")
    selected, result = set(), {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid holdout row")
        run_id, digest, index = row.get("run_id"), row.get("run_sha256"), row.get("finding_index")
        if run_id not in runs or digest != runs[run_id][1] or type(index) is not int \
                or not 0 <= index < finding_counts.get(run_id, -1) or (run_id, index) in result:
            raise ValueError("holdout row is not bound to a finding")
        label, issue_id = row.get("label"), row.get("matched_issue_id")
        oracle_ids = set(runs[run_id][0]["oracle_ids"])
        if label not in ("match", "no_match") \
                or (label == "match" and (issue_id not in oracle_ids or row.get("legitimate_novel") is not False)) \
                or (label == "no_match" and (issue_id is not None or type(row.get("legitimate_novel")) is not bool)):
            raise ValueError("invalid manual label")
        result[(run_id, index)] = row
        selected.add(run_id)
    for run_id in selected:
        if {index for rid, index in result if rid == run_id} != set(range(finding_counts[run_id])):
            raise ValueError("holdout must label every finding in each selected run")
    return result


def holdout_template(run_id: str, run_sha256: str, finding_count: int) -> dict:
    """Return a deliberately unlabelled form; it is not accepted until completed."""
    return {"schema_version": 1, "author": "", "date": "YYYY-MM-DD", "findings": [
        {"run_id": run_id, "run_sha256": run_sha256, "finding_index": index,
         "label": None, "matched_issue_id": None, "legitimate_novel": False}
        for index in range(finding_count)]}


def build_adjudication_report(plan: dict, projects: Iterable[ProjectOracle],
                              runs: Iterable[str | Path | bytes],
                              adjudications: Iterable[str | Path | Mapping[str, object]], *,
                              manifests: Mapping[str, str | Path], holdout: Mapping[str, object] | None = None,
                              previous: Iterable[str | Path | Mapping[str, object]] = ()) -> dict:
    """Validate protocol-v3 inputs and produce descriptive, non-certifying point estimates."""
    project_map = {project.project_id: project for project in projects}
    raw_runs, run_rows = [], {}
    for source in runs:
        raw = source if isinstance(source, bytes) else Path(source).read_bytes()
        run = read_stage3_run(raw)
        digest = hashlib.sha256(raw).hexdigest()
        if run["run_id"] in run_rows:
            raise ValueError("duplicate run_id")
        run_rows[run["run_id"]] = (run, digest)
        raw_runs.append(raw)
    bind_runs(plan, [row[0] for row in run_rows.values()])
    for run, _ in run_rows.values():
        oracle = project_map[run["project_id"]]
        run["oracle_ids"] = [card.id for card in oracle.expected_findings]
    validated, rubrics, transports = {}, set(), set()
    for source in adjudications:
        sidecar, _ = _load(source)
        run_id = sidecar.get("run_id")
        if run_id in validated or run_id not in run_rows or run_id not in manifests:
            raise ValueError("duplicate or unbound adjudication")
        run, digest = run_rows[run_id]
        oracle = project_map[run["project_id"]]
        validated[run_id] = (sidecar, _validate_sidecar(sidecar, run, digest, oracle, manifests[run_id]))
        rubrics.add(json.dumps(sidecar["rubric"], sort_keys=True))
        transports.add(json.dumps(sidecar["judge_config"], sort_keys=True))
    if not set(validated) <= set(manifests) or not set(manifests) <= set(run_rows) \
            or len(rubrics) > 1 or len(transports) > 1:
        raise ValueError("unbound manifest or mixed rubric/transport snapshots")
    current_modes = {sidecar.get("mode", "fixture") for sidecar, _ in validated.values()}

    finding_counts = {run_id: len((run.get("llm_analysis") or {}).get("issues", []))
                      for run_id, (run, _) in run_rows.items()}
    labels = _holdout(holdout, run_rows, finding_counts) if holdout is not None else {}
    votes, findings, resolved, detection_review, any_review = Counter(), 0, 0, 0, 0
    coverage_total = sum(finding_counts[run_id] for run_id, (run, _) in run_rows.items()
                         if run.get("technical_result", {}).get("status", "passed") == "passed")
    sidecar_findings = 0
    technical = Counter(run_failed=sum(
        run.get("technical_result", {}).get("status", "passed") != "passed"
        for run, _ in run_rows.values()))
    quality = {axis: [] for axis in QUALITY_AXES}
    outcomes = Counter()
    for run_id, (run, _) in run_rows.items():
        if run.get("technical_result", {}).get("status", "passed") != "passed":
            continue
        oracle_ids = list(dict.fromkeys(run.get("oracle_ids", [])))
        current = validated.get(run_id)
        rows = current[1] if current else []
        technical_indexes = {i for i, finding in enumerate(current[0]["findings"])
                             if not any(vote["status"] == "completed" for vote in finding["evaluations"])} \
            if current else set()
        technical["adjudication_findings"] += len(technical_indexes)
        sidecar_findings += len(rows)
        if current:
            for finding in current[0]["findings"]:
                for vote in finding["evaluations"]:
                    votes[vote["status"]] += 1
        mentioned = Counter()
        global_uncertainty = False
        if current:
            for i, finding in enumerate(current[0]["findings"]):
                finding_mentions = set()
                for vote in finding["evaluations"]:
                    result = vote.get("result") if vote["status"] == "completed" else None
                    if not isinstance(result, Mapping):
                        continue
                    if rows[i]["detection_requires_human_review"] and result.get("detection") == "match" \
                            and result.get("matched_issue_id") in oracle_ids:
                        mentioned[result["matched_issue_id"]] += 1
                        finding_mentions.add(result["matched_issue_id"])
                    elif rows[i]["detection_requires_human_review"] and result.get("detection") == "uncertain":
                        global_uncertainty = True
                if rows[i]["detection_requires_human_review"] and not finding_mentions:
                    global_uncertainty = len(oracle_ids) != 1
        for issue_id in oracle_ids:
            hits = [row for i, row in enumerate(rows) if i not in technical_indexes
                    and row["detection"] == "match" and row["matched_issue_id"] == issue_id]
            ambiguous = bool(mentioned[issue_id]) or (
                len(oracle_ids) == 1 and any(row["detection_requires_human_review"] for row in rows))
            outcomes["hit" if hits else "unresolved" if ambiguous else
                     "miss" if current is None and finding_counts[run_id] == 0 else
                     "missing" if current is None else
                     "unattributed" if global_uncertainty else "miss"] += 1
        if global_uncertainty:
            outcomes["global_unattributed_uncertainty"] += 1
        if current is None:
            continue
        for index, (side_finding, row) in enumerate(zip(current[0]["findings"], rows)):
            findings += 1
            resolved += not row["detection_requires_human_review"]
            detection_review += row["detection_requires_human_review"]
            any_review += row["requires_human_review"]
            for axis, score in row["quality"].items():
                if score is not None:
                    quality[axis].append(score)

    manual = Counter()
    for key, label in labels.items():
        if key[0] not in validated:
            raise ValueError("manual holdout run has no adjudication sidecar")
        row = validated[key[0]][1][key[1]]
        expected = (label["label"], label["matched_issue_id"])
        observed = (row["detection"], row["matched_issue_id"])
        manual["denominator"] += 1
        manual["matches"] += observed == expected
        manual["unresolved"] += row["detection_requires_human_review"]
        manual["automatic_matches"] += observed[0] == "match"
        manual["false_confirmations"] += observed[0] == "match" and expected != observed
        manual["incorrect_id"] += observed[0] == "match" and expected[0] == "match" and expected[1] != observed[1]
        stratum = expected[0]
        manual[f"{stratum}_denominator"] += 1
        manual[f"{stratum}_matches"] += observed == expected
        manual["no_match_false_positives"] += expected[0] == "no_match" and observed[0] == "match"

    paired = None
    previous_values = list(previous)
    if previous_values:
        if not labels:
            raise ValueError("--previous requires a manual holdout")
        previous_documents = [_load(source)[0] for source in previous_values]
        if any(document.get("matcher_version") != DIAGNOSTIC_MATCHER_VERSION
               or "source_metadata" not in document for document in previous_documents):
            raise ValueError("previous inputs must be historical v5 full-source sidecars")
        previous_modes = {document.get("mode", "fixture") for document in previous_documents}
        normalized_current = {"live" if mode == "live_adjudication" else mode for mode in current_modes}
        if len(normalized_current) != 1 or len(previous_modes) != 1 or normalized_current != previous_modes:
            raise ValueError("paired reports require live-mode parity")
        previous_ids = {document.get("run_id") for document in previous_documents}
        previous_manifests = {run_id: path for run_id, path in manifests.items() if run_id in previous_ids}
        build_historical_report(plan, project_map.values(), raw_runs, previous_values,
                                manifests=previous_manifests)
        old = {}
        for sidecar in previous_documents:
            queued = {row.get("finding_index") for row in sidecar.get("reviewer_queue", [])}
            for finding in sidecar["findings"]:
                consensus = finding["consensus"]
                verdict = consensus.get("verdict")
                old[(sidecar["run_id"], finding["finding_index"])] = (
                    (None, None) if finding["finding_index"] in queued or finding.get("requires_human_review")
                    or consensus.get("requires_human_review") else
                    ("match", consensus.get("matched_issue_id")) if verdict in ("confirmed", "partial")
                     else ("no_match", None) if verdict == "unsupported" else (None, None))
        if set(old) != set(labels):
            raise ValueError("previous report must contain exactly the labelled findings")
        paired_counts = Counter()
        for key, label in labels.items():
            truth = (label["label"], label["matched_issue_id"])
            new = validated[key[0]][1][key[1]]
            new_pair = (new["detection"], new["matched_issue_id"])
            old_pair = old[key]
            paired_counts["denominator"] += 1
            paired_counts["new_correct"] += new_pair == truth
            paired_counts["previous_correct"] += old_pair == truth
            paired_counts["both_correct"] += new_pair == truth and old_pair == truth
            paired_counts["new_only_correct"] += new_pair == truth and old_pair != truth
            paired_counts["previous_only_correct"] += old_pair == truth and new_pair != truth
            paired_counts["both_incorrect_or_unresolved"] += new_pair != truth and old_pair != truth
        paired = dict(paired_counts)

    total_votes = sum(votes.values())
    technical_errors = total_votes - votes["completed"]
    quality_report = {axis: {"count": len(values), "mean": sum(values) / len(values) if values else None,
                             "score_counts": dict(sorted(Counter(values).items()))}
                      for axis, values in quality.items()}
    return {"schema_version": 1, "mode": "protocol_v3_adjudication_report",
             "limitations": ["thresholds are descriptive point estimates and do not auto-certify",
                             "historical resolved partial verdicts map to match under the v5 detection policy",
                             "multi-card unresolved findings without a voted ID are global uncertainty; per-ID bounds are unknown",
                            "manual calibration metrics are not evidence of calibration",
                            "manual holdout labels only selected findings and is not generated automatically"],
            "provenance": {"mode": next(iter(current_modes), None),
                           "rubric": json.loads(next(iter(rubrics))) if rubrics else None,
                           "transport": json.loads(next(iter(transports))) if transports else None,
                           "independence_caveat": "independence is established by process, not by artifact format"},
             "counts": {"runs": len(run_rows), "sidecars": len(validated), "findings": findings,
                        "planned_findings": coverage_total, "sidecar_findings": sidecar_findings,
                        "resolved_findings": resolved, "unresolved_findings": findings - resolved,
                       "technical": dict(technical)},
            "oracle_detection": {**dict(outcomes), "denominator": sum(
                count for key, count in outcomes.items() if key != "global_unattributed_uncertainty")},
            "quality": quality_report,
            "metrics": {"accuracy": _metric(manual["matches"], manual["denominator"], "accuracy"),
                        "technical_error_rate": _metric(technical_errors, total_votes, "technical_error_rate"),
                        "detection_review_rate": _metric(detection_review, findings, "detection_review_rate"),
                        "any_human_review_rate": _metric(any_review, findings, "any_review_rate"),
                         "resolved_coverage": _metric(resolved, coverage_total, "resolved_coverage"),
                         "adjudication_yield": _metric(resolved, findings),
                         "sidecar_coverage": _metric(sidecar_findings, coverage_total),
                         "missing_sidecar_findings": coverage_total - sidecar_findings,
                         "false_confirmation_rate": _metric(manual["false_confirmations"], manual["automatic_matches"],
                                                            "false_confirmation_rate"),
                         "false_positive_rate": _metric(manual["no_match_false_positives"],
                                                        manual["no_match_denominator"]),
                         "accuracy_by_stratum": {
                             label: _metric(manual[f"{label}_matches"], manual[f"{label}_denominator"])
                             for label in ("match", "no_match")}},
            "manual": {"labelled_findings": manual["denominator"], "unresolved": manual["unresolved"],
                       "incorrect_id": manual["incorrect_id"]}, "paired_previous": paired}


def render_json(value: Mapping[str, object]) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m benchmarks.reports.adjudication_report")
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--projects-root", type=Path, required=True)
    parser.add_argument("--run", type=Path, action="append", required=True)
    parser.add_argument("--adjudication", type=Path, action="append", default=[])
    parser.add_argument("--manifest", nargs=2, action="append", metavar=("RUN_ID", "PATH"), required=True)
    parser.add_argument("--holdout", type=Path)
    parser.add_argument("--previous", type=Path, action="append", default=[])
    parser.add_argument("--create-holdout-template", metavar="RUN_ID")
    parser.add_argument("--output", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        inputs = set(args.run + args.adjudication + args.previous + [Path(path) for _, path in args.manifest])
        if args.holdout:
            inputs.add(args.holdout)
        if args.output is not None and (args.output in inputs or args.output.exists() or args.output.is_symlink()):
            raise ValueError("output must be a new path")
        config = load_config(args.config_dir)
        projects = [load_project(path.parent) for path in sorted(args.projects_root.glob("*/benchmark.yml"))]
        plan = build_plan(config, projects)
        manifests = dict(args.manifest)
        if len(manifests) != len(args.manifest):
            raise ValueError("duplicate manifest run_id")
        if args.create_holdout_template:
            selected = next((path for path in args.run if read_stage3_run(path.read_bytes())["run_id"] ==
                             args.create_holdout_template), None)
            if selected is None:
                raise ValueError("template run was not supplied")
            raw = selected.read_bytes()
            run = read_stage3_run(raw)
            result = holdout_template(run["run_id"], hashlib.sha256(raw).hexdigest(),
                                      len(run["llm_analysis"]["issues"]))
        else:
            holdout = _load(args.holdout)[0] if args.holdout else None
            result = build_adjudication_report(plan, projects, args.run, args.adjudication,
                                               manifests=manifests, holdout=holdout, previous=args.previous)
        rendered = render_json(result)
        if args.output is None:
            sys.stdout.write(rendered)
        else:
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(rendered)
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        sys.stderr.write("adjudication_report: report generation failed\n")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
