"""S3 storage adapters for Metrics Service."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from artifact_storage import ArtifactConflict, InvalidArtifact, S3Store, StorageUnavailable

from ..application.errors import (
    ArtifactConflictError, ArtifactStoreUnavailableError, GraphChecksumMismatchError,
    GraphTemporarilyUnavailableError, UnsupportedUriSchemeError,
)
from ..application.models import ArtifactDescriptor
from ..contracts.commands import GraphDescriptor


class S3GraphInputResolver:
    def __init__(self, store: S3Store, tenant_id: str) -> None:
        self._store = store
        self._tenant_id = tenant_id

    @contextmanager
    def materialize(self, graph: str | GraphDescriptor) -> Iterator[Path]:
        if not isinstance(graph, GraphDescriptor):
            raise UnsupportedUriSchemeError("Graph requires an S3 artifact descriptor")
        with TemporaryDirectory(prefix="metrics-graph-") as temporary:
            destination = Path(temporary) / "graph.json"
            try:
                self._store.validate_uri(graph.uri, self._tenant_id, "graphs")
                self._store.fetch(graph, destination)
            except InvalidArtifact as error:
                raise GraphChecksumMismatchError("Graph reference or content is invalid") from error
            except (StorageUnavailable, OSError) as error:
                raise GraphTemporarilyUnavailableError("Graph artifact is temporarily unavailable") from error
            yield destination


class S3MetricsArtifactStore:
    def __init__(self, store: S3Store, tenant_id: str) -> None:
        self._store = store
        self._tenant_id = tenant_id

    def save(self, staged_path: Path, artifact_key: str) -> ArtifactDescriptor:
        _, _, digest = artifact_key.partition("/")
        try:
            key = self._store.key(self._tenant_id, "metrics", f"{digest}.json")
            stored = self._store.put(staged_path, key, content_type="application/json")
        except ArtifactConflict as error:
            raise ArtifactConflictError("Metrics artifact already exists with different content") from error
        except InvalidArtifact as error:
            raise ArtifactConflictError("Metrics artifact key is invalid") from error
        except (StorageUnavailable, OSError) as error:
            raise ArtifactStoreUnavailableError("Metrics artifact store is temporarily unavailable") from error
        return ArtifactDescriptor(stored.uri, stored.sha256, stored.size_bytes)
