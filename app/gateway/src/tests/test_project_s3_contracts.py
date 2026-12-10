import asyncio
import importlib.util
import sys
from hashlib import sha256
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from artifact_storage import InvalidArtifact


SOURCE_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def gateway_modules(monkeypatch):
    project = SimpleNamespace()
    broker = SimpleNamespace()
    boundaries = {
        "database.accounts": {"Account": SimpleNamespace()},
        "database.datamanager": {"DataManager": SimpleNamespace()},
        "database.projects": {"Project": project},
        "services.manage.broker_manager": {"broker_manager": broker},
    }
    for name, attributes in boundaries.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("TENANT_ID", "tenant")

    modules = []
    for name, location in (
        ("gateway_s3_project_service", "services/project_service.py"),
        ("gateway_s3_broker_adapters", "infrastructure/broker_adapters.py"),
    ):
        spec = importlib.util.spec_from_file_location(name, SOURCE_ROOT / location)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    return modules


def test_source_event_points_to_uploaded_root_relative_snapshot(gateway_modules, monkeypatch):
    service, _ = gateway_modules
    commit = "1" * 40
    operations = []
    project = SimpleNamespace(id=12, correlation_id="correlation")
    service.Account.get_account_by_id = AsyncMock(return_value=SimpleNamespace(monthly_token_limit=None))
    service.Project.create_project = AsyncMock(return_value=project)
    service.Project.set_commit = AsyncMock()
    service.Project.set_failed = AsyncMock()
    monkeypatch.setattr(service.ProjectService, "get_project_by_id", AsyncMock(return_value=project))

    async def download_git_repo(*, url, branch, path):
        (path / "package").mkdir(parents=True)
        (path / "package/module.py").write_bytes(b"answer = 42\n")
        return commit

    stored = {}

    def put(path, key, *, content_type):
        operations.append("put")
        assert content_type == "application/zip"
        with ZipFile(path) as archive:
            assert archive.namelist() == ["package/module.py"]
            assert archive.read("package/module.py") == b"answer = 42\n"
        contents = path.read_bytes()
        stored.update(uri=f"s3://artifacts/{key}", sha256=sha256(contents).hexdigest(), size_bytes=len(contents))
        return SimpleNamespace(**stored)

    async def publish(*, routing_key, event):
        operations.append("publish")
        assert event["event_type"] == routing_key == "parser.start.v2"
        assert event["schema_version"] == 2
        assert event["payload"]["source"] == {**stored, "schema_version": 1, "commit_sha": commit}

    store = SimpleNamespace(put=put, key=lambda tenant, kind, name: f"analysis/{tenant}/{kind}/{name}")
    monkeypatch.setattr(service, "S3Store", SimpleNamespace(from_env=lambda: store))
    monkeypatch.setattr(service, "download_git_repo", download_git_repo)
    service.broker_manager.publish = publish

    auth = SimpleNamespace(id=1, api_key_id=None)
    create_data = service.ProjectCreateData(name="example", repository_url="https://github.com/t/example", branch="main")
    assert asyncio.run(service.ProjectService.create_project(auth, create_data)) is project
    assert operations == ["put", "publish"]
    service.Project.set_commit.assert_awaited_once_with(12, commit)
    service.Project.set_failed.assert_not_awaited()


def test_result_descriptor_is_stored_in_full_and_verified_before_read(gateway_modules, monkeypatch):
    service, broker = gateway_modules
    raw = b'{"summary":"ready"}'
    descriptor = {
        "uri": "s3://artifacts/analysis/tenant/results/example.json",
        "sha256": sha256(raw).hexdigest(),
        "size_bytes": len(raw),
        "schema_version": 1,
    }
    broker.Project.set_result = AsyncMock(return_value=True)

    def validate_uri(uri, tenant, kind):
        if (uri, tenant, kind) != (descriptor["uri"], "tenant", "results"):
            raise InvalidArtifact("wrong result namespace")

    def fetch(expected, destination):
        assert expected.to_mapping() == descriptor
        destination.write_bytes(raw)

    store = SimpleNamespace(validate_uri=validate_uri, fetch=fetch)
    for module in (service, broker):
        monkeypatch.setattr(module, "S3Store", SimpleNamespace(from_env=lambda: store))

    event = {
        "event_type": "harness.completed.v1",
        "schema_version": 1,
        "tenant_id": "tenant",
        "correlation_id": "correlation",
        "payload": {"result": descriptor, "unique_id": 123},
    }
    assert asyncio.run(broker.consume_result(event)) == broker.DeliveryDecision.ACK
    broker.Project.set_result.assert_awaited_once_with("correlation", descriptor, 123)
    assert service.ProjectService.read_result(descriptor, "tenant") == {"summary": "ready"}

    event["payload"]["result"] = {**descriptor, "uri": "s3://artifacts/analysis/other/results/example.json"}
    assert asyncio.run(broker.consume_result(event)) == broker.DeliveryDecision.REJECT
    assert broker.Project.set_result.await_count == 1
