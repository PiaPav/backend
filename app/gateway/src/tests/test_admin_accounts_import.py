"""Ensure the admin accounts module ships and registers its actual routes."""

import importlib
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

from fastapi import APIRouter, FastAPI


def test_admin_accounts_module_imports_and_registers_routes(monkeypatch):
    # Isolate application infrastructure without replacing the module under test.
    # No settings, credentials, database connection or application startup is used.
    boundaries = {
        "database.accounts": {"Account": SimpleNamespace()},
        "database.datamanager": {"DataManager": SimpleNamespace()},
        "database.projects": {"Project": SimpleNamespace()},
        "services.harness_log_service": {"HarnessLogService": SimpleNamespace()},
    }

    async def require_admin():
        return None

    boundaries["endpoints.dependencies.authentication"] = {"require_admin": require_admin}
    for name, attributes in boundaries.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)

    # Register the original entry with monkeypatch before removing it, so teardown
    # restores a previously imported module and also removes a newly imported one.
    name = "endpoints.admin_accounts"
    if name in sys.modules:
        monkeypatch.delitem(sys.modules, name)
    else:
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    endpoints = importlib.import_module(name)

    assert Path(endpoints.__file__).resolve() == Path(__file__).resolve().parents[1] / "endpoints/admin_accounts.py"
    assert isinstance(endpoints.router, APIRouter)
    app = FastAPI()
    app.include_router(endpoints.router)
    paths = app.openapi()["paths"]
    assert "get" in paths["/v1/admin/accounts"]
    assert "put" in paths["/v1/admin/accounts/{account_id}/limit"]
