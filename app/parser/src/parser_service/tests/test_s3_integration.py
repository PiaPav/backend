import io
import json
from zipfile import ZipFile

from botocore.exceptions import ClientError

from artifact_storage import S3Store, SourceDescriptor
from parser_service.adapters.runtime import RecordingEventPublisher
from parser_service.application.models import DeliveryContext, DeliveryDecision
from parser_service.composition import build_s3_application
from parser_service.contracts import EventEnvelope, Producer, RequestedGraph, to_mapping
from parser_service.contracts.commands import ParserStartV2


class MemoryS3Client:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Key, Body, IfNoneMatch, **kwargs):
        assert IfNoneMatch == "*"
        if Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body.read()

    def get_object(self, *, Key, **kwargs):
        raw = self.objects[Key]
        return {"Body": io.BytesIO(raw), "ContentLength": len(raw)}


def test_s3_parser_publishes_stable_source_index_after_reprocessing(tmp_path):
    client = MemoryS3Client()
    store = S3Store(client, "analysis")
    snapshot = tmp_path / "snapshot.zip"
    with ZipFile(snapshot, "w") as archive:
        archive.writestr("sample.py", "def answer():\n    return 42\n")
    key = store.key("tenant", "sources", "snapshot.zip")
    uploaded = store.put(snapshot, key, content_type="application/zip")
    source = SourceDescriptor(uploaded.uri, uploaded.sha256, uploaded.size_bytes, 1, "a" * 40)
    wire = to_mapping(EventEnvelope(
        "parser-input", "parser.start.v2", 2, "2026-01-02T03:04:05Z",
        "correlation", "request", "tenant", Producer("gateway", "2"),
        ParserStartV2(source, RequestedGraph(1, 7)),
    ))

    outputs = []
    for run in ("first", "second"):
        staging = tmp_path / run
        staging.mkdir()
        publisher = RecordingEventPublisher()
        handler = build_s3_application(
            store=store, tenant_id="tenant", staging_root=staging,
            idempotency_database=tmp_path / f"{run}.sqlite", publisher=publisher,
        )
        assert handler(wire, DeliveryContext("tenant")) is DeliveryDecision.ACK
        assert handler(wire, DeliveryContext("tenant")) is DeliveryDecision.ACK
        assert not any(staging.iterdir())
        event, = publisher.events
        assert event.event_type == "graph.ready.v2"
        assert event.schema_version == 2
        assert event.payload.source == source
        outputs.append(event.payload)

    assert outputs[0] == outputs[1]
    assert len(client.objects) == 3
    index = json.loads(client.objects[outputs[0].source_index.uri.removeprefix("s3://analysis/")])
    assert index["project"]["root"] == "."
    assert index["files"]["sample.py"]["functions"]["answer"]
