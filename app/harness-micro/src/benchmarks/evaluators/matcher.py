"""Conservative candidate generation without verdict assignment."""

import re

from response_models.models import LLMAnalysis

from benchmarks.project import ProjectOracle


def _mentions_reference(text: str, reference: str) -> bool:
    # Do not match a prefix/suffix of a longer qualified symbol or path.
    # A sentence-ending dot is allowed, but a dot followed by an identifier is not.
    return bool(reference and re.search(r"(?<![\w./\\-])" + re.escape(reference)
                                        + r"(?![\w/\\-]|\.[\w.])", text))


def candidate_matches(analysis: LLMAnalysis, oracle: ProjectOracle) -> list[dict[str, object]]:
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
                    or (issue.location is None and meaning_matches and exact_reference)):
                matches.append(expected.id)
        result.append({"finding_index": index, "expected_issue_ids": matches})
    return result
