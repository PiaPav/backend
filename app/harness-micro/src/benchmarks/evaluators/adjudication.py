"""Pure validation and recomputation for schema-v3 saved adjudication sidecars."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from functools import lru_cache
from pathlib import Path
from statistics import median
from typing import Mapping, Sequence

import jsonschema
from referencing import Registry

QUALITY_AXES = ("factual", "evidence", "location", "severity", "recommendation")


def adjudication_prompt_resources() -> tuple[str, str, dict]:
    """Return the exact system prompt, its digest, and the locally enforced schema."""
    root = Path(__file__).resolve().parents[1]
    rubric = (root / "prompts" / "adjudication-v1.md").read_text(encoding="utf-8")
    schema = json.loads((root / "schemas" / "adjudication_result.schema.json").read_text(encoding="utf-8"))
    schema_text = json.dumps(schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    prompt = f"{rubric}\n\n## Required JSON Schema\n```json\n{schema_text}\n```\n"
    return prompt, hashlib.sha256(prompt.encode("utf-8")).hexdigest(), schema


@lru_cache(maxsize=1)
def adjudication_validator() -> jsonschema.Draft202012Validator:
    path = Path(__file__).resolve().parents[1] / "schemas" / "adjudication_result.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    return jsonschema.Draft202012Validator(schema, registry=Registry())


def validate_adjudication(value: object, valid_issue_ids: Sequence[str]) -> bool:
    try:
        adjudication_validator().validate(value)
    except Exception:
        return False
    return not (isinstance(value, Mapping) and value["detection"] == "match"
                and value["matched_issue_id"] not in set(valid_issue_ids))


def consensus(evaluations: Sequence[Mapping[str, object]], valid_issue_ids: Sequence[str]) -> dict:
    """Recompute Detection and Quality; malformed/technical votes are simply unavailable."""
    results = [row.get("result") for row in evaluations if row.get("status") == "completed"]
    valid = [item for item in results if validate_adjudication(item, valid_issue_ids)]
    pairs = Counter((item["detection"], item["matched_issue_id"]) for item in valid)
    winners = [pair for pair, count in pairs.items() if count >= 2]
    detection = winners[0][0] if len(winners) == 1 else None
    matched_id = winners[0][1] if len(winners) == 1 else None
    detection_review = detection in (None, "uncertain")
    quality, quality_review = {}, False
    for axis in QUALITY_AXES:
        scores = [item["quality"][axis] for item in valid if item["quality"][axis] is not None]
        quality[axis] = float(median(scores)) if len(scores) >= 2 else None
        quality_review = quality_review or len(scores) < 2 or (scores and min(scores) == 0 and max(scores) == 2)
    return {"detection": detection, "matched_issue_id": matched_id, "quality": quality,
            "detection_requires_human_review": detection_review,
            "quality_requires_human_review": quality_review,
            "requires_human_review": detection_review or quality_review}


def recompute_finding(finding: Mapping[str, object]) -> dict:
    """Public replay helper used by reporting; expected_issue_ids is the ID allow-list."""
    return consensus(finding.get("evaluations", []), finding.get("expected_issue_ids", []))


def validate_finding(finding: object) -> bool:
    """Validate the persisted, text-free portion needed for deterministic report replay."""
    if not isinstance(finding, Mapping):
        return False
    evaluations = finding.get("evaluations")
    ids = finding.get("expected_issue_ids")
    if (type(finding.get("finding_index")) is not int or not isinstance(evaluations, list)
            or len(evaluations) != 3 or not isinstance(ids, list)
            or any(not isinstance(item, str) for item in ids)):
        return False
    for repeat, row in enumerate(evaluations, 1):
        if (not isinstance(row, Mapping) or row.get("evaluation_repeat") != repeat
                or row.get("status") not in ("completed", "judge_error", "infrastructure_error")):
            return False
        if row["status"] == "completed" and not validate_adjudication(row.get("result"), ids):
            return False
        if row["status"] != "completed" and row.get("result") is not None:
            return False
    return True
