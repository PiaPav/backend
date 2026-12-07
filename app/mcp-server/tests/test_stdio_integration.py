"""Exercise the installed adapter through a real MCP subprocess and HTTP boundary."""

import asyncio
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


GATEWAY_KEY = "synthetic-private-gateway-key"
REPORT = {
    "issues": [{"title": "Dependency cycle", "severity": "high"}],
    "strengths": [],
    "summary": "Architecture report",
}


@contextmanager
def fake_gateway():
    state = {"status": "pending", "revoked": False, "start_status": 202, "requests": []}

    def project():
        return {
            "id": 42,
            "name": "review",
            "repository_url": "https://github.com/pallets/click",
            "branch": "main",
            "status": state["status"],
            "commit_sha": "abc123",
            "result": REPORT if state["status"] == "completed" else None,
            "error": "Parser failed" if state["status"] == "failed" else None,
        }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, payload):
            content = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def dispatch(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length)) if length else None
            state["requests"].append((self.command, self.path, dict(self.headers), body))
            if self.headers.get("X-API-Key") != GATEWAY_KEY or state["revoked"]:
                self.respond(401, {"message": GATEWAY_KEY})
            elif self.command == "POST" and self.path == "/v1/project":
                self.respond(state["start_status"], project())
            elif self.command == "GET" and self.path == "/v1/project/42":
                self.respond(200, project())
            elif self.command == "GET" and self.path == "/v1/project":
                self.respond(200, {"total": 1, "data": [project()]})
            else:
                self.respond(404, {"message": "Unknown route"})

        do_GET = dispatch
        do_POST = dispatch

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def stdio_parameters(url):
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "piapav_mcp"],
        env={"PIAPAV_GATEWAY_URL": url, "PIAPAV_API_KEY": GATEWAY_KEY},
    )


def test_stdio_polling_result_failure_and_key_revocation(capfd):
    async def run(url, state):
        async with stdio_client(stdio_parameters(url)) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as session:
                await session.initialize()
                discovery = await session.list_tools()
                assert {tool.name for tool in discovery.tools} == {
                    "start_analysis", "get_analysis", "list_analyses",
                }
                started = await session.call_tool("start_analysis", {
                    "name": "review", "repository_url": "https://github.com/pallets/click", "branch": "main",
                })
                assert not started.isError
                assert started.structuredContent["project_id"] == 42
                assert started.structuredContent["status"] == "pending"
                assert started.structuredContent["poll_after_seconds"] > 0
                pending = await session.call_tool("get_analysis", {"project_id": 42})
                assert pending.structuredContent["status"] == "pending"

                state["status"] = "completed"
                completed = await session.call_tool("get_analysis", {"project_id": 42})
                assert not completed.isError
                assert completed.structuredContent["result"] == REPORT
                assert "poll_after_seconds" not in completed.structuredContent

                state["status"] = "failed"
                failed = await session.call_tool("get_analysis", {"project_id": 42})
                assert not failed.isError
                assert failed.structuredContent["error"] == "Parser failed"
                assert failed.structuredContent["result"] is None
                listed = await session.call_tool("list_analyses", {})
                assert listed.structuredContent["total"] == 1
                assert listed.structuredContent["data"][0]["project_id"] == 42

                state["revoked"] = True
                revoked = await session.call_tool("get_analysis", {"project_id": 42})
                assert revoked.isError
                assert GATEWAY_KEY not in revoked.model_dump_json()
                # Authorization failure must not terminate the MCP session.
                assert len((await session.list_tools()).tools) == 3

    with fake_gateway() as (url, state):
        asyncio.run(run(url, state))
    assert sum(method == "POST" for method, *_ in state["requests"]) == 1
    for _, _, headers, _ in state["requests"]:
        assert headers["X-API-Key"] == GATEWAY_KEY
        assert "Authorization" not in headers
    captured = capfd.readouterr()
    assert GATEWAY_KEY not in captured.err
    assert "Failed to parse JSONRPC" not in captured.err


def test_stdio_uncertain_start_can_be_followed_by_listing():
    async def run(url):
        async with stdio_client(stdio_parameters(url)) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=10)) as session:
                await session.initialize()
                result = await session.call_tool("start_analysis", {
                    "name": "review", "repository_url": "https://github.com/pallets/click", "branch": "main",
                })
                assert result.isError
                assert "unknown" in result.content[0].text
                assert GATEWAY_KEY not in result.model_dump_json()
                listed = await session.call_tool("list_analyses", {})
                assert not listed.isError
                assert listed.structuredContent["data"][0]["project_id"] == 42

    with fake_gateway() as (url, state):
        state["start_status"] = 503
        asyncio.run(run(url))
    assert [method for method, *_ in state["requests"]] == ["POST", "GET"]


@pytest.mark.parametrize("credentials", [
    '{"synthetic-private-mcp-key":null}',
    '{"synthetic-private-mcp-key":"synthetic-private-gateway-key",',
])
def test_cli_invalid_credentials_never_print_secret_input(credentials):
    env = {key: value for key, value in os.environ.items() if not key.startswith("PIAPAV_")}
    env["PIAPAV_MCP_CREDENTIALS"] = credentials
    result = subprocess.run(
        [sys.executable, "-m", "piapav_mcp", "--transport", "streamable-http"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Invalid adapter configuration" in result.stderr
    assert "synthetic-private-mcp-key" not in result.stderr
    assert GATEWAY_KEY not in result.stderr
