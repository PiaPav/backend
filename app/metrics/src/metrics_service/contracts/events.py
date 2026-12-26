"""Metrics output event payloads."""

from __future__ import annotations

from dataclasses import dataclass

from artifact_storage import SourceDescriptor, StoredObject
from .commands import GraphDescriptor, SourceIndexDescriptor
from .envelope import require_bool, require_hash, require_int, require_keys, require_literal_int, require_mapping, require_string


@dataclass(frozen=True)
class GraphReference:
    uri: str
    graph_fingerprint: str

    def __post_init__(self) -> None:
        require_string(self.uri, "graph.uri")
        require_hash(self.graph_fingerprint, "graph.graph_fingerprint")

    @classmethod
    def from_mapping(cls, value: object) -> GraphReference:
        mapping = require_mapping(value, "graph")
        require_keys(mapping, {"uri", "graph_fingerprint"}, "graph")
        return cls(require_string(mapping["uri"], "graph.uri"), require_hash(mapping["graph_fingerprint"], "graph.graph_fingerprint"))

    def to_mapping(self) -> dict[str, object]:
        return {"uri": self.uri, "graph_fingerprint": self.graph_fingerprint}


@dataclass(frozen=True)
class MetricsDescriptor:
    uri: str
    sha256: str
    size_bytes: int
    schema_version: int
    metrics_semantics_version: int
    graph_fingerprint: str

    def __post_init__(self) -> None:
        require_string(self.uri, "metrics.uri")
        require_hash(self.sha256, "metrics.sha256")
        if require_int(self.size_bytes, "metrics.size_bytes") < 0:
            raise ValueError("metrics.size_bytes must be nonnegative")
        require_literal_int(self.schema_version, 1, "metrics.schema_version")
        require_literal_int(self.metrics_semantics_version, 4, "metrics.metrics_semantics_version")
        require_hash(self.graph_fingerprint, "metrics.graph_fingerprint")

    @classmethod
    def from_mapping(cls, value: object) -> MetricsDescriptor:
        mapping = require_mapping(value, "metrics")
        require_keys(mapping, {"uri", "sha256", "size_bytes", "schema_version",
                               "metrics_semantics_version", "graph_fingerprint"}, "metrics")
        return cls(**mapping)

    def to_mapping(self) -> dict[str, object]:
        return {
            "uri": self.uri, "sha256": self.sha256, "size_bytes": self.size_bytes,
            "schema_version": self.schema_version, "metrics_semantics_version": self.metrics_semantics_version,
            "graph_fingerprint": self.graph_fingerprint,
        }


@dataclass(frozen=True)
class MetricsReady:
    source_uri: str
    graph: GraphDescriptor
    metrics: MetricsDescriptor
    source_index: SourceIndexDescriptor | None = None

    def __post_init__(self) -> None:
        require_string(self.source_uri, "source_uri")
        if type(self.graph) is not GraphDescriptor:
            raise TypeError("graph must be a GraphDescriptor")
        if type(self.metrics) is not MetricsDescriptor:
            raise TypeError("metrics must be a MetricsDescriptor")
        if self.source_index is not None and type(self.source_index) is not SourceIndexDescriptor:
            raise TypeError("source_index must be a SourceIndexDescriptor")
        if self.graph.graph_fingerprint != self.metrics.graph_fingerprint:
            raise ValueError("Graph fingerprints differ")

    @classmethod
    def from_mapping(cls, value: object) -> MetricsReady:
        mapping = require_mapping(value, "payload")
        expected = {"source_uri", "graph", "metrics"} | ({"source_index"} if "source_index" in mapping else set())
        require_keys(mapping, expected, "payload")
        source_index = SourceIndexDescriptor.from_mapping(mapping["source_index"]) if "source_index" in mapping else None
        return cls(mapping["source_uri"], GraphDescriptor.from_mapping(mapping["graph"]),
                   MetricsDescriptor.from_mapping(mapping["metrics"]), source_index)

    def to_mapping(self) -> dict[str, object]:
        result = {"source_uri": self.source_uri, "graph": self.graph.to_mapping(), "metrics": self.metrics.to_mapping()}
        if self.source_index is not None:
            result["source_index"] = self.source_index.to_mapping()
        return result

@dataclass(frozen=True)
class MetricsReadyV2:
    source: SourceDescriptor
    graph: GraphDescriptor
    metrics: MetricsDescriptor
    source_index: SourceIndexDescriptor

    def __post_init__(self) -> None:
        if self.graph.graph_fingerprint != self.metrics.graph_fingerprint:
            raise ValueError("Graph fingerprints differ")
        for descriptor in (self.graph, self.metrics, self.source_index):
            StoredObject(descriptor.uri, descriptor.sha256, descriptor.size_bytes)

    @classmethod
    def from_mapping(cls, value: object) -> "MetricsReadyV2":
        mapping = require_mapping(value, "payload")
        require_keys(mapping, {"source", "graph", "metrics", "source_index"}, "payload")
        return cls(
            SourceDescriptor.from_mapping(mapping["source"]),
            GraphDescriptor.from_mapping(mapping["graph"]),
            MetricsDescriptor.from_mapping(mapping["metrics"]),
            SourceIndexDescriptor.from_mapping(mapping["source_index"]),
        )

    def to_mapping(self) -> dict[str, object]:
        return {
            "source": self.source.to_mapping(),
            "graph": self.graph.to_mapping(),
            "metrics": self.metrics.to_mapping(),
            "source_index": self.source_index.to_mapping(),
        }


@dataclass(frozen=True)
class Failure:
    stage: str
    failed_event_id: str
    error_code: str
    message: str
    retryable: bool

    def __post_init__(self) -> None:
        if require_string(self.stage, "stage") != "metrics":
            raise ValueError("metrics failure stage must be metrics")
        require_string(self.failed_event_id, "failed_event_id")
        require_string(self.error_code, "error_code")
        message = require_string(self.message, "message")
        if any(ord(character) < 32 for character in message):
            raise ValueError("message must not contain control characters")
        require_bool(self.retryable, "retryable")

    @classmethod
    def from_mapping(cls, value: object) -> Failure:
        mapping = require_mapping(value, "payload")
        require_keys(mapping, {"stage", "failed_event_id", "error_code", "message", "retryable"}, "payload")
        message = require_string(mapping["message"], "message")
        if any(ord(character) < 32 for character in message):
            raise ValueError("message must not contain control characters")
        return cls(require_string(mapping["stage"], "stage"), require_string(mapping["failed_event_id"], "failed_event_id"), require_string(mapping["error_code"], "error_code"), message, require_bool(mapping["retryable"], "retryable"))

    def to_mapping(self) -> dict[str, object]:
        return {"stage": self.stage, "failed_event_id": self.failed_event_id, "error_code": self.error_code, "message": self.message, "retryable": self.retryable}
