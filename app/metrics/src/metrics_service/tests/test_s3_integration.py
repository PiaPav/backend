import io
import json

import graph_dto
import parser

from artifact_storage import S3Store, SourceDescriptor
from metrics_service.adapters.runtime import RecordingEventPublisher
from metrics_service.application.models import DeliveryContext, DeliveryDecision
from metrics_service.composition import build_s3_application
from metrics_service.contracts import EventEnvelope, GraphDescriptor, Producer, SourceIndexDescriptor, to_mapping
from metrics_service.contracts.commands import GraphReadyV2


class MemoryS3Client:
    def __init__(self):
        self.objects = {}
        self.read_keys = []

    def put_object(self, *, Key, Body, IfNoneMatch, **kwargs):
        assert IfNoneMatch == "*" and Key not in self.objects
        self.objects[Key] = Body.read()

    def get_object(self, *, Key, **kwargs):
        self.read_keys.append(Key)
        raw = self.objects[Key]
        return {"Body": io.BytesIO(raw), "ContentLength": len(raw)}


def test_s3_metrics_requires_index_and_preserves_input_descriptors(tmp_path):
    client = MemoryS3Client()
    store = S3Store(client, "analysis")
    project = tmp_path / "source"
    project.mkdir()
    (project / "sample.py").write_text("def square(value):\n    return value * value\n", encoding="utf-8")
    graph_path = parser.parse_project(project, tmp_path / "graph.json")
    fingerprint = graph_dto.graph_fingerprint(json.loads(graph_path.read_bytes()))
    graph_key = store.key("tenant", "graphs", "graph.json")
    uploaded = store.put(graph_path, graph_key, content_type="application/json")
    graph = GraphDescriptor(uploaded.uri, uploaded.sha256, uploaded.size_bytes, 1, 7, fingerprint)
    source = SourceDescriptor("s3://analysis/analysis/tenant/sources/snapshot.zip", "0" * 64, 0, 1, "a" * 40)
    index = SourceIndexDescriptor("s3://analysis/analysis/tenant/source-index/index.json", "0" * 64, 0, 1, "1" * 64)
    wire = to_mapping(EventEnvelope(
        "graph-input", "graph.ready.v2", 2, "2026-01-02T03:04:05Z",
        "correlation", "parser-input", "tenant", Producer("parser-service", "2"),
        GraphReadyV2(source, graph, index),
    ))
    staging = tmp_path / "stage"
    staging.mkdir()
    publisher = RecordingEventPublisher()
    handler = build_s3_application(
        store=store, tenant_id="tenant", staging_root=staging,
        idempotency_database=tmp_path / "metrics.sqlite", publisher=publisher,
    )
    context = DeliveryContext("tenant")

    incomplete = {**wire, "payload": {"source": source.to_mapping(), "graph": graph.to_mapping()}}
    assert handler(incomplete, context) is DeliveryDecision.REJECT
    assert client.read_keys == []
    assert handler(wire, context) is DeliveryDecision.ACK
    assert client.read_keys == [graph_key]
    assert not any(staging.iterdir())
    event, = publisher.events
    assert event.event_type == "metrics.ready.v2"
    assert event.schema_version == 2
    assert (event.payload.source, event.payload.graph, event.payload.source_index) == (source, graph, index)
    raw_metrics = client.objects[event.payload.metrics.uri.removeprefix("s3://analysis/")]
    assert json.loads(raw_metrics)["input"]["graph_fingerprint"] == fingerprint
