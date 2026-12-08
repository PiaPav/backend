"""Offline judging of saved Stage 3 results using trusted, secret-free fixtures."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Protocol, cast

from benchmarks.config import JudgeConfig
from benchmarks.evaluators import judge
from benchmarks.evaluators.judge_client import LLMJudgeClient, is_valid_judge_result
from benchmarks.evaluators.matcher import LEGACY_MATCHER_VERSION, MATCHER_VERSION, candidate_matches
from benchmarks.evidence import load_evidence_bundle
from benchmarks.project import _project_file, _reject_link_like, load_project
from benchmarks.runners.run_configuration import ResolvedRunConfiguration, validate_effective_configuration
from benchmarks.stage3_validation import read_stage3_run
from response_models.models import LLMAnalysis

_SOURCE_TOOLS = {"GET-CONTENT", "GET-CODE-RANGE"}
_SOURCE_BYTES = 65536
_SNIPPET_LINES = 16
_SNIPPET_CHARS = 2048


class FixtureEvaluator(Protocol):
    async def evaluate(self, messages: Sequence[Mapping[str, str]]) -> Mapping[str, object] | None:
        """Return a scripted decision (or None for an unavailable evaluation)."""
        ...


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


ORACLE_KEYS = ("project_id", "project_version", "project_sha256")
RUBRIC_KEYS = ("prompt_version", "prompt_sha256", "calibration_status",
               "evaluations_per_finding", "confidence_threshold")
SCOPE_KEYS = ("configuration_id", "configuration_sha256", "context_variant", "toolset_variant", "tool_budget")
EVIDENCE_KINDS = ("source", "graph", "metrics")


def review_reasons(decision, cards, evidence):
    reasons = ["unresolved_consensus"] if decision.requires_human_review else []
    relevant = [card for card in cards if decision.matched_issue_id in (None, card.id)]
    missing = []
    for kind in EVIDENCE_KINDS:
        for card in relevant:
            if getattr(card.required_data, kind) is not True:
                continue
            envelope = evidence[kind]
            rows = envelope.get("findings") if isinstance(envelope, Mapping) else None
            if isinstance(rows, list):
                row = next((item for item in rows if isinstance(item, Mapping)
                            and item.get("finding_id") == card.id), None)
                unavailable = row is None or row.get("status") != "available"
            else:  # Legacy v1 evidence only had a kind-wide status.
                unavailable = envelope["status"] == "missing"
            if unavailable:
                missing.append(f"required_{kind}_missing")
                break
    return reasons + missing


def _source(root: Path, location: str | None, allowed: bool, references: Sequence[str]) -> dict:
    if not allowed:
        return {"status": "missing", "reason": "outside_effective_scope"}
    if location is None:
        return {"status": "missing", "reason": "no_exact_location"}
    try:
        path = _project_file(root, location, "finding location")
        _reject_link_like(path, "source entry")
        for parent in path.relative_to(root).parents:
            _reject_link_like(root / parent, "source directory")
        with path.open("rb") as stream:
            raw = stream.read(_SOURCE_BYTES + 1)
        if len(raw) > _SOURCE_BYTES:
            return {"status": "missing", "reason": "source_file_limit"}
        lines = raw.decode("utf-8").splitlines()
    except (OSError, ValueError):
        return {"status": "missing", "reason": "source_unavailable"}
    if not lines:
        return {"status": "missing", "reason": "empty_source"}
    start = 0
    if len(lines) > _SNIPPET_LINES:
        # Prefer an exact oracle symbol on a source line over an arbitrary file prefix.
        symbols = {ref.rsplit(".", 1)[-1] for ref in references}
        symbols = {symbol for symbol in symbols if symbol.isidentifier()}
        anchor = next((i for i, line in enumerate(lines) if symbols.intersection(re.findall(r"\w+", line))), None)
        if anchor is None:
            return {"status": "missing", "reason": "no_snippet_anchor"}
        start = max(0, anchor - 3)
    selected = lines[start:start + _SNIPPET_LINES]
    text = "\n".join(selected)
    if len(text) > _SNIPPET_CHARS:
        return {"status": "missing", "reason": "snippet_character_limit"}
    return {"status": "available", "path": location, "start_line": start + 1,
            "end_line": start + len(selected), "file_sha256": _sha(raw),
            "snippet_sha256": _sha(text.encode("utf-8")), "text": text}


class _Evaluation:
    def __init__(self, payload: dict):
        self.payload = payload

    def as_dict(self) -> dict:
        return self.payload


class _FixtureAdapter:
    def __init__(self, evaluator: FixtureEvaluator, ids: list[str]):
        self.evaluator = evaluator
        self.ids = ids

    async def evaluate(self, messages: Sequence[Mapping[str, str]]) -> _Evaluation:
        try:
            reply = await self.evaluator.evaluate(messages)
            decision = dict(reply) if isinstance(reply, Mapping) else None
            json.dumps(decision, allow_nan=False)
        except Exception:
            return _Evaluation({"status": "judge_error", "result": None, "reason": "fixture_evaluation_failed"})
        if (not is_valid_judge_result(decision) or decision is None
                or (decision["matched_issue_id"] is not None and decision["matched_issue_id"] not in self.ids)):
            return _Evaluation({"status": "judge_error", "result": None, "reason": "invalid_fixture_decision"})
        # Consensus does not read claim text. Keep its cardinality separately, never its contents.
        count = len(decision["unsupported_claims"])
        decision["unsupported_claims"] = []
        return _Evaluation({"status": "completed", "result": decision, "unsupported_claim_count": count})


async def judge_saved_run(
    run_path: Path, project_dir: Path, *, effective: ResolvedRunConfiguration,
    config: JudgeConfig, evaluator: FixtureEvaluator, manifest_path: Path | None = None,
) -> dict:
    """Build judge_evidence without writes. The evaluator is trusted local fixture code.

    Use a stable, secret-free benchmark checkout and saved fixture. Scope describes
    configured access, not actual tool responses. Oracle snippets are retrospective.
    """
    if evaluator is None or isinstance(evaluator, LLMJudgeClient) or not callable(getattr(evaluator, "evaluate", None)):
        raise TypeError("an explicit offline fixture evaluator is required")
    raw = Path(run_path).read_bytes()
    run = read_stage3_run(raw)
    if run["technical_result"]["status"] != "passed":
        raise ValueError("only passed runs can be judged")
    oracle = load_project(project_dir)
    bundle = load_evidence_bundle(manifest_path, oracle) if manifest_path is not None else None
    identity = ORACLE_KEYS
    if any(run[key] != getattr(oracle, key) for key in identity):
        raise ValueError("run and oracle identity do not match")
    validate_effective_configuration(effective)
    scope_keys = {"configuration_id": "configuration_id", "configuration_sha256": "configuration_sha256",
                  "model": "analyzer_model", "prompt_version": "prompt_version", "prompt_sha256": "prompt_sha256",
                  "context_variant": "context_id", "toolset_variant": "toolset_id", "tool_budget": "tool_budget"}
    if any(run[key] != getattr(effective, attr) for key, attr in scope_keys.items()):
        raise ValueError("run and effective configuration do not match")
    analysis = LLMAnalysis.model_validate(run["llm_analysis"])
    historical_candidates = candidate_matches(analysis, oracle, version=LEGACY_MATCHER_VERSION)
    evaluation = run["deterministic_evaluation"]
    if (evaluation["candidate_matches"] != historical_candidates or
            any(row["finding_index"] is not None and row["finding_index"] >= len(historical_candidates)
                for row in evaluation["violations"])):
        raise ValueError("saved candidate indices or IDs do not match analysis and oracle")
    candidates = candidate_matches(analysis, oracle, version=MATCHER_VERSION)
    rubric = config.prompt.path.read_bytes()
    snapshot = run["judge_config"]
    settings = {"prompt_version": config.prompt.version, "prompt_sha256": _sha(rubric),
                "calibration_status": config.prompt.calibration_status or "uncalibrated",
                "evaluations_per_finding": config.evaluations_per_finding,
                "confidence_threshold": config.confidence_threshold}
    if (settings["prompt_sha256"] != config.prompt.sha256 or
            any(snapshot[key] != value for key, value in settings.items()) or
            type(config.evaluations_per_finding) is not int or config.evaluations_per_finding < 1 or
            not math.isfinite(config.confidence_threshold) or not 0 <= config.confidence_threshold <= 1):
        raise ValueError("rubric or consensus settings do not match saved judge configuration")
    prompt = rubric.decode("utf-8")
    source_allowed = effective.tool_budget > 0 and bool(_SOURCE_TOOLS.intersection(effective.tools))
    scope = {key: run[key] for key in SCOPE_KEYS}
    scope.update(graph_profile_id=effective.graph_profile_id, metrics_profile_id=effective.metrics_profile_id,
                 tools=list(effective.tools), source_access_configured=source_allowed)
    cards = {card.id: card for card in oracle.expected_findings}
    findings, queue = [], []
    for index, issue in enumerate(analysis.issues):
        ids = candidates[index]["expected_issue_ids"]
        selected = [cards[key] for key in ids]
        source = _source(oracle.project_dir / "project", issue.location, source_allowed,
                         [ref for card in selected for ref in card.evidence.nodes])
        replayed = (bundle.select_for_judging(selected) if bundle is not None else
                    {"graph": {"status": "missing", "reason": "not_replayed"},
                     "metrics": {"status": "missing", "reason": "not_replayed"}})
        evidence = {"source": source, **replayed}
        judgement = await judge.evaluate_finding(
            finding_index=index, finding=issue.model_dump(mode="json"),
            candidate_expected_cards=[asdict(card) for card in selected],
            relevant_evidence=evidence, system_prompt=prompt, config=config,
            client=cast(LLMJudgeClient, _FixtureAdapter(evaluator, ids)))
        row = dict(finding_index=index, expected_issue_ids=ids, status="judged",
                   evaluations=list(judgement.envelopes), consensus=asdict(judgement.consensus),
                   evidence={**evidence, "source": {key: value for key, value in source.items() if key != "text"}})
        reasons = review_reasons(judgement.consensus, selected, evidence)
        if reasons:
            queue.append(dict(finding_index=index, expected_issue_ids=ids, reasons=reasons))
        findings.append(row)
    result = dict(schema_version=2 if bundle is not None else 1, matcher_version=MATCHER_VERSION,
                 run_id=run["run_id"], run_sha256=_sha(raw), mode="fixture",
                oracle={key: run[key] for key in identity}, rubric=settings, effective_scope=scope,
                provenance=dict(source="local_oracle_checkout", graph="not_replayed", metrics="not_replayed",
                                limitations=["fixture decisions are not calibrated live judgements",
                                             "configured scope does not prove analyzer evidence access",
                                             "candidate cards are oracle expectations, not runtime observations",
                                             "bounded source snippets may omit relevant lines",
                                             "source text and free-form evaluator output are not persisted"]),
                 findings=findings, reviewer_queue=queue)
    if bundle is not None:
        result["evidence_binding"] = bundle.binding
        result["provenance"].update(graph="verified_producer_export", metrics="verified_producer_export")
    return result


def write_judge_evidence(output_path: Path, judge_evidence: dict) -> Path:
    """Publish a complete JSON file once, without replacing any existing path."""
    target = Path(output_path)
    encoded = (json.dumps(judge_evidence, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    stream = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(encoded)
        os.link(temporary, target)
    finally:
        temporary.unlink()
    return target
