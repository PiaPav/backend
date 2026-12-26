"""Conservative candidate generation without verdict assignment."""

import re
from collections.abc import Mapping

from response_models.models import LLMAnalysis

from benchmarks.project import ProjectOracle


MATCHER_V1_VERSION = 1
MATCHER_V2_VERSION = 2
LEGACY_MATCHER_VERSION = MATCHER_V1_VERSION
FALLBACK_MATCHER_VERSION = MATCHER_V2_VERSION
MATCHER_V3_VERSION = 3
MATCHER_VERSION = 4
DIAGNOSTIC_MATCHER_VERSION = 5
SUPPORTED_MATCHER_VERSIONS = (
    LEGACY_MATCHER_VERSION, FALLBACK_MATCHER_VERSION, MATCHER_V3_VERSION, MATCHER_VERSION,
    DIAGNOSTIC_MATCHER_VERSION,
)


def matcher_diagnostics(analysis: LLMAnalysis, oracle: ProjectOracle,
                        evaluation: Mapping[str, object]) -> list[dict[str, object]]:
    """Build v5 advisory diagnostics using the fixed historical v4 matcher."""
    suggestions = candidate_matches(analysis, oracle, version=MATCHER_VERSION)
    violations = evaluation["violations"]
    global_codes = [row["code"] for row in violations if row["finding_index"] is None]
    checks = [{"name": row["name"], "passed": row["passed"]}
              for row in evaluation["checks"]]
    return [
        {"suggested_issue_ids": row["expected_issue_ids"],
         "violation_codes": [violation["code"] for violation in violations
                             if violation["finding_index"] == index],
         "global_violation_codes": global_codes, "checks": checks}
        for index, row in enumerate(suggestions)
    ]


def _mentions_reference(text: str, reference: str) -> bool:
    # Do not match a prefix/suffix of a longer qualified symbol or path.
    # A sentence-ending dot is allowed, but a dot followed by an identifier is not.
    return bool(reference and re.search(r"(?<![\w./\\-])" + re.escape(reference)
                                        + r"(?![\w/\\-]|\.[\w.])", text))


def _v3_mentions_reference(text: str, reference: str) -> bool:
    """Match an exact endpoint, allowing an ASCII arrow directly after it."""
    return bool(reference and re.search(r"(?<![\w./\\-])" + re.escape(reference)
                                        + r"(?![\w/\\]|\.[\w.]|-(?!>))", text))


def _import_edge(evidence: str, source: str, target: str) -> bool:
    """Recognize only a compact, explicit ``source imports target`` statement."""
    reference = r"(?<![\w./\\-]){}(?![\w/\\-]|\.[\w.])"
    pattern = (reference.format(re.escape(source)) + r"[^\n.!?;]{0,80}\bimports\b"
               + r"[^\n.!?;]{0,80}" + reference.format(re.escape(target)))
    for match in re.finditer(pattern, evidence, re.IGNORECASE):
        if not re.search(r"\b(?:not|no|не)\b[^\n.!?;]{0,30}\bimports\b",
                         match.group(), re.IGNORECASE):
            return True
    return False


def _arrow_import_cycle(evidence: str, source: str, target: str, *, ascii_arrow: bool = False) -> bool:
    """Recognize two exact arrow edges tied to one local ``imports`` marker."""
    reference = r"(?<![\w./\\-]){}(?![\w/\\-]|\.[\w.])"
    source_ref = reference.format(re.escape(source))
    target_ref = reference.format(re.escape(target))
    arrow = r"\s*(?:→|->)\s*" if ascii_arrow else r"\s*→\s*"
    forward = source_ref + arrow + target_ref
    reverse = target_ref + arrow + source_ref
    for section in re.split(r"[;\n]+", evidence):
        if len(section) > 500 or not re.search(r"\bimports\b", section, re.IGNORECASE):
            continue
        if re.search(r"\b(?:not|no|не|без)\b[^;\n]{0,30}\bimports\b",
                     section, re.IGNORECASE):
            continue
        marker = re.search(r"\bimports\b", section, re.IGNORECASE)
        assert marker is not None
        edges = section[marker.end():]
        if re.search(forward, edges) and re.search(reverse, edges):
            return True
    return False


def _live_import_cycle(issue, expected) -> bool:
    """Narrow fallback for the observed two-file live response shape."""
    if (expected.category != "dependency_cycle" or "imports" not in expected.evidence.relations
            or len(expected.locations) != 2 or issue.location is None):
        return False
    locations = tuple(part.strip() for part in issue.location.split(","))
    if len(locations) != 2 or len(set(locations)) != 2 or set(locations) != set(expected.locations):
        return False
    first, second = expected.locations
    return ((_import_edge(issue.evidence, first, second)
             and _import_edge(issue.evidence, second, first))
            or _arrow_import_cycle(issue.evidence, first, second))


def _cycle_intent(issue, expected) -> bool:
    """Require dependency-cycle intent in the headline or opening claim."""
    lead = re.split(r"(?:[.!?]\s+|\n)", issue.description, maxsplit=1)[0]
    english = tuple(re.escape(value) for value in expected.acceptable_meanings)
    intent = re.compile(
        r"(?:" + "|".join(english) +
        r"|циклическ\w*\s+(?:зависимост\w*|импорт\w*)"
        r"|цикл\w*\s+зависимост\w*|взаимн\w*\s+импорт\w*)", re.IGNORECASE)
    negation = re.compile(r"\b(?:not|no|without|нет|не|без|отсутств\w*)\b", re.IGNORECASE)
    for field in (issue.title, lead):
        match = intent.search(field)
        if match is not None and not negation.search(field[max(0, match.start() - 40):match.end() + 20]):
            return True
    return False


def _v3_import_evidence(evidence: str, source: str, target: str) -> bool:
    """Accept a local, exact two-file import claim without prescribing its notation."""
    import_marker = re.compile(r"\bimports?\b", re.IGNORECASE)
    negative = re.compile(r"\b(?:not|no|не|нет|без)\b", re.IGNORECASE)
    one_sided = re.compile(
        r"\b(?:only|sole|single|one[- ]way|unidirectional|только|одно\w*|односторон\w*)\b",
        re.IGNORECASE,
    )
    for section in re.split(r"[;\n]+", evidence):
        if len(section) > 500 or not import_marker.search(section):
            continue
        if not (_v3_mentions_reference(section, source) and _v3_mentions_reference(section, target)):
            continue
        marker = import_marker.search(section)
        assert marker is not None
        vicinity = section[max(0, marker.start() - 40):marker.end() + 40]
        if negative.search(vicinity) or one_sided.search(section):
            continue
        return True
    return False


def _v3_import_cycle(issue, expected) -> bool:
    """Match primary cycle intent and a local, exact two-endpoint import claim."""
    if (expected.category != "dependency_cycle" or "imports" not in expected.evidence.relations
            or len(expected.locations) != 2 or not _cycle_intent(issue, expected)):
        return False
    if issue.location is not None:
        parts = tuple(part.strip() for part in issue.location.split(","))
        if not ((len(parts) == 1 and parts[0] in expected.locations)
                or (len(parts) == 2 and len(set(parts)) == 2
                    and set(parts) == set(expected.locations))):
            return False
    first, second = expected.locations
    return _v3_import_evidence(issue.evidence, first, second)


def _python_import_edge(evidence: str, source: str, target: str) -> bool:
    """Recognize an exact source path followed by its concrete Python import."""
    target_module = target.removesuffix(".py").replace("/", ".")
    package, _, name = target_module.rpartition(".")
    imports = [r"\bimport\s+" + re.escape(target_module) + r"\b"]
    if package:
        imports.append(r"\bfrom\s+" + re.escape(package) + r"\s+import\s+" +
                       re.escape(name) + r"\b")
    source_ref = r"(?<![\w./\\-])" + re.escape(source) + r"(?![\w/\\-]|\.[\w.])"
    for section in re.split(r"[;\n]+", evidence):
        if (len(section) <= 500 and re.search(source_ref, section)
                and any(re.search(pattern, section) for pattern in imports)):
            return True
    return False


def _v4_import_cycle(issue, expected) -> bool:
    """Extend v3 with the live two-statement Python import form."""
    if (expected.category != "dependency_cycle" or "imports" not in expected.evidence.relations
            or len(expected.locations) != 2 or not _cycle_intent(issue, expected)):
        return False
    if issue.location is not None:
        parts = tuple(part.strip() for part in re.split(r"[;,]", issue.location))
        if not ((len(parts) == 1 and parts[0] in expected.locations)
                or (len(parts) == 2 and len(set(parts)) == 2
                    and set(parts) == set(expected.locations))):
            return False
    first, second = expected.locations
    return (_v3_import_evidence(issue.evidence, first, second)
            or (_import_edge(issue.evidence, first, second)
                and _import_edge(issue.evidence, second, first))
            or _arrow_import_cycle(issue.evidence, first, second, ascii_arrow=True)
            or (_python_import_edge(issue.evidence, first, second)
                and _python_import_edge(issue.evidence, second, first)))


def candidate_matches(analysis: LLMAnalysis, oracle: ProjectOracle, *,
                      version: int = MATCHER_VERSION) -> list[dict[str, object]]:
    if version not in SUPPORTED_MATCHER_VERSIONS or version == DIAGNOSTIC_MATCHER_VERSION:
        raise ValueError("unsupported matcher version")
    result: list[dict[str, object]] = []
    for index, issue in enumerate(analysis.issues):
        searchable = (issue.title.casefold(), issue.description.casefold(), issue.evidence.casefold())
        matches = []
        for expected in oracle.expected_findings:
            location_matches = issue.location is not None and issue.location in expected.locations
            meaning_matches = any(
                meaning.casefold() in field for meaning in expected.acceptable_meanings for field in searchable
            )
            evidence = expected.evidence
            references = (*expected.locations, *evidence.nodes, *evidence.metrics, *evidence.source)
            exact_reference = any(_mentions_reference(issue.evidence, ref) for ref in references)
            # Generic relation labels are not references. A contradictory explicit
            # location is never rescued by a mention elsewhere in the finding.
            legacy_match = ((location_matches and (meaning_matches or exact_reference))
                            or (issue.location is None and meaning_matches and exact_reference))
            if ((version in (LEGACY_MATCHER_VERSION, FALLBACK_MATCHER_VERSION) and legacy_match)
                    or (version == FALLBACK_MATCHER_VERSION and _live_import_cycle(issue, expected))
                    or (version == MATCHER_V3_VERSION and expected.category == "dependency_cycle"
                        and _v3_import_cycle(issue, expected))
                    or (version == MATCHER_V3_VERSION and expected.category != "dependency_cycle"
                        and legacy_match)
                    or (version == MATCHER_VERSION and expected.category == "dependency_cycle"
                        and _v4_import_cycle(issue, expected))
                    or (version == MATCHER_VERSION and expected.category != "dependency_cycle"
                        and legacy_match)):
                matches.append(expected.id)
        result.append({"finding_index": index, "expected_issue_ids": matches})
    return result
