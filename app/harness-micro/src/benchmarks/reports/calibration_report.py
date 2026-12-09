"""Safe, offline aggregation and comparison of Stage 4 calibration runs."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path

from benchmarks.calibration import load_acceptance_control, load_calibration_corpus
from benchmarks.stage4_calibration import _TARGETED_IDS, _corpus_path, _sha256

_INVALID_REASONS = {
    "invalid_judge_response", "invalid_json", "schema_violation", "provider_response_shape",
}
_PAIR_FIELDS = ("verdict", "matched_issue_id")
_VERDICTS = {"confirmed", "partial", "unsupported", "novel", "abstain"}
_STATUSES = {"completed", "judge_error", "infrastructure_error"}
_TUNING_IDS = {
    f"{project}-{kind}"
    for project in ("tags", "parse", "dedup", "checkout", "desk")
    for kind in ("correct", "partial", "false", "exaggerated")
}
_CONTROL_IDS = {
    "control-tags-confirmed", "control-parse-confirmed", "control-desk-confirmed",
    "control-tags-partial", "control-dedup-partial", "control-checkout-partial",
    "control-parse-unsupported", "control-checkout-unsupported", "control-desk-unsupported",
}
_CASE_IDS = _TUNING_IDS | _CONTROL_IDS
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_SETTING_FIELDS = ("model", "url", "temperature", "timeout_seconds",
                   "max_transport_retries", "evaluations_per_finding", "confidence_threshold")


def _pairs(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant: {value}")


def _load(path: Path) -> tuple[dict[str, object], str]:
    raw = path.read_bytes()
    try:
        value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid calibration JSON: {path.name}") from exc
    if not isinstance(value, dict) or value.get("schema_version") not in (1, 2):
        raise ValueError(f"unsupported calibration report: {path.name}")
    return value, hashlib.sha256(raw).hexdigest()


def _object(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _provenance(document: Mapping[str, object]) -> dict[str, object]:
    schema_version = document.get("schema_version")
    provenance = _object(document.get("provenance"), "provenance")
    settings = _object(provenance.get("settings"), "provenance.settings")
    threshold = settings.get("confidence_threshold", provenance.get(
        "confidence_threshold", document.get("confidence_threshold")))
    version = settings.get("judge_config_version", provenance.get(
        "judge_config_version", document.get("judge_config_version")))
    role = document.get("cohort_role", provenance.get("cohort_role", "rubric_tuning"))
    values: dict[str, object] = {
        "corpus": document.get("corpus_sha256"),
        "rubric": provenance.get("rubric_sha256", document.get("rubric_sha256")),
        "rubric_version": document.get("rubric_version"),
        "config_version": version, "role": role,
        **{name: settings.get(name) for name in (
            "model", "url", "temperature", "timeout_seconds", "max_transport_retries",
            "evaluations_per_finding")},
        "confidence_threshold": threshold,
    }
    if not isinstance(values["rubric"], str) or not _SHA256.fullmatch(values["rubric"]):
        raise ValueError("invalid rubric hash")
    if schema_version == 2:
        if document.get("status") != "calibration_run_not_automatically_calibrated":
            raise ValueError("invalid v2 calibration status")
        required = set(_SETTING_FIELDS)
        if set(settings) != required:
            raise ValueError("v2 provenance.settings has invalid fields")
        if (not isinstance(values["corpus"], str) or not _SHA256.fullmatch(values["corpus"])
                or not isinstance(values["rubric"], str) or not _SHA256.fullmatch(values["rubric"])
                or document.get("rubric_sha256") != values["rubric"]
                or not isinstance(values["rubric_version"], str)
                or not _SEMVER.fullmatch(values["rubric_version"])
                or not isinstance(values["config_version"], str)
                or not _SEMVER.fullmatch(values["config_version"])):
            raise ValueError("invalid v2 provenance identity")
        if (not isinstance(values["model"], str) or not values["model"]
                or not isinstance(values["url"], str) or not values["url"]
                or type(values["temperature"]) not in (int, float) or not 0 <= values["temperature"] <= 2
                or type(values["timeout_seconds"]) is not int or values["timeout_seconds"] <= 0
                or type(values["max_transport_retries"]) is not int or values["max_transport_retries"] < 0
                or type(values["evaluations_per_finding"]) is not int or values["evaluations_per_finding"] < 1
                or type(values["confidence_threshold"]) not in (int, float)
                or not 0 <= values["confidence_threshold"] <= 1):
            raise ValueError("invalid v2 provenance settings")
    if any(value is not None and not isinstance(value, (str, int, float, bool))
           for value in values.values()):
        raise ValueError("invalid provenance value")
    unavailable = [name for name in (*_SETTING_FIELDS, "rubric_version", "config_version")
                   if values.get(name) is None]
    values["unavailable"] = unavailable
    if role not in ("rubric_tuning", "acceptance_control"):
        raise ValueError("invalid cohort role")
    expected_corpus = _sha256(_corpus_path(str(role)))
    if values["corpus"] != expected_corpus:
        raise ValueError("corpus hash is not the bundled cohort")
    return values


def _verdict(value: object, label: str, *, nullable: bool = False) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or value not in _VERDICTS:
        raise ValueError(f"{label} has an invalid verdict")
    return value


def _pair(value: Mapping[str, object], label: str, *, consensus: bool = False) -> tuple[object, object]:
    verdict = _verdict(value.get("verdict"), label, nullable=consensus)
    issue = value.get("matched_issue_id")
    if issue is not None and (not isinstance(issue, str) or not issue):
        raise ValueError(f"{label} has an invalid matched_issue_id")
    if verdict in ("confirmed", "partial") and issue is None:
        raise ValueError(f"{label} requires matched_issue_id")
    if verdict in ("unsupported", "novel", "abstain") and issue is not None:
        raise ValueError(f"{label} must not have matched_issue_id")
    return verdict, issue


def _cases(document: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    provenance = _provenance(document)
    corpus = (load_acceptance_control() if provenance["role"] == "acceptance_control"
              else load_calibration_corpus())
    bundled_expected = {case["id"]: case["expected"] for case in corpus["cases"]}
    rows = document.get("cases")
    if not isinstance(rows, list):
        raise ValueError("cases must be an array")
    result: dict[str, Mapping[str, object]] = {}
    for value in rows:
        row = _object(value, "case")
        case_id = row.get("case_id")
        if not isinstance(case_id, str) or case_id not in _CASE_IDS or case_id in result:
            raise ValueError("invalid or duplicate case_id")
        envelopes = row.get("envelopes")
        if not isinstance(envelopes, list):
            raise ValueError(f"{case_id}: envelopes must be an array")
        expected = _object(row.get("expected"), f"{case_id}.expected")
        if expected != bundled_expected[case_id]:
            raise ValueError(f"{case_id}: expected result is not from the bundled corpus")
        observed = _object(row.get("consensus"), f"{case_id}.consensus")
        _pair(expected, f"{case_id}.expected")
        observed_pair = _pair(observed, f"{case_id}.consensus", consensus=True)
        review = observed.get("requires_human_review")
        if type(review) is not bool or (observed_pair[0] is None and review is not True):
            raise ValueError(f"{case_id}: invalid consensus resolution")
        expected_votes = _provenance(document).get("evaluations_per_finding")
        if type(expected_votes) is not int or expected_votes < 1 or len(envelopes) != expected_votes:
            raise ValueError(f"{case_id}: invalid vote count")
        for value in envelopes:
            envelope = _object(value, f"{case_id}.envelope")
            status = envelope.get("status")
            if status not in _STATUSES:
                raise ValueError(f"{case_id}: invalid envelope status")
            result_value = envelope.get("result")
            if status == "completed":
                result_row = _object(result_value, f"{case_id}.envelope.result")
                _pair(result_row, f"{case_id}.envelope.result")
            elif result_value is not None:
                raise ValueError(f"{case_id}: failed envelope must not contain a result")
        result[case_id] = row
    _validate_saved_summary(document, result)
    if provenance["role"] == "acceptance_control" and set(result) != _CONTROL_IDS:
        raise ValueError("acceptance control report must contain the full cohort")
    saved = _object(document.get("provenance"), "provenance")
    if document.get("schema_version") == 2 and (
            saved.get("selected_case_count") != len(result)
            or saved.get("corpus_case_count") != (len(_CONTROL_IDS) if provenance["role"] == "acceptance_control" else len(_TUNING_IDS))):
        raise ValueError("v2 provenance case counts do not match the cohort")
    return result


def _validate_saved_summary(document: Mapping[str, object], cases: Mapping[str, Mapping[str, object]]) -> None:
    agreement = _object(document.get("agreement"), "agreement")
    resolved = sum(row["consensus"].get("requires_human_review") is False for row in cases.values())  # type: ignore[union-attr]
    matches = sum(
        row["consensus"].get("requires_human_review") is False  # type: ignore[union-attr]
        and _pair(row["consensus"], "consensus", consensus=True) == _pair(row["expected"], "expected")  # type: ignore[arg-type]
        for row in cases.values()
    )
    statuses = Counter(envelope["status"] for row in cases.values() for envelope in row["envelopes"])  # type: ignore[index]
    expected = {
        "attempted_cases": len(cases), "resolved_without_review": resolved,
        "unresolved": len(cases) - resolved, "technical_status_counts": dict(sorted(statuses.items())),
    }
    if any(agreement.get(key) != value for key, value in expected.items()):
        raise ValueError("agreement does not match cases")
    exact = _object(agreement.get("exact_verdict_and_issue_id"), "agreement exact pair")
    rate = matches / len(cases) if cases else None
    if (exact.get("matches") != matches or exact.get("denominator") != len(cases)
            or exact.get("rate") != rate):
        raise ValueError("agreement exact pair does not match cases")
    diagnostics = document.get("diagnostics")
    if diagnostics is not None:
        diagnostics = _object(diagnostics, "diagnostics")
        if (diagnostics.get("technical_status_counts") != dict(sorted(statuses.items()))
                or diagnostics.get("cases_requiring_human_review") != len(cases) - resolved):
            raise ValueError("diagnostics do not match cases")


def _safe_reason(envelope: Mapping[str, object]) -> str | None:
    error = envelope.get("error")
    reason = error.get("type") if isinstance(error, Mapping) else None
    return reason if reason in _INVALID_REASONS else None


def _summarize(documents: Sequence[Mapping[str, object]], selected: set[str] | None = None) -> dict[str, object]:
    case_maps = [_cases(document) for document in documents]
    ids = set(case_maps[0]) if case_maps else set()
    if any(set(rows) != ids for rows in case_maps[1:]):
        raise ValueError("reports in a group do not select identical case IDs")
    ids = ids if selected is None else ids & selected
    per_case: dict[str, object] = {}
    total = Counter()
    group_calibration = Counter()
    confusion: dict[str, Counter[str]] = defaultdict(Counter)
    vote_status = Counter()
    invalid_reasons = Counter()
    for case_id in sorted(ids):
        counts = Counter()
        calibration = Counter()
        case_confusion: dict[str, Counter[str]] = defaultdict(Counter)
        case_votes = Counter()
        case_invalid = Counter()
        for rows in case_maps:
            row = rows[case_id]
            expected, observed = (_object(row[name], f"{case_id}.{name}") for name in ("expected", "consensus"))
            unresolved = observed.get("verdict") is None or observed.get("requires_human_review") is not False
            expected_verdict = expected.get("verdict")
            observed_verdict = observed.get("verdict")
            if expected_verdict in ("confirmed", "partial"):
                calibration["positive_denominator"] += 1
                if unresolved:
                    calibration["positive_unresolved"] += 1
                elif (observed_verdict in ("confirmed", "partial")
                      and observed.get("matched_issue_id") == expected.get("matched_issue_id")):
                    calibration["positive_hits"] += 1
                elif observed_verdict in ("confirmed", "partial"):
                    calibration["positive_wrong_issue_id"] += 1
                else:
                    calibration["positive_other_resolved"] += 1
            elif expected_verdict == "unsupported":
                calibration["negative_denominator"] += 1
                if unresolved:
                    calibration["negative_unresolved"] += 1
                elif observed_verdict == "unsupported" and observed.get("matched_issue_id") is None:
                    calibration["negative_rejected"] += 1
                elif observed_verdict in ("confirmed", "partial"):
                    calibration["negative_false_acceptance"] += 1
                else:
                    calibration["negative_other_resolved"] += 1
            expected_key = str(expected.get("verdict"))
            observed_key = "unresolved" if unresolved else str(observed.get("verdict"))
            confusion[expected_key][observed_key] += 1
            case_confusion[expected_key][observed_key] += 1
            counts["attempted"] += 1
            if unresolved:
                counts["unresolved"] += 1
            elif tuple(observed.get(key) for key in _PAIR_FIELDS) == tuple(expected.get(key) for key in _PAIR_FIELDS):
                counts["exact_matches"] += 1
            else:
                counts["exact_errors"] += 1
            for envelope_value in row["envelopes"]:  # type: ignore[index]
                envelope = _object(envelope_value, f"{case_id}.envelope")
                status = str(envelope.get("status"))
                vote_status[status] += 1
                case_votes[status] += 1
                reason = _safe_reason(envelope)
                if reason:
                    invalid_reasons[reason] += 1
                    case_invalid[reason] += 1
        counts["resolved"] = counts["attempted"] - counts["unresolved"]
        total.update(counts)
        per_case[case_id] = _metric_block(
            counts, case_confusion, case_votes, case_invalid, calibration)
        group_calibration.update(calibration)
    return {
        **_metric_block(total, confusion, vote_status, invalid_reasons, group_calibration),
        "case_ids": sorted(ids), "per_case": per_case,
    }


def _metric_block(counts: Counter, confusion: Mapping[str, Counter[str]],
                  vote_status: Counter, invalid_reasons: Counter,
                  calibration: Counter) -> dict[str, object]:
    attempted, resolved, matches = counts["attempted"], counts["resolved"], counts["exact_matches"]
    return {
        "counts": dict(sorted(counts.items())),
        "exact_pair": {"matches": matches, "denominator": attempted,
                       "rate": matches / attempted if attempted else None},
        "exact_pair_resolved": {"matches": matches, "denominator": resolved,
                                 "rate": matches / resolved if resolved else None},
        "mvp_calibration": _calibration_metric(calibration),
        "confusion_expected_to_observed": {
            key: dict(sorted(value.items())) for key, value in sorted(confusion.items())
        },
        "votes": {"status_counts": dict(sorted(vote_status.items())),
                  "invalid_reason_counts": dict(sorted(invalid_reasons.items())),
                  "total": sum(vote_status.values())},
    }


def _calibration_metric(counts: Counter) -> dict[str, object]:
    positive = counts["positive_denominator"]
    negative = counts["negative_denominator"]
    recognized = counts["positive_hits"] + counts["negative_rejected"]
    denominator = positive + negative
    return {
        "positive": {
            "denominator": positive,
            "hits": counts["positive_hits"],
            "misses": (positive - counts["positive_hits"] - counts["positive_unresolved"]),
            "wrong_issue_id": counts["positive_wrong_issue_id"],
            "other_resolved": counts["positive_other_resolved"],
            "unresolved": counts["positive_unresolved"],
            "recognition_rate": counts["positive_hits"] / positive if positive else None,
            "null_rate": counts["positive_unresolved"] / positive if positive else None,
        },
        "negative": {
            "denominator": negative,
            "rejected": counts["negative_rejected"],
            "false_acceptance": counts["negative_false_acceptance"],
            "other_resolved": counts["negative_other_resolved"],
            "unresolved": counts["negative_unresolved"],
            "rejection_rate": counts["negative_rejected"] / negative if negative else None,
            "null_rate": counts["negative_unresolved"] / negative if negative else None,
        },
        "recognition": {"matches": recognized, "denominator": denominator,
                        "rate": recognized / denominator if denominator else None},
    }


def _safe_group_provenance(document: Mapping[str, object]) -> dict[str, object]:
    provenance = _provenance(document)
    return {
        "corpus_sha256": provenance["corpus"],
        "rubric_sha256": provenance["rubric"],
        "rubric_version": provenance["rubric_version"],
        "judge_config_version": provenance["config_version"],
        "cohort_role": provenance["role"],
        "settings": {name: provenance[name] for name in _SETTING_FIELDS
                     if name not in provenance["unavailable"]},
        "unavailable_legacy_parameters": list(provenance["unavailable"]),
    }


def build_calibration_report(baseline: Sequence[str | Path], candidate: Sequence[str | Path] = (),
                             *, targeted: bool = False) -> dict[str, object]:
    """Validate, aggregate, and optionally compare saved calibration reports."""
    if not baseline:
        raise ValueError("at least one baseline report is required")
    paths = [Path(value).resolve() for value in (*baseline, *candidate)]
    if len(paths) != len(set(paths)):
        raise ValueError("duplicate input file")
    loaded = [_load(path) for path in paths]
    digests = [digest for _, digest in loaded]
    if len(digests) != len(set(digests)):
        raise ValueError("duplicate calibration report content")
    cut = len(baseline)
    groups = [loaded[:cut], loaded[cut:]]
    for group in groups:
        if group and any(_provenance(document) != _provenance(group[0][0]) for document, _ in group[1:]):
            raise ValueError("provenance differs within a report group")
        if group:
            first_gold = {case_id: _pair(row["expected"], "expected")
                          for case_id, row in _cases(group[0][0]).items()}  # type: ignore[arg-type]
            for document, _ in group[1:]:
                gold = {case_id: _pair(row["expected"], "expected")
                        for case_id, row in _cases(document).items()}  # type: ignore[arg-type]
                if gold != first_gold:
                    raise ValueError("gold pairs differ within a report group")
    baseline_docs = [row[0] for row in groups[0]]
    candidate_docs = [row[0] for row in groups[1]]
    baseline_ids = set(_cases(baseline_docs[0]))
    selected = None
    if targeted:
        selected = set(_TARGETED_IDS)
        if candidate_docs and set(_cases(candidate_docs[0])) != selected:
            raise ValueError("targeted candidate must contain the pinned case IDs")
        if not selected <= baseline_ids:
            raise ValueError("targeted case IDs are absent from baseline")
    baseline_summary = _summarize(baseline_docs, selected)
    result: dict[str, object] = {
        "schema_version": 1, "mode": "offline_calibration_report", "targeted": targeted,
        "baseline": {"input_files": len(groups[0]), "unique_reports": len(groups[0]),
                     "provenance": _safe_group_provenance(baseline_docs[0]),
                      "unique_cases": len(baseline_summary["case_ids"]),
                     "case_repeats": baseline_summary["counts"]["attempted"], **baseline_summary},
        "candidate": None, "comparison": None,
    }
    if candidate_docs:
        candidate_summary = _summarize(candidate_docs)
        if baseline_summary["case_ids"] != candidate_summary["case_ids"]:
            raise ValueError("baseline and candidate do not select identical case IDs")
        bp, cp = _provenance(baseline_docs[0]), _provenance(candidate_docs[0])
        known_in_both = set(_SETTING_FIELDS) - set(bp["unavailable"]) - set(cp["unavailable"])
        if bp["corpus"] != cp["corpus"] or any(bp[name] != cp[name] for name in known_in_both):
            raise ValueError("baseline and candidate corpus, model, or parameters differ")
        if bp["role"] != cp["role"]:
            raise ValueError("control and tuning cohorts must not be compared")
        selected_ids = selected if selected is not None else baseline_ids
        baseline_pairs = {case_id: _pair(row["expected"], "expected") for case_id, row in _cases(baseline_docs[0]).items() if case_id in selected_ids}  # type: ignore[arg-type]
        candidate_pairs = {case_id: _pair(row["expected"], "expected") for case_id, row in _cases(candidate_docs[0]).items()}  # type: ignore[arg-type]
        if baseline_pairs != candidate_pairs:
            raise ValueError("baseline and candidate gold pairs differ")
        result["candidate"] = {"input_files": len(groups[1]), "unique_reports": len(groups[1]),
                               "provenance": _safe_group_provenance(candidate_docs[0]),
                                "unique_cases": len(candidate_summary["case_ids"]),
                               "case_repeats": candidate_summary["counts"]["attempted"],
                               **candidate_summary}
        b, c = baseline_summary["exact_pair"], candidate_summary["exact_pair"]
        br = baseline_summary["mvp_calibration"]["recognition"]["rate"]  # type: ignore[index]
        cr = candidate_summary["mvp_calibration"]["recognition"]["rate"]  # type: ignore[index]
        result["comparison"] = {
            "exact_pair_rate_delta": c["rate"] - b["rate"],  # type: ignore[operator,index]
            "mvp_recognition_rate_delta": None if br is None or cr is None else cr - br,
        }
    return result


def render_json(report: Mapping[str, object]) -> str:
    return json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m benchmarks.reports.calibration_report")
    parser.add_argument("--baseline", type=Path, nargs="+", required=True)
    parser.add_argument("--candidate", type=Path, nargs="+")
    parser.add_argument("--targeted", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        report = build_calibration_report(args.baseline, args.candidate or (), targeted=args.targeted)
    except (OSError, ValueError):
        sys.stderr.write("error: invalid calibration input\n")
        return 2
    sys.stdout.write(render_json(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
