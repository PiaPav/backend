"""Offline loader for authored calibration fixtures, not a calibrated judge."""

import json
import re
from collections import Counter
from pathlib import Path, PurePosixPath

import jsonschema
import yaml

from .project import load_project


_ROOT = Path(__file__).resolve().parent
_STATUS = "authored_unreviewed_uncalibrated"
_VERDICTS = {"correct": "confirmed", "partial": "partial",
             "false": "unsupported", "exaggerated": "partial",
             "confirmed": "confirmed", "unsupported": "unsupported"}


def _fields(value: object, names: str, context: str) -> None:
    if not isinstance(value, dict) or value.keys() != set(names.split()):
        raise ValueError(f"{context}: expected fields {names}")


def _text(value: object, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{context}: expected nonblank text")
    return value


def _check_anchor(ref: object, root: Path, context: str) -> None:
    _fields(ref, "path line anchor", context)
    location = _text(ref["path"], context)
    anchor = _text(ref["anchor"], context)
    line = ref["line"]
    path = PurePosixPath(location)
    if (path.is_absolute() or path.as_posix() != location or ".." in path.parts
            or "\\" in location or ":" in location or not path.parts):
        raise ValueError(f"{context}: expected a project-relative POSIX path")
    target = root.joinpath(*path.parts).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"{context}: source path escapes project")
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"{context}: cannot read source {location}") from exc
    if type(line) is not int or not 1 <= line <= len(lines) or anchor not in lines[line - 1]:
        raise ValueError(f"{context}: stale source anchor at {location}:{line}")


def validate_calibration_corpus(corpus: object, *, acceptance_control: bool = False) -> None:
    """Raise ValueError for invalid v1 data, including stale local provenance.

    This checks contracts, not correctness of the authored judgments.
    """
    _fields(corpus, "version status cases", "corpus")
    if type(corpus["version"]) is not int or corpus["version"] != 1 or corpus["status"] != _STATUS:
        raise ValueError("corpus: invalid version or status")
    cases = corpus["cases"]
    if not isinstance(cases, list):
        raise ValueError("corpus: expected a case list")
    schema = json.loads((_ROOT / "schemas/judge_result.schema.json").read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    ids = set()
    counts = Counter()
    oracles = {}
    for case in cases:
        _fields(case, "id label project source_refs finding expected rationale", "case")
        case_id = _text(case["id"], "case id")
        if case_id in ids:
            raise ValueError(f"{case_id}: duplicate case id")
        ids.add(case_id)
        label = _text(case["label"], case_id)
        if label not in _VERDICTS:
            raise ValueError(f"{case_id}: unknown label {label}")
        counts[label] += 1
        _text(case["finding"], f"{case_id} finding")
        _text(case["rationale"], f"{case_id} rationale")
        project = _text(case["project"], case_id)
        if not re.fullmatch(r"[a-z][a-z0-9_]*", project):
            raise ValueError(f"{case_id}: invalid project name")
        if project not in oracles:
            oracles[project] = load_project(_ROOT / "projects" / project)
        oracle = oracles[project]
        expected = case["expected"]
        try:
            validator.validate(expected)
        except jsonschema.ValidationError as exc:
            raise ValueError(f"{case_id}: invalid judge_result: {exc.message}") from exc
        if not 0 <= expected["confidence"] <= 1:
            raise ValueError(f"{case_id}: invalid confidence")
        if expected["verdict"] != _VERDICTS[label]:
            raise ValueError(f"{case_id}: verdict does not match label")
        if bool(expected["unsupported_claims"]) != (label in {"false", "exaggerated", "unsupported"}):
            raise ValueError(f"{case_id}: unsupported claims do not match label")
        issue_id = expected["matched_issue_id"]
        if issue_id is not None and issue_id not in {issue.id for issue in oracle.expected_findings}:
            raise ValueError(f"{case_id}: unknown issue ID for {project}")
        refs = case["source_refs"]
        if not isinstance(refs, list) or not refs:
            raise ValueError(f"{case_id}: expected at least one source ref")
        root = (oracle.project_dir / "project").resolve()
        for ref in refs:
            _check_anchor(ref, root, case_id)
    required = {"confirmed", "partial", "unsupported"} if acceptance_control else {
        "correct", "partial", "false", "exaggerated"}
    minimum = 3 if acceptance_control else 5
    if set(counts) != required or any(counts[label] < minimum for label in required):
        raise ValueError(f"corpus: expected at least {minimum} cases per required label")


def load_calibration_corpus() -> dict:
    """Return a fresh, validated mapping loaded from the bundled UTF-8 YAML."""
    try:
        corpus = yaml.safe_load((_ROOT / "calibration_corpus.yml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot load calibration corpus: {exc}") from exc
    validate_calibration_corpus(corpus)
    return corpus


def load_acceptance_control() -> dict:
    """Return the separate, draft acceptance-control cohort."""
    try:
        corpus = yaml.safe_load((_ROOT / "acceptance_control.yml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"cannot load acceptance control: {exc}") from exc
    validate_calibration_corpus(corpus, acceptance_control=True)
    return corpus
