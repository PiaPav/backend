"""S3 adapters for harness inputs and analysis results."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from artifact_storage import ArtifactConflict, S3Store, SourceDescriptor, unpack_snapshot
from tools_engine.models.source_index_model import SourceIndex
from views import materialize_graph_profile, materialize_metrics_profile

from .harness_handler import (
    ArtifactDescriptor,
    GraphProfilesDescriptor,
    MaterializedInputs,
    MetricsProfilesDescriptor,
    RejectedInputError,
    SourceIndexDescriptor,
)


def _read_json(path: Path) -> dict:
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict):
        raise ValueError("Expected a JSON object")
    return document


def _save_json(path: Path, document: dict) -> Path:
    path.write_text(json.dumps(document, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    return path


class S3InputMaterializer:
    def __init__(self, store: S3Store) -> None:
        self._store = store

    @asynccontextmanager
    async def materialize_snapshot(
        self, *, tenant_id: str, source: SourceDescriptor, graph_profiles: GraphProfilesDescriptor,
        metrics_profiles: MetricsProfilesDescriptor, source_index: SourceIndexDescriptor,
    ):
        with TemporaryDirectory(prefix="harness-input-") as temporary:
            preparation = asyncio.create_task(asyncio.to_thread(
                self._prepare_inputs, Path(temporary), tenant_id, source,
                graph_profiles, metrics_profiles, source_index,
            ))
            try:
                inputs = await asyncio.shield(preparation)
            except asyncio.CancelledError:
                # The worker must stop using the directory before it is removed.
                with suppress(Exception):
                    await preparation
                raise
            yield inputs

    def _prepare_inputs(
        self, root: Path, tenant_id: str, source: SourceDescriptor,
        graph_profiles: GraphProfilesDescriptor, metrics_profiles: MetricsProfilesDescriptor,
        source_index: SourceIndexDescriptor,
    ) -> MaterializedInputs:
        try:
            graph = graph_profiles.artifacts["canonical.full"]
            metrics = metrics_profiles.artifacts["metrics.full"]
            source_archive = root / "source.zip"
            graph_path = root / "graph.json"
            metrics_path = root / "metrics.json"
            index_path = root / "source_index.json"
            inputs = (
                (source, "sources", source_archive),
                (graph, "graphs", graph_path),
                (metrics, "metrics", metrics_path),
                (source_index, "source-index", index_path),
            )
            for descriptor, kind, _ in inputs:
                self._store.validate_uri(descriptor.uri, tenant_id, kind)
            for descriptor, _, path in inputs:
                self._store.fetch(descriptor, path)

            source_root = root / "source"
            unpack_snapshot(source_archive, source_root)
            graph_document = _read_json(graph_path)
            metrics_document = _read_json(metrics_path)
            index_document = _read_json(index_path)
            index = SourceIndex.from_dict(index_document)
            fingerprint = graph_profiles.graph_fingerprint

            if (graph_document["project"]["fingerprint"] != fingerprint
                    or graph_document["parser_semantics_version"] != graph_profiles.parser_semantics_version
                    or metrics_document["input"]["graph_fingerprint"] != fingerprint
                    or metrics_document["metrics_semantics_version"] != metrics_profiles.metrics_semantics_version):
                raise ValueError("Artifact graph linkage or semantics mismatch")
            if (type(index.schema_version) is not int or index.schema_version != source_index.schema_version
                    or index.project.fingerprint != source_index.project_fingerprint
                    or index.project.root != "." or index.project.file_count != len(index.files)):
                raise ValueError("Source index descriptor mismatch")

            graph_overview = materialize_graph_profile(
                graph_document, profile_id="aggregate.overview", profile_version=1,
            )
            metrics_overview = materialize_metrics_profile(
                metrics_document, profile_id="metrics.overview", profile_version=1,
            )
            index_document["project"]["root"] = str(source_root)
            return MaterializedInputs(
                {"canonical.full": graph_path,
                 "aggregate.overview": _save_json(root / "graph_overview.json", graph_overview)},
                {"metrics.full": metrics_path,
                 "metrics.overview": _save_json(root / "metrics_overview.json", metrics_overview)},
                _save_json(root / "local_source_index.json", index_document),
                fingerprint,
                source_index.project_fingerprint,
            )
        except (KeyError, TypeError, ValueError, AttributeError) as error:
            raise RejectedInputError("Invalid S3 input artifact") from error


class S3ResultStore:
    def __init__(self, store: S3Store) -> None:
        self._store = store

    async def save(self, *, tenant_id: str, event_id: str, content: str) -> ArtifactDescriptor:
        return await asyncio.to_thread(self._save, tenant_id, event_id, content)

    def _save(self, tenant_id: str, event_id: str, content: str) -> ArtifactDescriptor:
        if not isinstance(json.loads(content), dict):
            raise ValueError("Harness result must be a JSON object")
        digest = hashlib.sha256(f"{tenant_id}\0{event_id}".encode()).hexdigest()
        try:
            key = self._store.key(tenant_id, "results", f"{digest}.json")
            with TemporaryDirectory(prefix="harness-output-") as temporary:
                path = Path(temporary) / "result.json"
                path.write_bytes(content.encode("utf-8"))
                try:
                    stored = self._store.put(path, key, content_type="application/json")
                except ArtifactConflict:
                    published_path = path.with_name("published.json")
                    stored = self._store.fetch_published(key, published_path)
                    _read_json(published_path)
        except ValueError as error:
            raise RejectedInputError("Harness result could not be stored as an immutable artifact") from error
        return ArtifactDescriptor(stored.uri, stored.sha256, stored.size_bytes, 1)
