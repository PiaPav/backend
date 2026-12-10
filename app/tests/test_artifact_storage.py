import hashlib
import io
from zipfile import ZipFile

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from artifact_storage import (
    ArtifactConflict, InvalidArtifact, S3Store, SourceDescriptor, unpack_snapshot,
)


@pytest.fixture
def s3():
    client = boto3.client(
        "s3", region_name="us-east-1",
        aws_access_key_id="fixture", aws_secret_access_key="fixture",
    )
    with Stubber(client) as stub:
        yield S3Store(client, "test-bucket"), stub
        stub.assert_no_pending_responses()


def test_source_descriptor_and_snapshot_round_trip(s3, tmp_path):
    store, stub = s3
    snapshot = tmp_path / "input.zip"
    with ZipFile(snapshot, "w") as archive:
        archive.writestr("pkg/module.py", "x = 1\n")
    data = snapshot.read_bytes()
    key = store.key("example-tenant", "sources", "snapshot.zip")
    stub.add_response(
        "put_object", {},
        {"Bucket": "test-bucket", "Key": key, "Body": ANY, "ContentLength": len(data),
         "ContentType": "application/zip", "IfNoneMatch": "*",
         "Metadata": {"sha256": hashlib.sha256(data).hexdigest()}},
    )
    stored = store.put(snapshot, key, content_type="application/zip")
    source = SourceDescriptor(stored.uri, stored.sha256, stored.size_bytes, 1, "a" * 40)
    assert SourceDescriptor.from_mapping(source.to_mapping()) == source
    assert source.sha256 == hashlib.sha256(data).hexdigest()

    stub.add_response(
        "get_object", {"Body": StreamingBody(io.BytesIO(data), len(data)), "ContentLength": len(data)},
        {"Bucket": "test-bucket", "Key": key},
    )
    downloaded = tmp_path / "downloaded.zip"
    store.validate_uri(source.uri, "example-tenant", "sources")
    store.fetch(source, downloaded)
    tree = tmp_path / "tree"
    unpack_snapshot(downloaded, tree)
    assert (tree / "pkg/module.py").read_text() == "x = 1\n"
    with pytest.raises(InvalidArtifact, match="outside"):
        store.validate_uri(source.uri, "another-tenant", "sources")


@pytest.mark.parametrize("existing", [b"{}", b"[]"])
def test_existing_artifact_must_have_identical_contents(s3, tmp_path, existing):
    store, stub = s3
    artifact = tmp_path / "result.json"
    artifact.write_bytes(b"{}")
    key = store.key("example-tenant", "results", "result.json")
    stub.add_client_error("put_object", service_error_code="PreconditionFailed", http_status_code=412)
    stub.add_response(
        "get_object", {"Body": StreamingBody(io.BytesIO(existing), len(existing)),
                       "ContentLength": len(existing)},
        {"Bucket": "test-bucket", "Key": key},
    )
    if existing == b"{}":
        assert store.put(artifact, key, content_type="application/json").size_bytes == 2
    else:
        with pytest.raises(ArtifactConflict):
            store.put(artifact, key, content_type="application/json")


def test_corrupt_download_does_not_leave_a_file(s3, tmp_path):
    store, stub = s3
    key = store.key("example-tenant", "graphs", "graph.json")
    data = b"{}"
    stub.add_response(
        "get_object", {"Body": StreamingBody(io.BytesIO(data), len(data)), "ContentLength": len(data)},
        {"Bucket": "test-bucket", "Key": key},
    )
    path = tmp_path / "graph.json"
    descriptor = {"uri": f"s3://test-bucket/{key}", "sha256": "0" * 64, "size_bytes": len(data)}
    with pytest.raises(InvalidArtifact, match="checksum"):
        store.fetch(descriptor, path)
    assert not path.exists()


def test_recover_published_descriptor_from_verified_object(s3, tmp_path):
    store, stub = s3
    key = store.key("example-tenant", "results", "result.json")
    data = b'{"value":1}'
    digest = hashlib.sha256(data).hexdigest()
    stub.add_response(
        "get_object", {"Body": StreamingBody(io.BytesIO(data), len(data)), "ContentLength": len(data),
                       "Metadata": {"sha256": digest}},
        {"Bucket": "test-bucket", "Key": key},
    )
    path = tmp_path / "recovered.json"
    descriptor = store.fetch_published(key, path)
    assert (descriptor.uri, descriptor.sha256, descriptor.size_bytes) == (
        f"s3://test-bucket/{key}", digest, len(data),
    )
    assert path.read_bytes() == data


def test_snapshot_rejects_non_relative_archive_entry(tmp_path):
    snapshot = tmp_path / "input.zip"
    with ZipFile(snapshot, "w") as archive:
        archive.writestr("../outside.py", "")
    with pytest.raises(InvalidArtifact, match="archive path"):
        unpack_snapshot(snapshot, tmp_path / "tree")
    assert not (tmp_path / "outside.py").exists()
