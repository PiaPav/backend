import asyncio
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from artifact_storage import ArtifactConflict, InvalidArtifact
from harness_service import s3_adapters
from harness_service.harness_handler import (
    DeliveryContext, DeliveryDecision, HarnessHandler, InvalidEventError, to_harness_event,
)
from harness_service.harness_runner import HarnessResult
from harness_service.local_adapters import InMemoryIdempotencyStore
from harness_service.s3_adapters import S3InputMaterializer, S3ResultStore


GRAPH_FINGERPRINT = "a" * 64
PROJECT_FINGERPRINT = "b" * 64
RESULT = '{"status":"ok"}'


class Store:
    def __init__(self):
        self.content = {}
        self.downloads = []
        self.uploads = []
        self.recoveries = []

    def validate_uri(self, uri, tenant_id, kind):
        if not uri.startswith(f"s3://artifacts/analysis/{tenant_id}/{kind}/"):
            raise InvalidArtifact("URI is outside artifact scope")

    def fetch(self, descriptor, destination):
        self.downloads.append(descriptor.uri)
        destination.write_bytes(self.content[descriptor.uri])

    def key(self, tenant_id, kind, name):
        return f"analysis/{tenant_id}/{kind}/{name}"

    def put(self, path, key, *, content_type):
        assert content_type == "application/json"
        uri = f"s3://artifacts/{key}"
        content = path.read_bytes()
        if uri in self.content:
            if self.content[uri] != content:
                raise ArtifactConflict("Published object has different content")
        else:
            self.content[uri] = content
            self.uploads.append(uri)
        return SimpleNamespace(uri=uri, sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))

    def fetch_published(self, key, destination):
        uri = f"s3://artifacts/{key}"
        self.recoveries.append(uri)
        content = self.content[uri]
        destination.write_bytes(content)
        return SimpleNamespace(uri=uri, sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))

    def artifact(self, name, content, **fields):
        uri = f"s3://artifacts/analysis/tenant-1/{name}"
        if not isinstance(content, bytes):
            content = json.dumps(content).encode("utf-8")
        self.content[uri] = content
        return dict(uri=uri, sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content),
                    schema_version=1, **fields)


def metrics_event(store):
    raw = io.BytesIO()
    with ZipFile(raw, "w") as archive:
        archive.writestr("main.py", "x = 1\n")
    return {
        "event_id": "metrics-1", "event_type": "metrics.ready.v2", "schema_version": 2,
        "occurred_at": "2026-11-20T12:00:00Z", "correlation_id": "analysis-1", "causation_id": "graph-1",
        "tenant_id": "tenant-1", "producer": {"service": "metrics-service", "version": "1"},
        "payload": {
            "source": store.artifact("sources/source.zip", raw.getvalue(), commit_sha="a" * 40),
            "graph": store.artifact("graphs/graph.json", {
                "parser_semantics_version": 7, "project": {"fingerprint": GRAPH_FINGERPRINT},
            }, parser_semantics_version=7, graph_fingerprint=GRAPH_FINGERPRINT),
            "metrics": store.artifact("metrics/metrics.json", {
                "metrics_semantics_version": 4, "input": {"graph_fingerprint": GRAPH_FINGERPRINT},
            }, metrics_semantics_version=4, graph_fingerprint=GRAPH_FINGERPRINT),
            "source_index": store.artifact("source-index/index.json", {
                "schema_version": 1,
                "project": {"root": ".", "fingerprint": PROJECT_FINGERPRINT, "file_count": 0},
            }, project_fingerprint=PROJECT_FINGERPRINT),
        },
    }


class Runner:
    def __init__(self, content=RESULT):
        self.index_paths = []
        self.content = content

    async def execute(self, request):
        self.index_paths.append(request.source_index_path)
        document = json.loads(request.source_index_path.read_text())
        assert (Path(document["project"]["root"]) / "main.py").read_text() == "x = 1\n"
        assert request.graph_profiles["aggregate.overview"].is_file()
        assert request.metrics_profiles["metrics.overview"].is_file()
        return HarnessResult(self.content, unique_id=7)


class Publisher:
    def __init__(self, *, fail_first=False):
        self.fail_first = fail_first
        self.events = []

    async def publish(self, event):
        if self.fail_first:
            self.fail_first = False
            raise OSError("Broker unavailable")
        self.events.append(event)


def build_handler(store, runner, publisher):
    return HarnessHandler(
        runner=runner, materializer=S3InputMaterializer(store), result_store=S3ResultStore(store),
        idempotency=InMemoryIdempotencyStore(), publisher=publisher,
    )


def test_s3_inputs_survive_runner_and_saved_result_is_republished(monkeypatch):
    monkeypatch.setattr(s3_adapters, "materialize_graph_profile", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(s3_adapters, "materialize_metrics_profile", lambda *_args, **_kwargs: {})
    store = Store()
    runner = Runner()
    publisher = Publisher(fail_first=True)
    handler = build_handler(store, runner, publisher)
    incoming = metrics_event(store)
    event = to_harness_event(incoming)
    assert incoming["schema_version"] == 2
    assert event["payload"]["source"] == incoming["payload"]["source"]
    context = DeliveryContext("tenant-1")

    async def run():
        assert await handler.handle(event, context) is DeliveryDecision.RETRY
        assert await handler.handle(event, context) is DeliveryDecision.ACK

    asyncio.run(run())

    assert len(runner.index_paths) == 1
    assert not runner.index_paths[0].exists()
    assert len(store.downloads) == 4
    (result_uri,) = store.uploads
    (completed,) = publisher.events
    assert completed["event_type"] == "harness.completed.v1"
    assert completed["payload"] == {"unique_id": 7, "result": {
        "uri": result_uri, "sha256": hashlib.sha256(RESULT.encode()).hexdigest(),
        "size_bytes": len(RESULT), "schema_version": 1,
    }}


def test_s3_result_survives_restart_with_different_generated_content(monkeypatch):
    monkeypatch.setattr(s3_adapters, "materialize_graph_profile", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(s3_adapters, "materialize_metrics_profile", lambda *_args, **_kwargs: {})
    store = Store()
    event = to_harness_event(metrics_event(store))
    context = DeliveryContext("tenant-1")
    original = build_handler(store, Runner(), Publisher(fail_first=True))
    assert asyncio.run(original.handle(event, context)) is DeliveryDecision.RETRY

    runner = Runner('{"status":"different"}')
    publisher = Publisher()
    restarted = build_handler(store, runner, publisher)
    assert asyncio.run(restarted.handle(event, context)) is DeliveryDecision.ACK

    assert len(runner.index_paths) == 1
    (result_uri,) = store.uploads
    assert store.recoveries == [result_uri]
    assert store.content[result_uri].decode() == RESULT
    (completed,) = publisher.events
    assert completed["payload"]["result"] == {
        "uri": result_uri, "sha256": hashlib.sha256(RESULT.encode()).hexdigest(),
        "size_bytes": len(RESULT), "schema_version": 1,
    }


def test_harness_rejects_foreign_artifact_before_downloading():
    store = Store()
    runner = Runner()
    publisher = Publisher()
    incoming = metrics_event(store)
    incoming["payload"]["metrics"]["uri"] = "s3://artifacts/analysis/other-tenant/metrics/metrics.json"

    handler = build_handler(store, runner, publisher)
    decision = asyncio.run(handler.handle(to_harness_event(incoming), DeliveryContext("tenant-1")))

    assert decision is DeliveryDecision.REJECT
    assert not store.downloads
    assert not runner.index_paths
    assert not publisher.events


def test_metrics_event_requires_source_index():
    event = metrics_event(Store())
    del event["payload"]["source_index"]
    with pytest.raises(InvalidEventError):
        to_harness_event(event)
