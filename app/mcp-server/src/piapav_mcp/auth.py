"""Private HTTP integration authentication, separate from Gateway credentials."""

import hashlib
import secrets

from pydantic import SecretStr
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send


GATEWAY_KEY_STATE = "piapav_gateway_key"


class MCPKeyMiddleware:
    def __init__(self, app: ASGIApp, credentials: dict[str, SecretStr]):
        self.app = app
        self._credentials = [
            (hashlib.sha256(client_key.encode("ascii")).digest(), gateway_key)
            for client_key, gateway_key in credentials.items()
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        keys = [value for name, value in scope["headers"] if name.lower() == b"x-mcp-key"]
        gateway_key = None
        if len(keys) == 1:
            digest = hashlib.sha256(keys[0]).digest()
            for expected, candidate in self._credentials:
                if secrets.compare_digest(digest, expected):
                    gateway_key = candidate
        if gateway_key is None:
            response = JSONResponse({"error": "MCP authentication required"}, status_code=401)
            await response(scope, receive, send)
            return
        # A fresh state mapping is scoped to this request, not the SDK lifespan or a session.
        scope = dict(scope)
        scope["state"] = {**scope.get("state", {}), GATEWAY_KEY_STATE: gateway_key}
        await self.app(scope, receive, send)
