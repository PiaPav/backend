import asyncio
import json

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import SecretStr

from piapav_mcp.config import Settings
from piapav_mcp.gateway_client import GatewayClient, UNKNOWN_START


def project(status="pending"):
    return {
        "id": 42, "name": "review", "repository_url": "https://github.com/pallets/click",
        "branch": "main", "status": status, "commit_sha": "abc123",
        "result": {"issues": []} if status == "completed" else None,
        "error": "Analysis failed" if status == "failed" else None,
    }


def test_three_operations_use_gateway_contract_and_personal_key():
    async def run():
        calls = []

        def handler(request):
            calls.append(request)
            assert request.headers["X-API-Key"] == "personal-private"
            assert "Authorization" not in request.headers
            if request.method == "POST":
                assert json.loads(request.content) == {
                    "name": "review", "repository_url": "https://github.com/pallets/click", "branch": "main",
                }
                return httpx.Response(202, json=project())
            if request.url.path == "/v1/project/42":
                return httpx.Response(200, json=project("completed"))
            return httpx.Response(200, json={"total": 1, "data": [project()]})

        settings = Settings(api_key="configured-private", request_timeout=12, start_timeout=123)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = GatewayClient(http, settings)
            key = SecretStr("personal-private")
            started = await client.start_analysis(key, "review", "https://github.com/pallets/click", "main")
            assert started["project_id"] == 42
            assert "id" not in started
            assert started["status"] == "pending"
            assert started["poll_after_seconds"] == 10
            assert calls[0].extensions["timeout"]["read"] == 123
            completed = await client.get_analysis(key, 42)
            assert completed["result"] == {"issues": []}
            assert "poll_after_seconds" not in completed
            assert calls[1].extensions["timeout"]["read"] == 12
            listed = await client.list_analyses(key)
            assert listed["total"] == 1
            assert listed["data"][0]["project_id"] == 42
            assert "result" not in listed["data"][0]
        assert [(call.method, call.url.path) for call in calls] == [
            ("POST", "/v1/project"), ("GET", "/v1/project/42"), ("GET", "/v1/project"),
        ]

    asyncio.run(run())


@pytest.mark.parametrize("status", ["pending", "completed", "failed"])
def test_analysis_status_is_preserved(status):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=project(status)),
        )) as http:
            result = await GatewayClient(http, Settings(api_key="private")).get_analysis(SecretStr("private"), 42)
        assert result["status"] == status
        assert ("poll_after_seconds" in result) == (status == "pending")
        if status == "failed":
            assert result["error"] == "Analysis failed"

    asyncio.run(run())


@pytest.mark.parametrize("status", [401, 403, 404, 422, 429, 500, 502])
def test_read_errors_are_safe_tool_errors(status):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(status, json={"message": "private-gateway-key"}),
        )) as http:
            with pytest.raises(ToolError) as raised:
                await GatewayClient(http, Settings(api_key="private-gateway-key")).get_analysis(
                    SecretStr("private-gateway-key"), 42,
                )
        assert "private-gateway-key" not in str(raised.value)

    asyncio.run(run())


@pytest.mark.parametrize("outcome", [
    "timeout", "network", "200", "201", "204", "500", "502", "invalid-json", "invalid-model",
])
def test_start_uncertainty_never_retries_or_exposes_error_body(outcome):
    async def run():
        calls = []

        def handler(request):
            calls.append(request)
            if outcome == "timeout":
                raise httpx.ReadTimeout("private-gateway-key", request=request)
            if outcome == "network":
                raise httpx.ConnectError("private-gateway-key", request=request)
            if outcome in {"200", "201", "204", "500", "502"}:
                return httpx.Response(int(outcome), text="private-gateway-key")
            if outcome == "invalid-json":
                return httpx.Response(202, text="private-gateway-key")
            return httpx.Response(202, json={"id": "private-gateway-key"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            with pytest.raises(ToolError) as raised:
                await GatewayClient(http, Settings(api_key="private-gateway-key")).start_analysis(
                    SecretStr("private-gateway-key"), "review", "https://github.com/pallets/click", "main",
                )
        assert str(raised.value) == UNKNOWN_START
        assert len(calls) == 1

    asyncio.run(run())


def test_redirect_does_not_forward_secret_or_expose_location():
    async def run():
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(307, headers={"Location": "https://other.example/private-gateway-key"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True) as http:
            with pytest.raises(ToolError) as raised:
                await GatewayClient(http, Settings(api_key="private-gateway-key")).get_analysis(
                    SecretStr("private-gateway-key"), 42,
                )
        assert len(calls) == 1
        assert "private-gateway-key" not in str(raised.value)
        assert "redirect" in str(raised.value)

    asyncio.run(run())


@pytest.mark.parametrize("payload", [{}, {"id": True}, {**project(), "status": "running"}])
def test_invalid_read_payload_is_not_an_analysis_failure(payload):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json=payload),
        )) as http:
            with pytest.raises(ToolError, match="invalid response"):
                await GatewayClient(http, Settings(api_key="private")).get_analysis(SecretStr("private"), 42)

    asyncio.run(run())
