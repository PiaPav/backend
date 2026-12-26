"""Shared descriptors and S3 storage for analysis artifacts."""

import hashlib
import os
import re
import stat
import zlib
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError


_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_KINDS = {"sources", "graphs", "source-index", "metrics", "results"}
_CHUNK_SIZE = 1024 * 1024
_MAX_SOURCE_FILES = 20_000
_MAX_SOURCE_BYTES = 500 * 1024 * 1024


class InvalidArtifact(ValueError):
    """The declared object or format is invalid."""


class ArtifactConflict(ValueError):
    """An object with the same key has different contents."""


class StorageUnavailable(RuntimeError):
    """The storage operation could not be completed."""


def _object_key(uri: str) -> tuple[str, str]:
    if not isinstance(uri, str) or any(ord(char) < 33 or ord(char) > 126 for char in uri):
        raise InvalidArtifact("Invalid artifact URI")
    try:
        parsed = urlsplit(uri)
    except ValueError as error:
        raise InvalidArtifact("Invalid artifact URI") from error
    if parsed.scheme != "s3" or not _COMPONENT.fullmatch(parsed.netloc):
        raise InvalidArtifact("Expected an S3 artifact URI")
    parts = parsed.path.removeprefix("/").split("/")
    if (
        parsed.query or parsed.fragment or "?" in uri or "#" in uri
        or len(parts) != 4 or parts[0] != "analysis" or parts[2] not in _KINDS
        or any(not _COMPONENT.fullmatch(part) for part in parts)
        or len(parsed.path) > 1025
    ):
        raise InvalidArtifact("Invalid S3 object key")
    return parsed.netloc, "/".join(parts)


@dataclass(frozen=True)
class StoredObject:
    uri: str
    sha256: str
    size_bytes: int

    def __post_init__(self) -> None:
        _object_key(self.uri)
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise InvalidArtifact("Invalid artifact checksum")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise InvalidArtifact("Invalid artifact size")


@dataclass(frozen=True)
class ArtifactDescriptor(StoredObject):
    schema_version: int

    def __post_init__(self) -> None:
        super().__post_init__()
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise InvalidArtifact("Unsupported artifact schema")

    @classmethod
    def from_mapping(cls, value: Mapping) -> "ArtifactDescriptor":
        if not isinstance(value, Mapping) or set(value) != cls.__dataclass_fields__.keys():
            raise InvalidArtifact("Unexpected artifact descriptor fields")
        return cls(**value)

    def to_mapping(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SourceDescriptor(ArtifactDescriptor):
    commit_sha: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.commit_sha, str) or not _COMMIT.fullmatch(self.commit_sha):
            raise InvalidArtifact("Invalid source commit SHA")


def _checksum(source: BinaryIO, limit: int | None = None, target: BinaryIO | None = None) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(_CHUNK_SIZE):
        size += len(chunk)
        if limit is not None and size > limit:
            raise InvalidArtifact("Artifact exceeds declared size")
        digest.update(chunk)
        if target is not None:
            target.write(chunk)
    return digest.hexdigest(), size


class S3Store:
    def __init__(self, client, bucket: str) -> None:
        if not _COMPONENT.fullmatch(bucket):
            raise ValueError("Invalid S3 bucket")
        self._client = client
        self._bucket = bucket

    @classmethod
    def from_env(cls) -> "S3Store":
        bucket = os.environ["S3_BUCKET"]
        endpoint = os.environ.get("S3_ENDPOINT_URL") or None
        region = os.environ.get("AWS_REGION") or None
        client = boto3.session.Session().client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            config=Config(
                s3={"addressing_style": "path"} if endpoint else None,
                retries={"mode": "standard"},
            ),
        )
        return cls(client, bucket)

    def key(self, tenant_id: str, kind: str, name: str) -> str:
        candidate = f"analysis/{tenant_id}/{kind}/{name}"
        self.validate_uri(f"s3://{self._bucket}/{candidate}", tenant_id, kind)
        return candidate

    def validate_uri(self, uri: str, tenant_id: str, kind: str) -> None:
        bucket, key = _object_key(uri)
        _, owner, artifact_kind, _ = key.split("/")
        if bucket != self._bucket or owner != tenant_id or artifact_kind != kind:
            raise InvalidArtifact("S3 object is outside the expected artifact location")

    def _read(
        self, key: str, descriptor: StoredObject | None, target: BinaryIO | None = None,
    ) -> StoredObject:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
            with response["Body"] as stream:
                if descriptor is None:
                    descriptor = StoredObject(
                        f"s3://{self._bucket}/{key}",
                        response.get("Metadata", {}).get("sha256"),
                        response["ContentLength"],
                    )
                if response["ContentLength"] != descriptor.size_bytes:
                    raise InvalidArtifact("Artifact size mismatch")
                if _checksum(stream, descriptor.size_bytes, target) != (descriptor.sha256, descriptor.size_bytes):
                    raise InvalidArtifact("Artifact checksum or size mismatch")
                return descriptor
        except ClientError as error:
            if error.response["Error"]["Code"] in {"NoSuchKey", "NotFound", "404"}:
                raise InvalidArtifact("Artifact is missing") from error
            raise StorageUnavailable("S3 download failed") from error
        except (BotoCoreError, OSError) as error:
            raise StorageUnavailable("Artifact download failed") from error

    def fetch(self, descriptor, destination: Path) -> None:
        if isinstance(descriptor, Mapping):
            descriptor = StoredObject(descriptor["uri"], descriptor["sha256"], descriptor["size_bytes"])
        else:
            descriptor = StoredObject(descriptor.uri, descriptor.sha256, descriptor.size_bytes)
        bucket, key = _object_key(descriptor.uri)
        if bucket != self._bucket:
            raise InvalidArtifact("Unexpected S3 bucket")
        self._download(key, descriptor, destination)

    def fetch_published(self, key: str, destination: Path) -> StoredObject:
        """Recover the descriptor of an immutable object after an interrupted publication."""
        _object_key(f"s3://{self._bucket}/{key}")
        return self._download(key, None, destination)

    def _download(self, key: str, descriptor: StoredObject | None, destination: Path) -> StoredObject:
        try:
            with destination.open("xb") as target:
                try:
                    return self._read(key, descriptor, target)
                except BaseException:
                    target.close()
                    destination.unlink(missing_ok=True)
                    raise
        except OSError as error:
            raise StorageUnavailable("Artifact could not be materialized") from error

    def put(self, path: Path, key: str, *, content_type: str) -> StoredObject:
        uri = f"s3://{self._bucket}/{key}"
        _object_key(uri)
        try:
            with path.open("rb") as source:
                checksum, size = _checksum(source)
                descriptor = StoredObject(uri, checksum, size)
                source.seek(0)
                try:
                    self._client.put_object(
                        Bucket=self._bucket, Key=key, Body=source, ContentLength=size,
                        ContentType=content_type, IfNoneMatch="*", Metadata={"sha256": checksum},
                    )
                except ClientError as error:
                    if error.response["Error"]["Code"] not in {"PreconditionFailed", "412"}:
                        raise StorageUnavailable("S3 upload failed") from error
                    try:
                        self._read(key, descriptor)
                    except InvalidArtifact as conflict:
                        raise ArtifactConflict("S3 object conflicts with published artifact") from conflict
                return descriptor
        except (BotoCoreError, OSError) as error:
            raise StorageUnavailable("Artifact upload failed") from error


def unpack_snapshot(archive: Path, destination: Path) -> None:
    """Expand a source snapshot into a new directory owned by the caller."""
    destination.mkdir()
    try:
        with ZipFile(archive) as snapshot:
            entries = snapshot.infolist()
            if not entries or len(entries) > _MAX_SOURCE_FILES:
                raise InvalidArtifact("Invalid source archive entry count")
            total = 0
            seen = set()
            for entry in entries:
                name = entry.filename
                parts = name.rstrip("/").split("/")
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (
                    any(part in {"", ".", ".."} for part in parts)
                    or entry.orig_filename != name or any(ord(char) < 32 for char in name)
                    or "\\" in name or ":" in parts[0]
                    or mode not in {0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG}
                    or tuple(parts) in seen
                ):
                    raise InvalidArtifact("Invalid source archive path")
                seen.add(tuple(parts))
                target = destination.joinpath(*parts)
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total += entry.file_size
                if total > _MAX_SOURCE_BYTES:
                    raise InvalidArtifact("Source archive exceeds expanded size limit")
                target.parent.mkdir(parents=True, exist_ok=True)
                with snapshot.open(entry) as source, target.open("xb") as output:
                    _, size = _checksum(source, entry.file_size, output)
                    if size != entry.file_size:
                        raise InvalidArtifact("Invalid source archive entry size")
    except (BadZipFile, EOFError, FileExistsError, NotADirectoryError, RuntimeError, zlib.error) as error:
        raise InvalidArtifact("Invalid ZIP source snapshot") from error
