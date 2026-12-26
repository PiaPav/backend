"""Explicit, auditable Stage 4 judge calibration CLI.

This module never runs an analyzer and does no network I/O unless the
``calibrate`` command is given ``--live``.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from .calibration import load_acceptance_control, load_calibration_corpus
from .config import JudgeConfig, load_config
from .evaluators.judge import evaluate_finding
from .evaluators.judge_client import LLMJudgeClient
from .project import ExpectedFinding, ProjectOracle, load_project


_ROOT = Path(__file__).resolve().parent
_CORPUS_PATH = _ROOT / "calibration_corpus.yml"
_CONTROL_PATH = _ROOT / "acceptance_control.yml"
_SCORE_FIELDS = ("category_score", "location_score", "evidence_score", "severity_score", "recommendation_score")
_TARGETED_IDS = ("tags-partial", "parse-partial", "dedup-partial", "checkout-partial", "desk-partial",
                 "dedup-false", "checkout-false", "desk-false")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _corpus_path(cohort_role: str) -> Path:
    if cohort_role == "rubric_tuning":
        return _CORPUS_PATH
    if cohort_role == "acceptance_control":
        return _CONTROL_PATH
    raise ValueError(f"unknown cohort role: {cohort_role}")


def _bundled_corpus_sha(corpus: Mapping[str, object], cohort_role: str) -> str:
    """Bind published provenance to the exact validated, bundled cohort."""
    path = _corpus_path(cohort_role)
    bundled = load_calibration_corpus() if cohort_role == "rubric_tuning" else load_acceptance_control()
    if corpus != bundled:
        raise ValueError(f"corpus is not the exact bundled {cohort_role} cohort")
    return _sha256(path)


def review_template(corpus: Mapping[str, object], rubric_path: Path,
                    cohort_role: str = "rubric_tuning") -> dict[str, object]:
    """Return a deliberately incomplete review form; no approval is implied."""
    corpus_sha256 = _bundled_corpus_sha(corpus, cohort_role)
    cases = corpus["cases"]
    assert isinstance(cases, list)
    return {
        "schema_version": 1,
        "corpus_sha256": corpus_sha256,
        "rubric_sha256": _sha256(rubric_path),
        "reviewer": None,
        "reviewed_at": None,
        "cases": [{"id": case["id"], "accepted": None, "notes": ""} for case in cases],
    }


def validate_human_review(review: object, corpus: Mapping[str, object], rubric_path: Path,
                          cohort_role: str = "rubric_tuning") -> None:
    """Require explicit approval of every pinned cohort case by a named human."""
    corpus_sha256 = _bundled_corpus_sha(corpus, cohort_role)
    if not isinstance(review, dict) or set(review) != {
        "schema_version", "corpus_sha256", "rubric_sha256", "reviewer", "reviewed_at", "cases",
    }:
        raise ValueError("review: invalid fields")
    if review["schema_version"] != 1 or review["corpus_sha256"] != corpus_sha256 or review["rubric_sha256"] != _sha256(rubric_path):
        raise ValueError("review: corpus or rubric hash is not pinned to this cohort")
    if not isinstance(review["reviewer"], str) or not review["reviewer"].strip():
        raise ValueError("review: an explicit human reviewer is required")
    if not isinstance(review["reviewed_at"], str) or not review["reviewed_at"].strip():
        raise ValueError("review: reviewed_at is required")
    rows = review["cases"]
    if not isinstance(rows, list):
        raise ValueError("review: cases must be a list")
    expected_ids = [case["id"] for case in corpus["cases"]]  # type: ignore[index]
    ids: list[object] = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "accepted", "notes"}:
            raise ValueError("review: invalid case fields")
        ids.append(row["id"])
        if row["accepted"] is not True:
            raise ValueError(f"review: {row['id']} was not explicitly accepted")
        if not isinstance(row["notes"], str):
            raise ValueError("review: notes must be text")
    if len(ids) != len(set(ids)) or set(ids) != set(expected_ids) or len(ids) != len(expected_ids):
        raise ValueError(f"review: must contain all {len(expected_ids)} exact case IDs once")


def _source_evidence(case: Mapping[str, object], oracle: ProjectOracle, radius: int = 2) -> dict[str, object]:
    root = oracle.project_dir / "project"
    spans = []
    for ref in case["source_refs"]:  # type: ignore[union-attr]
        path = ref["path"]
        lines = (root / path).read_text(encoding="utf-8").splitlines()
        line = ref["line"]
        if not isinstance(line, int) or line < 1 or line > len(lines) or ref["anchor"] not in lines[line - 1]:
            raise ValueError(f"{case['id']}: source reference does not match {path}:{line}")
        start = max(1, line - radius)
        end = min(len(lines), line + radius)
        spans.append({"path": path, "start_line": start, "end_line": end, "text": "\n".join(lines[start - 1:end])})
    return {"source_spans": spans}


def _card(card: ExpectedFinding) -> dict[str, object]:
    return {
        "reference_basis": "expected_finding_card_not_observed_evidence",
        "id": card.id, "category": card.category,
        "severity_min": card.severity_min, "severity_max": card.severity_max,
        "locations": list(card.locations), "acceptable_meanings": list(card.acceptable_meanings),
        "required_data": asdict(card.required_data), "forbidden_claims": list(card.forbidden_claims),
    }


def _candidate_cards(case: Mapping[str, object], oracle: ProjectOracle) -> list[ExpectedFinding]:
    """Select by cited source location, independently of authored expected output."""
    paths = {ref["path"] for ref in case["source_refs"]}  # type: ignore[union-attr]
    return [card for card in oracle.expected_findings if paths.intersection(card.locations)]


def _technical_evidence(cards: Sequence[ExpectedFinding], oracle: ProjectOracle, bundle_root: Path | None) -> dict[str, object]:
    required = [card for card in cards if card.required_data.graph or card.required_data.metrics]
    if not required:
        return {}
    if bundle_root is None:
        raise ValueError(f"{oracle.project_id}: required technical evidence needs explicit --bundle-root")
    manifest = bundle_root / oracle.project_id / "manifest.json"
    try:
        from .evidence import load_evidence_bundle  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ValueError("independent graph evidence API is unavailable") from exc
    bundle = load_evidence_bundle(manifest, oracle)
    if not getattr(bundle, "binding", None):
        raise ValueError(f"{oracle.project_id}: graph evidence is not independently bound")
    selected = bundle.select_for_judging(required)
    result = {}
    if any(card.required_data.graph for card in required):
        result["graph"] = selected["graph"]
    if any(card.required_data.metrics for card in required):
        result["metrics"] = selected["metrics"]
    for card in required:
        for kind in ("graph", "metrics"):
            if not getattr(card.required_data, kind):
                continue
            rows = result[kind].get("findings", [])
            row = next((item for item in rows if item.get("finding_id") == card.id), None)
            if row is None or row.get("status") != "available":
                raise ValueError(f"{oracle.project_id}: required {kind} evidence is unavailable for {card.id}")
    return result


def _sanitize(envelope: Mapping[str, object]) -> dict[str, object]:
    result = dict(envelope)
    result.pop("response_id", None)
    error = result.get("error")
    if isinstance(error, Mapping):
        result["error"] = {"type": error.get("type")}
    return result


def _summary(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    count = len(rows)
    statuses: dict[str, int] = {}
    all_three = 0
    resolved = []
    for row in rows:
        row_statuses = [str(envelope.get("status")) for envelope in row["envelopes"]]  # type: ignore[index,union-attr]
        for status in row_statuses:
            statuses[status] = statuses.get(status, 0) + 1
        all_three += len(row_statuses) == 3 and all(status == "completed" for status in row_statuses)
        consensus = row["consensus"]  # type: ignore[index]
        if consensus["verdict"] is not None and consensus["requires_human_review"] is False:  # type: ignore[index]
            resolved.append(row)
    exact = [row for row in resolved if (
        row["consensus"]["verdict"], row["consensus"]["matched_issue_id"]  # type: ignore[index]
    ) == (row["expected"]["verdict"], row["expected"]["matched_issue_id"])]  # type: ignore[index]
    maes = {}
    for name in _SCORE_FIELDS:
        errors = [abs(float(row["consensus"][name]) - float(row["expected"][name])) for row in resolved  # type: ignore[index]
                  if isinstance(row["consensus"].get(name), (int, float)) and  # type: ignore[index,union-attr]
                  isinstance(row["expected"].get(name), (int, float))]  # type: ignore[index,union-attr]
        maes[name] = {"value": sum(errors) / len(errors) if errors else None, "denominator": len(errors)}
    return {
        "reference_basis": "supplied_human_reviewed_cards_not_independent_gold",
        "attempted_cases": count,
        "all_three_technical_completions": all_three,
        "resolved_without_review": len(resolved),
        "unresolved": count - len(resolved),
        "technical_status_counts": dict(sorted(statuses.items())),
        "exact_verdict_and_issue_id": {
            "matches": len(exact), "denominator": count,
            "rate": len(exact) / count if count else None,
        },
        "exact_verdict_and_issue_id_resolved": {
            "matches": len(exact), "denominator": len(resolved),
            "rate": len(exact) / len(resolved) if resolved else None,
        },
        "score_mae_resolved": maes,
    }


def _diagnostics(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    statuses: dict[str, int] = {}
    human_review = 0
    for row in rows:
        for envelope in row["envelopes"]:  # type: ignore[index,union-attr]
            status = str(envelope.get("status"))
            statuses[status] = statuses.get(status, 0) + 1
        human_review += row["consensus"].get("requires_human_review") is True  # type: ignore[index,union-attr]
    return {"technical_status_counts": dict(sorted(statuses.items())),
            "cases_requiring_human_review": human_review}


def _safe_url(url: str | None) -> str | None:
    if url is None:
        return None
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("judge URL must be an http(s) URL without credentials")
    host = parsed.hostname or ""
    if parsed.port is not None:
        host += f":{parsed.port}"
    return urlunsplit((parsed.scheme, host, parsed.path, "", ""))


async def calibrate(
    *, config: JudgeConfig, corpus: Mapping[str, object], case_ids: Sequence[str], output: Path,
    review: Path, bundle_root: Path | None = None,
    client_factory: Callable[[JudgeConfig], object] = LLMJudgeClient,
    cohort_role: str = "rubric_tuning",
) -> dict[str, object]:
    """Preflight the selected cohort, then evaluate it and create one result file."""
    if output.exists():
        raise FileExistsError(f"output already exists: {output}")
    if not output.parent.is_dir():
        raise ValueError(f"output parent is not an existing directory: {output.parent}")
    corpus_sha256 = _bundled_corpus_sha(corpus, cohort_role)
    if cohort_role == "acceptance_control" and case_ids:
        raise ValueError("case selection is not permitted for acceptance control")
    safe_url = _safe_url(config.url)
    review_raw = review.read_bytes()
    try:
        review_document = json.loads(review_raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("review must be valid UTF-8 JSON") from exc
    validate_human_review(review_document, corpus, config.prompt.path, cohort_role)
    if config.evaluations_per_finding != 3:
        raise ValueError("calibration requires exactly 3 evaluations per finding")
    selected = [case for case in corpus["cases"] if not case_ids or case["id"] in case_ids]  # type: ignore[index]
    known = {case["id"] for case in corpus["cases"]}  # type: ignore[index]
    unknown = set(case_ids) - known
    if unknown:
        raise ValueError(f"unknown case IDs: {sorted(unknown)}")
    prepared = []
    for case in selected:
        oracle = load_project(_ROOT / "projects" / case["project"])
        cards = _candidate_cards(case, oracle)
        evidence = _source_evidence(case, oracle)
        evidence.update(_technical_evidence(cards, oracle, bundle_root))
        prepared.append((case, cards, evidence))
    prompt = config.prompt.path.read_text(encoding="utf-8")
    rows = []
    client = client_factory(config)
    async with client:  # type: ignore[attr-defined]
        for index, (case, cards, evidence) in enumerate(prepared):
            judged = await evaluate_finding(
                finding_index=index, finding={"text": case["finding"]},
                candidate_expected_cards=[_card(card) for card in cards], relevant_evidence=evidence,
                system_prompt=prompt, config=config, client=client,  # type: ignore[arg-type]
            )
            rows.append({
                "case_id": case["id"], "envelopes": [_sanitize(item) for item in judged.envelopes],
                "consensus": asdict(judged.consensus), "expected": dict(case["expected"]),
            })
    document = {
        "schema_version": 2, "status": "calibration_run_not_automatically_calibrated",
        "corpus_sha256": corpus_sha256, "rubric_sha256": _sha256(config.prompt.path),
        "rubric_version": config.prompt.version,
        "cohort_role": cohort_role, "judge_config_version": config.judge_config_version,
        "provenance": {
            "settings": {"model": config.model, "url": safe_url,
                         "temperature": config.temperature,
                         "timeout_seconds": config.timeout_seconds,
                         "max_transport_retries": config.max_transport_retries,
                         "evaluations_per_finding": config.evaluations_per_finding,
                         "confidence_threshold": config.confidence_threshold},
            "rubric_sha256": _sha256(config.prompt.path),
            "review": {"sha256": hashlib.sha256(review_raw).hexdigest(),
                       "reviewer": review_document["reviewer"],
                       "reviewed_at": review_document["reviewed_at"]},
            "selected_case_count": len(selected), "corpus_case_count": len(corpus["cases"]),
        },
        "cases": rows, "agreement": _summary(rows), "diagnostics": _diagnostics(rows),
    }
    encoded = (json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    stream = tempfile.NamedTemporaryFile(dir=output.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(encoded)
        os.link(temporary, output)
    finally:
        temporary.unlink()
    return document


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m benchmarks.stage4_calibration")
    commands = parser.add_subparsers(dest="command", required=True)
    review = commands.add_parser("review", help="emit an unapproved human-review template offline")
    review.add_argument("--config-dir", type=Path)
    review.add_argument("--output", type=Path)
    review.add_argument("--control", action="store_true")
    run = commands.add_parser("calibrate")
    run.add_argument("--live", action="store_true", help="explicitly permit judge network calls")
    run.add_argument("--config-dir", type=Path, required=True)
    selection = run.add_mutually_exclusive_group()
    selection.add_argument("--case", action="append", default=[])
    selection.add_argument("--targeted", action="store_true")
    run.add_argument("--control", action="store_true")
    run.add_argument("--review", type=Path, required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--bundle-root", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.control and args.command == "calibrate" and (args.case or args.targeted):
        raise ValueError("case selection is not permitted with --control; the control must run in full")
    cohort_role = "acceptance_control" if args.control else "rubric_tuning"
    corpus = load_acceptance_control() if args.control else load_calibration_corpus()
    config = load_config(args.config_dir).judge
    if args.command == "review":
        document = review_template(corpus, config.prompt.path, cohort_role)
        text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(text)
        else:
            print(text, end="")
        return 0
    if not args.live:
        raise ValueError("calibrate requires explicit --live")
    if args.output.exists():
        raise FileExistsError(f"output already exists: {args.output}")
    case_ids = _TARGETED_IDS if args.targeted else args.case
    asyncio.run(calibrate(config=config, corpus=corpus, case_ids=case_ids, output=args.output,
                          review=args.review, bundle_root=args.bundle_root, cohort_role=cohort_role))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
