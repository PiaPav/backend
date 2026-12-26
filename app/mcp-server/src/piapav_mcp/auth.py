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


class OAuthMiddleware:
    """OAuth resource server using RFC 7662 introspection at a trusted issuer."""

    def __init__(self, app, settings):
        self.app = app
        self.settings = settings
        self.metadata_path = "/.well-known/oauth-protected-resource/mcp"

    async def __call__(self, scope, receive, send):
        import httpx
        from urllib.parse import urlsplit

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        s = self.settings
        base = urlsplit(s.oauth_resource)
        metadata_url = f"{base.scheme}://{base.netloc}{self.metadata_path}"
        if scope["path"] in (self.metadata_path, "/.well-known/oauth-protected-resource") and scope["method"] == "GET":
            await JSONResponse({
                "resource": s.oauth_resource,
                "authorization_servers": [s.oauth_issuer],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["piapav"],
            })(scope, receive, send)
            return
        headers = [v for k, v in scope["headers"] if k.lower() == b"authorization"]
        challenge = f'Bearer resource_metadata="{metadata_url}", scope="piapav"'
        key = None
        if len(headers) == 1:
            parts = headers[0].split()
            if len(parts) == 2 and parts[0].lower() == b"bearer":
                try:
                    token = parts[1].decode("ascii")
                    async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
                        response = await client.post(s.oauth_introspection_url,
                            auth=(s.oauth_client_id, s.oauth_client_secret.get_secret_value()),
                            data={"token": token, "token_type_hint": "access_token"})
                        response.raise_for_status()
                        claims = response.json()
                    if isinstance(claims, dict):
                        aud = claims.get("aud")
                        scopes = claims.get("scope", "")
                        sub = claims.get("sub")
                        if (claims.get("active") is True and claims.get("iss") == s.oauth_issuer
                            and (aud == s.oauth_resource or isinstance(aud, list) and s.oauth_resource in aud)
                            and isinstance(scopes, str) and "piapav" in scopes.split()
                            and isinstance(sub, str)):
                            key = s.mcp_credentials.get(sub)
                except (httpx.HTTPError, ValueError, UnicodeError):
                    pass
        if key is None:
            await JSONResponse({"error": "OAuth authentication required"}, status_code=401,
                headers={"WWW-Authenticate": challenge})(scope, receive, send)
            return
        scope = dict(scope)
        scope["state"] = {**scope.get("state", {}), GATEWAY_KEY_STATE: key}
        await self.app(scope, receive, send)
