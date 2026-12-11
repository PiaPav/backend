import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from exceptions.service_exception_models import ErrorType, UnauthorizedError
from models.account_role import AccountRole
from models.auth_context import AuthContext, AuthType


SOURCE_ROOT = Path(__file__).resolve().parents[1]
TOKEN_USAGE_PATH = "/v1/account/token-usage"


@pytest.fixture
def gateway(monkeypatch):
    account = SimpleNamespace(get_account_by_id=AsyncMock())
    project = SimpleNamespace(get_project_list_by_account_id=AsyncMock(return_value=(3, [
        SimpleNamespace(harness_unique_id=101),
        SimpleNamespace(harness_unique_id=None),
        SimpleNamespace(harness_unique_id=102),
    ])))
    logs = SimpleNamespace(account_usage=AsyncMock(return_value={101: 30, 102: 55}))

    async def authenticate(*, token, api_key):
        if token == "user-token" or api_key == "user-api-key":
            return AuthContext(17, "Example", "User", AccountRole.USER,
                               AuthType.JWT if token else AuthType.API_KEY)
        raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Invalid credentials")

    boundaries = {
        "database.accounts": {"Account": account},
        "database.api_keys": {"ApiKey": object(), "ApiKeyProject": object()},
        "database.datamanager": {"DataManager": object()},
        "database.harness_datamanager": {"HarnessDataManager": object()},
        "database.projects": {"Project": project},
        "services.harness_log_service": {"HarnessLogService": logs},
        "services.authentication_service": {"AuthenticationService": SimpleNamespace(authenticate=authenticate)},
        "services.account_service": {"AccountService": type("AccountService", (), {})},
        "services.auth_service": {"AuthService": type("AuthService", (), {})},
        "services.manage.broker_manager": {"broker_manager": object()},
        "infrastructure.broker_adapters": {"declare_topology": None, "consume_result": None, "consume_error": None},
        "endpoints.harness_log_endpoints": {"router": APIRouter(), "page_router": APIRouter()},
    }
    for name in ("auth_endpoints", "project_endpoints", "api_key_endpoints", "admin_accounts"):
        boundaries[f"endpoints.{name}"] = {"router": APIRouter()}
    for name, attributes in boundaries.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    def load(name, file):
        spec = importlib.util.spec_from_file_location(name, SOURCE_ROOT / file)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        return module

    load("endpoints.dependencies.authentication", "endpoints/dependencies/authentication.py")
    usage = load("endpoints.account_token_usage", "endpoints/account_token_usage.py")
    app = load("endpoints.routers", "endpoints/routers.py").app
    legacy = load("endpoints.account_endpoints", "endpoints/account_endpoints.py")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)

    monkeypatch.setattr(usage, "datetime", FrozenDatetime)
    return SimpleNamespace(client=TestClient(app), legacy=legacy,
                           account=account, project=project, logs=logs)


@pytest.mark.parametrize(("headers", "limit", "remaining"), [
    ({"Authorization": "Bearer user-token"}, 100, 15),
    ({"X-API-Key": "user-api-key"}, 50, 0),
    ({"Authorization": "Bearer user-token"}, None, None),
])
def test_token_usage_is_scoped_to_the_authenticated_account(gateway, headers, limit, remaining):
    gateway.account.get_account_by_id.return_value = SimpleNamespace(monthly_token_limit=limit)

    response = gateway.client.get(TOKEN_USAGE_PATH, params={"account_id": 42}, headers=headers)

    assert response.status_code == 200
    assert response.json() == {
        "period": "2026-12", "used_tokens": 85, "limit_tokens": limit, "remaining_tokens": remaining,
    }
    gateway.account.get_account_by_id.assert_awaited_once_with(17)
    gateway.project.get_project_list_by_account_id.assert_awaited_once_with(17)
    gateway.logs.account_usage.assert_awaited_once_with(
        [101, 102], datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc),
    )


def test_token_usage_requires_authentication(gateway):
    response = gateway.client.get(TOKEN_USAGE_PATH)

    assert response.status_code == 401
    gateway.account.get_account_by_id.assert_not_awaited()
    gateway.project.get_project_list_by_account_id.assert_not_awaited()
    gateway.logs.account_usage.assert_not_awaited()


def test_legacy_account_router_reuses_the_token_usage_handler(gateway):
    legacy_app = FastAPI()
    legacy_app.include_router(gateway.legacy.router)

    operation = legacy_app.openapi()["paths"][TOKEN_USAGE_PATH]["get"]
    assert operation == gateway.client.app.openapi()["paths"][TOKEN_USAGE_PATH]["get"]
