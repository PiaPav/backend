import asyncio

import httpx

from piapav_mcp.config import Settings
from piapav_mcp.server import create_http_app, create_server


HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}


def rpc(method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


def test_http_discovery_authentication_and_parallel_personal_keys():
    async def run():
        calls = []

        async def handler(request):
            key = request.headers["X-API-Key"]
            calls.append((request.url.path, key))
            assert "X-MCP-Key" not in request.headers
            assert "Authorization" not in request.headers
            await asyncio.sleep(0)
            return httpx.Response(200, json={
                "id": 42, "name": key, "repository_url": "https://github.com/pallets/click",
                "branch": "main", "status": "completed", "result": {"issues": []}, "error": None,
            })

        settings = Settings(transport="streamable-http", mcp_credentials={
            "client-a": "gateway-a", "client-b": "gateway-b",
        })
        server = create_server(settings, gateway_transport=httpx.MockTransport(handler))
        app = create_http_app(server, settings)
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8001", headers=HEADERS,
            ) as client:
                assert (await client.post("/mcp", json=rpc("tools/list"))).status_code == 401
                assert (await client.post("/mcp", headers={"X-MCP-Key": "unknown"}, json=rpc("tools/list"))).status_code == 401
                assert (await client.post("/mcp", headers=[
                    ("X-MCP-Key", "client-a"), ("X-MCP-Key", "client-b"),
                ], json=rpc("tools/list"))).status_code == 401
                initialized = await client.post("/mcp", headers={"X-MCP-Key": "client-a"}, json=rpc("initialize", {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                }))
                assert initialized.status_code == 200
                assert "Mcp-Session-Id" not in initialized.headers
                listed = await client.post("/mcp", headers={"X-MCP-Key": "client-a"}, json=rpc("tools/list"))
                tools = {tool["name"]: tool for tool in listed.json()["result"]["tools"]}
                assert set(tools) == {"start_analysis", "get_analysis", "list_analyses"}
                assert tools["start_analysis"]["annotations"]["idempotentHint"] is False
                assert tools["get_analysis"]["annotations"]["readOnlyHint"] is True
                for tool in tools.values():
                    assert "api_key" not in tool["inputSchema"]["properties"]
                    assert "ctx" not in tool["inputSchema"]["properties"]

                async def get(key):
                    response = await client.post("/mcp", headers={
                        "X-MCP-Key": key, "Authorization": "Bearer do-not-forward",
                    }, json=rpc("tools/call", {"name": "get_analysis", "arguments": {"project_id": 42}}))
                    assert response.status_code == 200
                    return response.json()["result"]

                first, second = await asyncio.gather(get("client-a"), get("client-b"))
                assert not first.get("isError", False)
                assert not second.get("isError", False)
                assert first["structuredContent"]["name"] == "gateway-a"
                assert second["structuredContent"]["name"] == "gateway-b"
                assert calls == [("/v1/project/42", "gateway-a"), ("/v1/project/42", "gateway-b")]

                invalid = await client.post("/mcp", headers={"X-MCP-Key": "client-a"}, json=rpc("tools/call", {
                    "name": "get_analysis", "arguments": {"project_id": -1},
                }))
                assert invalid.json()["result"]["isError"] is True
                assert len(calls) == 2
                bad_host = await client.post("/mcp", headers={
                    "X-MCP-Key": "client-a", "Host": "evil.example",
                }, json=rpc("tools/list"))
                assert bad_host.status_code == 421
                bad_origin = await client.post("/mcp", headers={
                    "X-MCP-Key": "client-a", "Origin": "https://evil.example",
                }, json=rpc("tools/list"))
                assert bad_origin.status_code == 403

    asyncio.run(run())


def test_gateway_authentication_failure_is_mcp_tool_error():
    async def run():
        settings = Settings(transport="streamable-http", mcp_credentials={"client": "gateway-private"})
        server = create_server(settings, gateway_transport=httpx.MockTransport(
            lambda _: httpx.Response(401, text="gateway-private"),
        ))
        app = create_http_app(server, settings)
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://localhost:8001", headers=HEADERS,
            ) as client:
                response = await client.post("/mcp", headers={"X-MCP-Key": "client"}, json=rpc("tools/call", {
                    "name": "list_analyses", "arguments": {},
                }))
                assert response.status_code == 200
                assert response.json()["result"]["isError"] is True
                assert "gateway-private" not in response.text

    asyncio.run(run())


def test_oauth_discovery_and_token_validation(monkeypatch):
    async def run():
        settings = Settings(transport="streamable-http", mcp_credentials={"alice": "gateway-a"},
            oauth_issuer="https://auth.example.com", oauth_resource="https://mcp.example.com/mcp",
            oauth_introspection_url="https://auth.example.com/introspect",
            oauth_client_id="resource", oauth_client_secret="private")
        async def gateway(request):
            assert request.headers["X-API-Key"] == "gateway-a"
            return httpx.Response(200, json={"total": 0, "data": []})
        app = create_http_app(create_server(settings, gateway_transport=httpx.MockTransport(gateway)), settings)
        original = httpx.AsyncClient
        def introspection(request):
            return httpx.Response(200, json={"active": b"token=valid&" in request.content,
                "iss": settings.oauth_issuer, "aud": settings.oauth_resource,
                "sub": "alice", "scope": "piapav"})
        def factory(*args, **kwargs):
            return original(*args, **{**kwargs, "transport": httpx.MockTransport(introspection)})
        async with app.app.router.lifespan_context(app.app):
            async with original(transport=httpx.ASGITransport(app=app),
                                base_url="http://localhost:8001", headers=HEADERS) as client:
                monkeypatch.setattr(httpx, "AsyncClient", factory)
                metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
                assert metadata.json()["resource"] == settings.oauth_resource
                body = rpc("tools/call", {"name": "list_analyses", "arguments": {}})
                missing = await client.post("/mcp", json=body)
                assert missing.status_code == 401
                assert "resource_metadata" in missing.headers["WWW-Authenticate"]
                for headers in ({"X-MCP-Key": "alice"}, {"Authorization": "Bearer invalid"}):
                    assert (await client.post("/mcp", json=body, headers=headers)).status_code == 401
                valid = await client.post("/mcp", json=body, headers={"Authorization": "Bearer valid"})
                assert valid.status_code == 200
                assert not valid.json()["result"].get("isError", False)
    asyncio.run(run())
