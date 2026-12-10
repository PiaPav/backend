"""S3 storage adapters for Parser Service."""

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

from artifact_storage import ArtifactConflict, InvalidArtifact, S3Store, SourceDescriptor, StorageUnavailable, unpack_snapshot

from ..application.errors import (
    ArtifactConflictError, ArtifactStoreUnavailableError, ParserProcessingError,
    SourceTemporarilyUnavailableError, UnsupportedUriSchemeError,
)
from ..application.models import ArtifactDescriptor


class S3SourceResolver:
    def __init__(self, store: S3Store, tenant_id: str) -> None:
        self._store = store
        self._tenant_id = tenant_id

    @contextmanager
    def materialize(self, source: str | SourceDescriptor) -> Iterator[Path]:
        if not isinstance(source, SourceDescriptor):
            raise UnsupportedUriSchemeError("Source requires an S3 snapshot descriptor")
        with TemporaryDirectory(prefix="parser-source-") as temporary:
            root = Path(temporary)
            archive = root / "snapshot.zip"
            destination = root / "source"
            try:
                self._store.validate_uri(source.uri, self._tenant_id, "sources")
                self._store.fetch(source, archive)
                unpack_snapshot(archive, destination)
            except InvalidArtifact as error:
                raise ParserProcessingError("Source snapshot is invalid") from error
            except (StorageUnavailable, OSError) as error:
                raise SourceTemporarilyUnavailableError("Source snapshot is temporarily unavailable") from error
            yield destination


class S3GraphArtifactStore:
    def __init__(self, store: S3Store, tenant_id: str) -> None:
        self._store = store
        self._tenant_id = tenant_id

    def save(self, staged_path: Path, artifact_key: str) -> ArtifactDescriptor:
        kind, _, digest = artifact_key.partition("/")
        storage_kind = "graphs" if kind == "graph" else kind
        try:
            key = self._store.key(self._tenant_id, storage_kind, f"{digest}.json")
            stored = self._store.put(staged_path, key, content_type="application/json")
        except ArtifactConflict as error:
            raise ArtifactConflictError("Parser artifact already exists with different content") from error
        except InvalidArtifact as error:
            raise ArtifactConflictError("Parser artifact key is invalid") from error
        except (StorageUnavailable, OSError) as error:
            raise ArtifactStoreUnavailableError("Parser artifact store is temporarily unavailable") from error
        return ArtifactDescriptor(stored.uri, stored.sha256, stored.size_bytes)
