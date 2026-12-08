"""Conservative candidate generation without verdict assignment."""

import re

from response_models.models import LLMAnalysis

from benchmarks.project import ProjectOracle


LEGACY_MATCHER_VERSION = 1
MATCHER_VERSION = 2


def _mentions_reference(text: str, reference: str) -> bool:
    # Do not match a prefix/suffix of a longer qualified symbol or path.
    # A sentence-ending dot is allowed, but a dot followed by an identifier is not.
    return bool(reference and re.search(r"(?<![\w./\\-])" + re.escape(reference)
                                        + r"(?![\w/\\-]|\.[\w.])", text))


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


def _arrow_import_cycle(evidence: str, source: str, target: str) -> bool:
    """Recognize two exact arrow edges tied to one local ``imports`` marker."""
    reference = r"(?<![\w./\\-]){}(?![\w/\\-]|\.[\w.])"
    source_ref = reference.format(re.escape(source))
    target_ref = reference.format(re.escape(target))
    forward = source_ref + r"\s*→\s*" + target_ref
    reverse = target_ref + r"\s*→\s*" + source_ref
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


def candidate_matches(analysis: LLMAnalysis, oracle: ProjectOracle, *,
                      version: int = MATCHER_VERSION) -> list[dict[str, object]]:
    if version not in (LEGACY_MATCHER_VERSION, MATCHER_VERSION):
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
            if ((location_matches and (meaning_matches or exact_reference))
                    or (issue.location is None and meaning_matches and exact_reference)
                    or (version == MATCHER_VERSION and _live_import_cycle(issue, expected))):
                matches.append(expected.id)
        result.append({"finding_index": index, "expected_issue_ids": matches})
    return result
