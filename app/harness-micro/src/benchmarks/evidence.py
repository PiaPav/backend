"""Bounded, retrospective evidence extracted from verified producer exports.

This module deliberately returns copied JSON values rather than paths or handles to
producer artifacts.  Consequently an evidence bundle cannot be used as an analyzer
access channel after it has been loaded.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from benchmarks.artifacts import (_bundle_entry, ArtifactDescriptor, ProducerArtifactBundle,
                                  load_artifact_bundle)
from benchmarks.project import ExpectedFinding, ProjectOracle, load_project


_MAX_ROWS = 32
_MAX_STRING = 512
_GRAPH_FIELDS = {"id", "kind", "source_id", "target_id", "exact_occurrence_count", "caller_id",
                 "candidate_ids", "expression", "location", "resolution", "target_id"}
_METRIC_FIELDS = {"node", "class", "cbo", "rfc", "wmc", "lcom", "dit", "noc", "lines",
                  "cyclomatic", "cognitive", "maximum_nesting", "control_nesting"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_file(descriptor: ArtifactDescriptor, context: str) -> dict[str, Any]:
    data = descriptor.path.read_bytes()
    if len(data) != descriptor.size_bytes or _sha(data) != descriptor.sha256:
        raise ValueError(f"{context} changed after manifest validation")
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid JSON in {context}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"{context} must contain a JSON object")
    return value


def _safe_value(value: Any, *, depth: int = 0) -> Any:
    """Copy a small JSON value, rejecting pointer-shaped or unbounded content."""
    if depth > 3:
        raise ValueError("evidence value nesting is too deep")
    if value is None or type(value) in (bool, int, float):
        return value
    if isinstance(value, str):
        if len(value) > _MAX_STRING or any(ord(char) < 32 for char in value):
            raise ValueError("unsafe evidence string")
        return value
    if isinstance(value, list):
        if len(value) > _MAX_ROWS:
            raise ValueError("evidence list exceeds the row limit")
        return [_safe_value(item, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        if len(value) > 16 or not all(isinstance(key, str) and key in {"path", "line", "column"}
                                      for key in value):
            raise ValueError("evidence contains a non-allowlisted object")
        return {key: _safe_value(item, depth=depth + 1) for key, item in sorted(value.items())}
    raise ValueError("evidence contains a non-JSON value")


def _row(row: Any, fields: set[str]) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise ValueError("evidence row must be an object")
    return {key: _safe_value(row[key]) for key in sorted(fields.intersection(row))}


def _profile(raw: dict[str, Any], profile_id: str, graph_fingerprint: str, *, metrics: bool) -> dict[str, Any]:
    if profile_id == "metrics.full":
        if (raw.get("schema_version") != 1 or raw.get("metrics_semantics_version") != 4 or
                not isinstance(raw.get("metrics"), dict) or not isinstance(raw.get("input"), dict) or
                raw["input"].get("graph_schema_version") != 1 or
                raw["input"].get("graph_fingerprint") != graph_fingerprint):
            raise ValueError("invalid metrics.full identity or graph fingerprint")
        return raw["metrics"]
    expected_kind = "metrics_view" if metrics else "graph_view"
    source = raw.get("source")
    profile = raw.get("profile")
    if (raw.get("artifact_kind") != expected_kind or not isinstance(profile, dict) or
            profile.get("id") != profile_id or profile.get("version") != 1 or
            not isinstance(source, dict) or source.get("graph_schema_version") != 1 or
            source.get("graph_fingerprint") != graph_fingerprint or
            (metrics and source.get("metrics_schema_version") != 1) or
            (metrics and source.get("metrics_semantics_version") != 4) or
            (not metrics and source.get("parser_semantics_version") != 7) or
            not isinstance(raw.get("payload"), dict)):
        raise ValueError(f"invalid {profile_id} identity, schema metadata, or graph fingerprint")
    return raw["payload"]


def _source_binding(bundle: ProducerArtifactBundle, oracle: ProjectOracle) -> tuple[dict[str, Any], str]:
    oracle_root = oracle.project_dir / "project"
    exported: dict[str, bytes] = {}
    for path in sorted(bundle.source_root.rglob("*")):
        if path.is_file():
            exported[path.relative_to(bundle.source_root).as_posix()] = path.read_bytes()
    expected = {path.relative_to(oracle_root).as_posix(): path.read_bytes()
                for path in sorted(oracle_root.rglob("*")) if path.is_file()}
    if exported != expected:
        raise ValueError("producer source snapshot is not byte-for-byte equal to the oracle project")
    digest = hashlib.sha256()
    files = []
    for name, content in sorted(expected.items()):
        digest.update(len(name.encode()).to_bytes(8, "big") + name.encode())
        digest.update(len(content).to_bytes(8, "big") + content)
        files.append({"path": name, "sha256": _sha(content), "size_bytes": len(content)})
    return {"status": "verified", "files": files}, digest.hexdigest()


@dataclass(frozen=True, slots=True)
class EvidenceBundle:
    """A verified export reduced to bounded, category-specific evidence."""

    binding: dict[str, Any]
    _bundle: ProducerArtifactBundle

    def _missing(self, reason: str) -> dict[str, str]:
        return {"status": "unavailable", "reason": reason}

    def full_source(self, maximum_bytes: int) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return verified UTF-8 snapshot text plus compact persistence metadata."""
        files = self.binding["source"]["files"]
        total = sum(row["size_bytes"] for row in files)
        if total > maximum_bytes:
            raise ValueError("full project source exceeds the byte limit")
        payload = []
        for row in files:
            path = _bundle_entry(self._bundle.source_root, row["path"], "bound source file")
            with path.open("rb") as source:
                data = source.read(row["size_bytes"] + 1)
            if len(data) != row["size_bytes"] or _sha(data) != row["sha256"]:
                raise ValueError("producer source snapshot changed after manifest validation")
            try:
                text = data.decode("utf-8")
            except UnicodeError as error:
                raise ValueError("full project source must be UTF-8") from error
            payload.append({"path": row["path"], "start_line": 1, "text": text})
        metadata = {"mode": "full", "file_count": len(files), "size_bytes": total,
                    "source_snapshot_sha256": self.binding["source_snapshot_sha256"]}
        return {"status": "available", **metadata, "files": payload}, metadata

    def _dependency(self, card: ExpectedFinding) -> dict[str, Any]:
        descriptor = self._bundle.graph_artifacts.get("dependency.files")
        if descriptor is None:
            return self._missing("profile_unavailable")
        payload = _profile(_json_file(descriptor, "dependency.files"), "dependency.files",
                           self._bundle.graph_fingerprint, metrics=False)
        locations = set(card.locations)
        edges = [edge for edge in payload.get("edges", []) if isinstance(edge, dict) and
                 edge.get("kind") == "imports" and
                 str(edge.get("source_id", "")).removeprefix("file:") in locations and
                 str(edge.get("target_id", "")).removeprefix("file:") in locations]
        if card.category == "dependency_cycle":
            directions = {(edge.get("source_id"), edge.get("target_id")) for edge in edges}
            edges = [edge for edge in edges if (edge.get("target_id"), edge.get("source_id")) in directions]
            if len({(edge.get("source_id"), edge.get("target_id")) for edge in edges}) < 2:
                return self._missing("evidence_not_found")
        if len(edges) > _MAX_ROWS:
            return self._missing("evidence_overflow")
        if not edges:
            return self._missing("evidence_not_found")
        rows = [_row(edge, _GRAPH_FIELDS) for edge in sorted(edges, key=lambda item: str(item.get("id")))[:_MAX_ROWS]]
        return {"status": "available", "profile": "dependency.files", "rows": rows}

    def _calls(self, card: ExpectedFinding) -> dict[str, Any]:
        descriptor = self._bundle.graph_artifacts.get("calls.detailed")
        if descriptor is None:
            return self._missing("profile_unavailable")
        payload = _profile(_json_file(descriptor, "calls.detailed"), "calls.detailed",
                           self._bundle.graph_fingerprint, metrics=False)
        rows = [item for item in payload.get("callsites", []) if isinstance(item, dict) and
                item.get("resolution") != "exact" and isinstance(item.get("location"), dict) and
                item["location"].get("path") in set(card.locations)]
        if len(rows) > _MAX_ROWS:
            return self._missing("evidence_overflow")
        if not rows:
            return self._missing("evidence_not_found")
        return {"status": "available", "profile": "calls.detailed",
                "rows": [_row(item, _GRAPH_FIELDS) for item in sorted(rows, key=lambda item: str(item.get("id")))[:_MAX_ROWS]]}

    def _quality(self, card: ExpectedFinding) -> dict[str, Any]:
        descriptor = self._bundle.metrics_artifacts.get("metrics.full")
        if descriptor is None:
            return self._missing("profile_unavailable")
        metrics = _profile(_json_file(descriptor, "metrics.full"), "metrics.full",
                           self._bundle.graph_fingerprint, metrics=True)
        quality = metrics.get("code_quality", {})
        candidates = quality.get("high_complexity_callables", []) if isinstance(quality, dict) else []
        if not candidates and isinstance(quality, dict):
            candidates = quality.get("largest_callables", [])
        rows = [item for item in candidates if isinstance(item, dict) and any(
            location in str(item.get("node", "")) for location in card.locations)]
        if len(rows) > _MAX_ROWS:
            return self._missing("evidence_overflow")
        if not rows:
            return self._missing("evidence_not_found")
        return {"status": "available", "profile": "metrics.full",
                "rows": [_row(item, _METRIC_FIELDS) for item in rows[:_MAX_ROWS]]}

    def _objects(self, card: ExpectedFinding) -> dict[str, Any]:
        descriptor = self._bundle.metrics_artifacts.get("metrics.objects")
        if descriptor is None:
            return self._missing("profile_unavailable")
        payload = _profile(_json_file(descriptor, "metrics.objects"), "metrics.objects",
                           self._bundle.graph_fingerprint, metrics=True)
        classes = payload.get("metrics", {}).get("object_oriented", {}).get("classes", [])
        names = {node.rsplit(".", 1)[-1] for node in card.evidence.nodes}
        # Source evidence is oracle-owned and often names the class while graph
        # evidence is intentionally absent for this source-first benchmark.
        names.update(token for statement in card.evidence.source
                     for token in re.findall(r"\b[A-Z][A-Za-z0-9_]{0,127}\b", statement))
        rows = [item for item in classes if isinstance(item, dict) and
                (not names or str(item.get("class", "")).rsplit(".", 1)[-1] in names)]
        if len(rows) > _MAX_ROWS:
            return self._missing("evidence_overflow")
        if not rows:
            return self._missing("evidence_not_found")
        return {"status": "available", "profile": "metrics.objects",
                "rows": [_row(item, _METRIC_FIELDS) for item in rows[:_MAX_ROWS]]}

    def select(self, cards: Sequence[ExpectedFinding]) -> dict[str, Any]:
        """Return exactly graph and metrics evidence for the requested oracle cards."""
        if len(cards) > _MAX_ROWS:
            raise ValueError("evidence selection exceeds the finding limit")
        graph_rows = []
        metric_rows = []
        for card in cards:
            if card.category in ("dependency_cycle", "layer_violation"):
                graph_rows.append({"finding_id": card.id, **self._dependency(card)})
            elif card.category == "coupled_class":
                graph_rows.append({"finding_id": card.id, **self._calls(card)})
                metric_rows.append({"finding_id": card.id, **self._objects(card)})
            elif card.category == "complex_function":
                metric_rows.append({"finding_id": card.id, **self._quality(card)})
            else:
                graph_rows.append({"finding_id": card.id, **self._missing("category_not_supported")})
                metric_rows.append({"finding_id": card.id, **self._missing("category_not_supported")})
        return {"graph": {"schema_version": 1, "findings": graph_rows[:_MAX_ROWS]},
                "metrics": {"schema_version": 1, "findings": metric_rows[:_MAX_ROWS]}}

    def select_for_judging(self, cards: Sequence[ExpectedFinding]) -> dict[str, Any]:
        """Return graph/metrics in the saved-judging evidence envelope format."""
        selected = self.select(cards)
        result = {}
        for kind in ("graph", "metrics"):
            payload = selected[kind]
            rows = payload["findings"]
            available = any(row.get("status") == "available" for row in rows)
            reason = "evidence_not_found"
            if rows and not available:
                reasons = {row.get("reason") for row in rows}
                reason = reasons.pop() if len(reasons) == 1 else "evidence_not_found"
            result[kind] = {"status": "available" if available else "missing",
                            **({} if available else {"reason": reason}),
                            "schema_version": payload["schema_version"], "findings": rows}
        return result


def load_evidence_bundle(manifest_path: Path, oracle: ProjectOracle) -> EvidenceBundle:
    """Verify a producer export and bind it to the exact oracle source snapshot."""
    if not isinstance(oracle, ProjectOracle):
        raise TypeError("oracle must be a ProjectOracle")
    current_oracle = load_project(oracle.project_dir)
    if (current_oracle.project_sha256 != oracle.project_sha256 or current_oracle.project_id != oracle.project_id or
            current_oracle.project_version != oracle.project_version):
        raise ValueError("oracle metadata or source changed after it was loaded")
    manifest_path = Path(manifest_path)
    manifest_bytes = manifest_path.read_bytes()
    bundle = load_artifact_bundle(manifest_path)
    source, source_digest = _source_binding(bundle, oracle)
    if manifest_path.read_bytes() != manifest_bytes:
        raise ValueError("manifest changed while evidence was loaded")
    binding = {
        "schema_version": 1,
        "project": {"id": oracle.project_id, "version": oracle.project_version,
                    "oracle_sha256": oracle.project_sha256},
        "source": source,
        "source_snapshot_sha256": source_digest,
        "provenance": {"manifest_sha256": _sha(manifest_bytes),
                       "project_fingerprint": bundle.project_fingerprint,
                       "graph_fingerprint": bundle.graph_fingerprint,
                       "profiles": {
                           "graph": {key: value.sha256 for key, value in sorted(bundle.graph_artifacts.items())},
                           "metrics": {key: value.sha256 for key, value in sorted(bundle.metrics_artifacts.items())},
                       }},
    }
    return EvidenceBundle(binding, bundle)


__all__ = ["EvidenceBundle", "load_evidence_bundle"]
