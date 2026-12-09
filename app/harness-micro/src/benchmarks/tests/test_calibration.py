from collections import Counter
from copy import deepcopy

import pytest

from benchmarks.calibration import (load_acceptance_control, load_calibration_corpus,
                                    validate_calibration_corpus)


@pytest.fixture(scope="module")
def corpus():
    return load_calibration_corpus()


def test_bundled_corpus(corpus):
    assert corpus["status"] == "authored_unreviewed_uncalibrated"
    assert Counter(case["label"] for case in corpus["cases"]) == {
        "correct": 5, "partial": 5, "false": 5, "exaggerated": 5,
    }
    assert len({case["id"] for case in corpus["cases"]}) == 20


def test_acceptance_control_is_separate_balanced_and_draft():
    control = load_acceptance_control()
    assert Counter(case["label"] for case in control["cases"]) == {
        "confirmed": 3, "partial": 3, "unsupported": 3,
    }
    assert all(case["id"].startswith("control-") for case in control["cases"])
    assert control["status"] == "authored_unreviewed_uncalibrated"


@pytest.mark.parametrize(("section", "field", "value", "error"), [
    (None, "label", "unknown", "unknown label"),
    (None, "label", "partial", "verdict does not match label"),
    ("expected", "evidence_score", 4, "invalid judge_result"),
    ("expected", "matched_issue_id", None, "invalid judge_result"),
    ("expected", "matched_issue_id", "ISSUE-999", "unknown issue ID"),
    ("source_refs", "line", 2, "stale source anchor"),
    ("source_refs", "anchor", "invented source", "stale source anchor"),
    ("source_refs", "path", "../benchmark.yml", "project-relative POSIX path"),
])
def test_rejects_invalid_cases(corpus, section, field, value, error):
    invalid = deepcopy(corpus)
    case = invalid["cases"][0]
    target = case if section is None else case[section]
    if section == "source_refs":
        target = target[0]
    target[field] = value
    with pytest.raises(ValueError, match=error):
        validate_calibration_corpus(invalid)


def test_rejects_duplicate_and_missing_cases(corpus):
    invalid = deepcopy(corpus)
    removed = invalid["cases"].pop()
    with pytest.raises(ValueError, match="expected at least 5 cases per required label"):
        validate_calibration_corpus(invalid)
    invalid["cases"].extend([removed, removed])
    with pytest.raises(ValueError, match="duplicate case id"):
        validate_calibration_corpus(invalid)
