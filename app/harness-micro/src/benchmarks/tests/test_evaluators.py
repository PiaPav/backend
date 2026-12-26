import json
from dataclasses import replace
from pathlib import Path

import pytest

from response_models.models import Issue, LLMAnalysis

from benchmarks.evaluators.deterministic import evaluate_deterministic
from benchmarks.evaluators.matcher import (FALLBACK_MATCHER_VERSION, LEGACY_MATCHER_VERSION,
                                           MATCHER_V3_VERSION, MATCHER_VERSION,
                                           SUPPORTED_MATCHER_VERSIONS, candidate_matches)
from benchmarks.project import load_project


PROJECT = Path(__file__).resolve().parents[1] / "projects" / "import_cycle"


def _issue(**changes: object) -> Issue:
    values = {
        "title": "Circular Import found", "severity": "high",
        "description": "There is a dependency problem.", "location": "package_a/service.py",
        "evidence": "The modules import each other.", "recommendation": "Move the interface.",
    }
    values.update(changes)
    return Issue(**values)  # type: ignore[arg-type]


@pytest.fixture
def live_arrow_evidence() -> str:
    return ("dependency.architecture: рёбра imports "
            "package_a/service.py → package_b/repository.py и "
            "package_b/repository.py → package_a/service.py, "
            "обе ссылки resolution=exact; прочие детали опущены")


def test_matcher_requires_exact_location_and_meaning_but_not_recommendation() -> None:
    oracle = load_project(PROJECT)
    analysis = LLMAnalysis(issues=[
        _issue(),
        _issue(location="service.py"),
        _issue(title="Coupling", description="Dependency problem", evidence="Imports", recommendation="Remove circular import"),
        _issue(title="DEPENDENCY CYCLE detected", location="package_b/repository.py"),
    ], strengths=[])
    assert candidate_matches(analysis, oracle, version=LEGACY_MATCHER_VERSION) == [
        {"finding_index": 0, "expected_issue_ids": ["ISSUE-001"]},
        {"finding_index": 1, "expected_issue_ids": []},
        {"finding_index": 2, "expected_issue_ids": []},
        {"finding_index": 3, "expected_issue_ids": ["ISSUE-001"]},
    ]


def test_matcher_can_return_multiple_ordered_candidates_for_one_issue() -> None:
    oracle = load_project(PROJECT)
    second = replace(oracle.expected_findings[0], id="ISSUE-002")
    oracle = replace(oracle, expected_findings=(oracle.expected_findings[0], second))
    assert candidate_matches(LLMAnalysis(issues=[_issue()], strengths=[]), oracle,
                             version=LEGACY_MATCHER_VERSION) == [
        {"finding_index": 0, "expected_issue_ids": ["ISSUE-001", "ISSUE-002"]},
    ]


def test_matcher_location_is_case_sensitive_while_meaning_is_casefolded() -> None:
    oracle = load_project(PROJECT)
    analysis = LLMAnalysis(issues=[
        _issue(title="CIRCULAR IMPORT"),
        _issue(title="CIRCULAR IMPORT", location="PACKAGE_A/service.py"),
    ], strengths=[])
    assert candidate_matches(analysis, oracle, version=LEGACY_MATCHER_VERSION) == [
        {"finding_index": 0, "expected_issue_ids": ["ISSUE-001"]},
        {"finding_index": 1, "expected_issue_ids": []},
    ]


def test_matcher_v2_has_narrow_live_import_cycle_fallback() -> None:
    oracle = load_project(PROJECT)
    location = "package_a/service.py, package_b/repository.py"
    valid = _issue(
        title="Обнаружена циклическая зависимость модулей",
        description="Два модуля образуют цикл.", location=location,
        evidence=("package_a/service.py imports package_b/repository.py; "
                  "package_b/repository.py imports package_a/service.py"),
    )
    assert candidate_matches(LLMAnalysis(issues=[valid], strengths=[]), oracle,
                             version=FALLBACK_MATCHER_VERSION) == [
        {"finding_index": 0, "expected_issue_ids": ["ISSUE-001"]},
    ]
    assert candidate_matches(LLMAnalysis(issues=[valid], strengths=[]), oracle,
                             version=LEGACY_MATCHER_VERSION)[0]["expected_issue_ids"] == []
    deterministic = evaluate_deterministic(LLMAnalysis(issues=[valid], strengths=[]), oracle)
    assert deterministic["candidate_matches"][0]["expected_issue_ids"] == []
    assert [row["code"] for row in deterministic["violations"]] == ["invalid_location"]


def test_matcher_v2_rejects_broad_import_cycle_fallbacks() -> None:
    oracle = load_project(PROJECT)
    both_edges = ("package_a/service.py imports package_b/repository.py; "
                  "package_b/repository.py imports package_a/service.py")
    issues = [
        _issue(location="service.py, package_b/repository.py", evidence=both_edges),
        _issue(location="package_a/service.py, other.py", evidence=both_edges),
        _issue(location="package_a/service.py, package_b/repository.py",
               evidence="package_a/service.py imports package_b/repository.py"),
        _issue(location="package_a/service.py, package_b/repository.py",
               evidence=("Mention package_a/service.py and package_b/repository.py. "
                         "The imports form a cycle.")),
    ]
    assert [row["expected_issue_ids"] for row in
             candidate_matches(LLMAnalysis(issues=issues, strengths=[]), oracle,
                               version=FALLBACK_MATCHER_VERSION)] == [[], [], [], []]


def test_matcher_v2_accepts_live_arrow_import_cycle(live_arrow_evidence: str) -> None:
    oracle = load_project(PROJECT)
    issue = _issue(
        title="Архитектурная зависимость", description="Найдена проблема.",
        location="package_a/service.py, package_b/repository.py",
        evidence=live_arrow_evidence,
    )
    assert candidate_matches(LLMAnalysis(issues=[issue], strengths=[]), oracle,
                             version=FALLBACK_MATCHER_VERSION) == [
        {"finding_index": 0, "expected_issue_ids": ["ISSUE-001"]},
    ]


def test_matcher_v2_rejects_unproven_arrow_import_cycles(live_arrow_evidence: str) -> None:
    oracle = load_project(PROJECT)
    location = "package_a/service.py, package_b/repository.py"
    issues = [
        _issue(location=location, evidence=(
            "dependency.architecture: рёбра imports "
            "package_a/service.py → package_b/repository.py; только одно ребро")),
        _issue(location=location, evidence=(
            "Imports are discussed separately; dependency.architecture: рёбра "
            "package_a/service.py → package_b/repository.py и "
            "package_b/repository.py → package_a/service.py")),
        _issue(location=location, evidence=live_arrow_evidence.replace(
            "package_a/service.py →", "other/package_a/service.py →", 1)),
        _issue(location=location, evidence=live_arrow_evidence.replace(
            "рёбра imports", "рёбра не imports")),
    ]
    assert [row["expected_issue_ids"] for row in
             candidate_matches(LLMAnalysis(issues=issues, strengths=[]), oracle,
                               version=FALLBACK_MATCHER_VERSION)] == [[], [], [], []]


def test_matcher_v3_requires_primary_intent_exact_endpoints_and_import_edges() -> None:
    oracle = load_project(PROJECT)
    evidence = ("рёбра imports package_a/service.py → package_b/repository.py и "
                "package_b/repository.py → package_a/service.py")
    issues = [
        _issue(title="Циклическая зависимость модулей", location="package_a/service.py", evidence=evidence),
        _issue(title="Dependency cycle", location=None, evidence=evidence),
        _issue(title="Dependency cycle", location="package_a/service.py, package_b/repository.py", evidence=evidence),
        _issue(title="Architecture note", description="Dependency cycle between modules.", location=None,
               evidence=evidence),
    ]
    assert [row["expected_issue_ids"] for row in candidate_matches(
        LLMAnalysis(issues=issues, strengths=[]), oracle, version=MATCHER_V3_VERSION)] == [
        ["ISSUE-001"], ["ISSUE-001"], ["ISSUE-001"], ["ISSUE-001"]]


@pytest.mark.parametrize("changes", [
    dict(title="Architecture", description="Coupling issue. Later clarification: dependency cycle."),
    dict(title="Architecture", description="Coupling issue.", recommendation="Remove the dependency cycle"),
    dict(title="No dependency cycle"),
    dict(title="Циклической зависимости нет"),
    dict(title="Dependency cycle", evidence=(
        "рёбра не imports package_a/service.py → package_b/repository.py и "
        "package_b/repository.py → package_a/service.py")),
    dict(title="Dependency cycle",
         evidence="only file:package_a/service.py imports file:package_b/repository.py"),
])
def test_matcher_v3_rejects_late_evidence_recommendation_and_negated_intent(
        changes: dict[str, object]) -> None:
    oracle = load_project(PROJECT)
    evidence = ("рёбра imports package_a/service.py → package_b/repository.py и "
                "package_b/repository.py → package_a/service.py")
    issue = _issue(**{"evidence": evidence, **changes})
    assert candidate_matches(LLMAnalysis(issues=[issue], strengths=[]), oracle,
                             version=MATCHER_V3_VERSION)[0]["expected_issue_ids"] == []


@pytest.mark.parametrize("evidence", [
    "import: file:package_a/service.py -> file:package_b/repository.py (mutual dependency)",
    "imports:package_a/service.py->package_b/repository.py (cycle)",
    "package_a/service.py imports package_b/repository.py, which depends back on package_a/service.py",
    "import: package_a/service.py and package_b/repository.py form a mutual dependency",
])
def test_matcher_v3_accepts_local_exact_import_evidence_formats(evidence: str) -> None:
    oracle = load_project(PROJECT)
    issue = _issue(title="Dependency cycle", location=None, evidence=evidence)
    analysis = LLMAnalysis(issues=[issue], strengths=[])
    for version in (MATCHER_V3_VERSION, MATCHER_VERSION):
        assert candidate_matches(analysis, oracle, version=version)[0]["expected_issue_ids"] == [
            "ISSUE-001"]


def test_matcher_v3_ascii_arrow_does_not_weaken_long_path_prefix_guard() -> None:
    oracle = load_project(PROJECT)
    issue = _issue(
        title="Dependency cycle", location=None,
        evidence="imports:other/package_a/service.py->package_b/repository.py (cycle)",
    )
    assert candidate_matches(LLMAnalysis(issues=[issue], strengths=[]), oracle,
                             version=MATCHER_V3_VERSION)[0]["expected_issue_ids"] == []


def test_dependency_cycle_note_fixtures_replay_v1_v2_v3() -> None:
    oracle = load_project(PROJECT)
    fixture = json.loads((Path(__file__).parent / "fixtures" /
                          "dependency_cycle_matcher_v3.json").read_text(encoding="utf-8"))
    for note in fixture["notes"]:
        issue = _issue(**{key: note[key] for key in ("title", "description", "location", "evidence")})
        analysis = LLMAnalysis(issues=[issue], strengths=[])
        for version in (LEGACY_MATCHER_VERSION, FALLBACK_MATCHER_VERSION, MATCHER_V3_VERSION):
            assert candidate_matches(analysis, oracle, version=version)[0]["expected_issue_ids"] == (
                note["expected"][str(version)])


def test_matcher_v4_versions_and_fresh_run_excerpt() -> None:
    assert SUPPORTED_MATCHER_VERSIONS == (1, 2, 3, 4, 5)
    oracle = load_project(PROJECT)
    issue = _issue(
        title="Циклическая зависимость между пакетами package_a и package_b",
        description=("Модули ссылаются друг на друга встречными импортами: "
                     "package_a/service.py импортирует package_b.repository, а "
                     "package_b/repository.py импортирует package_a.service."),
        location="package_a/service.py; package_b/repository.py",
        evidence=("package_a/service.py: `from package_b import repository`; "
                  "package_b/repository.py: `from package_a import service`, "
                  "`return service.load_item(item_id)`.")
    )
    assert candidate_matches(LLMAnalysis(issues=[issue], strengths=[]), oracle) == [
        {"finding_index": 0, "expected_issue_ids": ["ISSUE-001"]},
    ]


@pytest.mark.parametrize("changes", [
    {"evidence": ("Mentions cycle and paths package_a/service.py; "
                  "package_b/repository.py, but supplies no import statements.")},
    {"evidence": "package_a/service.py: `from package_b import repository`"},
    {"evidence": ("package_a/service.py: `from package_b import repository`; "
                  "other/package_b/repository.py: `from package_a import service`")},
])
def test_matcher_v4_requires_both_exact_python_import_sides(changes: dict[str, object]) -> None:
    oracle = load_project(PROJECT)
    issue = _issue(title="Dependency cycle", location=None, **changes)
    assert candidate_matches(LLMAnalysis(issues=[issue], strengths=[]), oracle)[0][
        "expected_issue_ids"] == []


def test_deterministic_positive_case() -> None:
    result = evaluate_deterministic(LLMAnalysis(issues=[_issue()], strengths=[]), load_project(PROJECT))
    assert all(check["passed"] for check in result["checks"])
    assert result["violations"] == []


def test_deterministic_reports_stable_edge_case_violations() -> None:
    oracle = load_project(PROJECT)
    duplicate = _issue(severity="critical", location=None, evidence="Guaranteed Runtime Failure")
    analysis = LLMAnalysis(issues=[
        _issue(severity="low", location="package_a\\service.py"),
        duplicate,
        duplicate,
    ], strengths=[])
    result = evaluate_deterministic(analysis, oracle)
    assert [item["code"] for item in result["violations"]] == [
        "invalid_location",
        "forbidden_claim_lexical_match",
        "forbidden_claim_lexical_match",
        "exact_duplicate",
        "severity_order",
    ]
    assert result["violations"][-2]["finding_index"] == 2
    assert len(result["candidate_matches"]) == 3


def test_deterministic_output_is_repeatable_and_forbidden_scan_covers_all_text_fields() -> None:
    oracle = load_project(PROJECT)
    claim = "ALWAYS RAISES IMPORTERROR"
    issue = _issue(
        title=claim,
        description=claim,
        location=None,
        evidence=claim,
        recommendation=claim,
    )
    analysis = LLMAnalysis(issues=[issue], strengths=[])

    first = evaluate_deterministic(analysis, oracle)
    assert evaluate_deterministic(analysis, oracle) == first
    violations = first["violations"]
    assert [item["code"] for item in violations] == ["forbidden_claim_lexical_match"] * 4
    assert [item["finding_index"] for item in violations] == [0, 0, 0, 0]
