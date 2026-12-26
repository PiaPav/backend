"""MCP tool definitions and transport construction."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import SecretStr
from starlette.types import ASGIApp

from piapav_mcp.auth import GATEWAY_KEY_STATE, MCPKeyMiddleware, OAuthMiddleware
from piapav_mcp.config import Settings
from piapav_mcp.gateway_client import GatewayClient
from piapav_mcp.models import BranchName, ProjectId, ProjectName, RepositoryUrl


def create_server(
    settings: Settings,
    *,
    gateway_transport: httpx.AsyncBaseTransport | None = None,
) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[GatewayClient]:
        async with httpx.AsyncClient(
            transport=gateway_transport, follow_redirects=False, trust_env=False,
        ) as client:
            yield GatewayClient(client, settings)

    server = FastMCP(
        "PiaPav",
        instructions=(
            "Start a repository analysis with start_analysis, preserve project_id, then call get_analysis "
            "until status is completed or failed. pending is not an error. poll_after_seconds is a polling "
            "hint, not a scheduled callback. Do not automatically repeat start_analysis after a timeout."
        ),
        host=settings.host, port=settings.port,
        streamable_http_path="/mcp", stateless_http=True, json_response=True,
        lifespan=lifespan,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=settings.allowed_hosts,
            allowed_origins=settings.allowed_origins,
        ),
    )

    def credentials(ctx: Context) -> SecretStr:
        if settings.transport == "stdio":
            if settings.api_key is not None:
                return settings.api_key
        else:
            request = ctx.request_context.request
            if request is not None:
                key = getattr(request.state, GATEWAY_KEY_STATE, None)
                if isinstance(key, SecretStr):
                    return key
        raise ToolError("Integration credentials are unavailable.")

    @server.tool(annotations=ToolAnnotations(
        readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True,
    ))
    async def start_analysis(
        name: ProjectName, repository_url: RepositoryUrl, branch: BranchName, ctx: Context,
    ) -> dict[str, Any]:
        """Start asynchronous analysis of a public GitHub repository and return project_id.

        Gateway downloads the branch before accepting the request; analysis continues afterwards.
        If pending, poll get_analysis using project_id and poll_after_seconds. A timeout does not
        cancel analysis: check list_analyses before creating another request to avoid duplicates.
        """
        client: GatewayClient = ctx.request_context.lifespan_context
        return await client.start_analysis(credentials(ctx), name, repository_url, branch)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True))
    async def get_analysis(project_id: ProjectId, ctx: Context) -> dict[str, Any]:
        """Read analysis status and result by project_id for the authenticated account.

        pending: check again after poll_after_seconds; completed: use result; failed: inspect error.
        This call does not wait for completion and does not schedule another check.
        """
        client: GatewayClient = ctx.request_context.lifespan_context
        return await client.get_analysis(credentials(ctx), project_id)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True))
    async def list_analyses(ctx: Context) -> dict[str, Any]:
        """List analyses of the authenticated account, including identifiers and current status.

        Use get_analysis to retrieve a full result. After an uncertain start, inspect this list
        before creating another analysis. API keys currently have access to the whole account.
        """
        client: GatewayClient = ctx.request_context.lifespan_context
        return await client.list_analyses(credentials(ctx))

    return server


def create_http_app(server: FastMCP, settings: Settings) -> ASGIApp:
    if settings.transport != "streamable-http":
        raise ValueError("HTTP application requires streamable-http settings")
    app = server.streamable_http_app()
    if settings.oauth_issuer:
        return OAuthMiddleware(app, settings)
    return MCPKeyMiddleware(app, settings.mcp_credentials)
