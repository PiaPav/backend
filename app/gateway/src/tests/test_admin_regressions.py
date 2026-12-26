"""Admin endpoint checks without application startup, credentials or a live database."""

import asyncio
import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import get_type_hints

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request


SOURCE_ROOT = Path(__file__).resolve().parents[1]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def admin_modules(monkeypatch):
    # Replace infrastructure boundaries before imports so tests never load .env
    # or open application database connections. Framework/ORM dependencies are real.
    database = ModuleType("database.harness_datamanager")
    database.HarnessDataManager = None
    monkeypatch.setitem(sys.modules, database.__name__, database)

    authentication = ModuleType("endpoints.dependencies.authentication")

    async def require_admin(request: Request):
        token = request.headers.get("Authorization")
        if token is None:
            raise HTTPException(status_code=401)
        if token != "Bearer test-admin":
            raise HTTPException(status_code=403)

    authentication.require_admin = require_admin
    monkeypatch.setitem(sys.modules, authentication.__name__, authentication)

    service = load_module("admin_test_service", SOURCE_ROOT / "services/harness_log_service.py")
    monkeypatch.setitem(sys.modules, "services.harness_log_service", service)
    endpoints = load_module("admin_test_endpoints", SOURCE_ROOT / "endpoints/harness_log_endpoints.py")
    return service, endpoints


def test_usage_annotations_resolve_on_deferred_annotation_python(admin_modules):
    service, _ = admin_modules
    hints = get_type_hints(service.HarnessLogService.account_usage)
    assert hints["start"] is datetime
    assert hints["end"] is datetime
    assert hints["return"] == dict[int, int]


@pytest.mark.parametrize("authorization,status", [(None, 401), ("Bearer test-user", 403), ("Bearer test-admin", 200)])
def test_access_uses_admin_dependency_without_harness_database(admin_modules, authorization, status):
    _, endpoints = admin_modules
    app = FastAPI()
    app.include_router(endpoints.router)

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            headers = {} if authorization is None else {"Authorization": authorization}
            return await client.get("/v1/admin/harness/access", headers=headers)

    response = asyncio.run(request())
    assert response.status_code == status
    if status == 200:
        assert response.json() == {"authorized": True}
        assert response.headers["Cache-Control"] == "no-store"


def test_log_database_failure_does_not_change_access_check(admin_modules):
    _, endpoints = admin_modules
    app = FastAPI()
    app.include_router(endpoints.router)

    async def request():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers={"Authorization": "Bearer test-admin"}) as client:
            runs = await client.get("/v1/admin/harness/runs")
            access = await client.get("/v1/admin/harness/access")
            return runs, access

    runs, access = asyncio.run(request())
    assert runs.status_code == 503
    assert access.status_code == 200
