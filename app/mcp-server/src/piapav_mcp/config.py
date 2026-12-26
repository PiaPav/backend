"""Explicit adapter configuration; no implicit loading of .env files."""

import json
import os
from collections.abc import Mapping
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


PositiveSeconds = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Transport = Literal["stdio", "streamable-http"]


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, extra="forbid")

    transport: Transport = "stdio"
    gateway_url: str = "http://localhost:8000"
    api_key: SecretStr | None = Field(default=None, repr=False)
    mcp_credentials: dict[str, SecretStr] = Field(default_factory=dict, repr=False)
    oauth_issuer: str | None = None
    oauth_resource: str | None = None
    oauth_introspection_url: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: SecretStr | None = Field(default=None, repr=False)
    request_timeout: PositiveSeconds = 30
    start_timeout: PositiveSeconds = 180
    poll_after_seconds: Annotated[int, Field(gt=0)] = 10
    host: str = "127.0.0.1"
    port: Annotated[int, Field(ge=1, le=65535)] = 8001
    allowed_hosts: list[str] = Field(default_factory=lambda: [
        "127.0.0.1:*", "localhost:*", "[::1]:*",
    ])
    allowed_origins: list[str] = Field(default_factory=lambda: [
        "http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*",
    ])

    @field_validator("gateway_url")
    @classmethod
    def validate_gateway_url(cls, value: str) -> str:
        try:
            url = httpx.URL(value)
        except httpx.InvalidURL:
            raise ValueError("Invalid Gateway URL") from None
        if (url.scheme not in {"http", "https"} or not url.host or url.userinfo
                or "?" in value or "#" in value):
            raise ValueError("Gateway URL must be HTTP(S), without credentials, query or fragment")
        return str(url).rstrip("/")

    @field_validator("api_key")
    @classmethod
    def validate_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            _validate_secret(value.get_secret_value())
        return value

    @field_validator("mcp_credentials")
    @classmethod
    def validate_credentials(cls, value: dict[str, SecretStr]) -> dict[str, SecretStr]:
        for client_key, gateway_key in value.items():
            _validate_secret(client_key)
            _validate_secret(gateway_key.get_secret_value())
        return value

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        if not value.strip() or any(char.isspace() for char in value):
            raise ValueError("Invalid listen host")
        return value

    @field_validator("allowed_hosts", "allowed_origins")
    @classmethod
    def validate_allowlist(cls, values: list[str]) -> list[str]:
        if not values or any(not item.strip() or item == "*" for item in values):
            raise ValueError("An explicit nonempty allowlist is required")
        return values

    @model_validator(mode="after")
    def validate_transport_credentials(self) -> "Settings":
        oauth = (self.oauth_issuer, self.oauth_resource, self.oauth_introspection_url,
                 self.oauth_client_id, self.oauth_client_secret)
        if any(v is not None for v in oauth):
            if self.transport != "streamable-http" or not all(oauth):
                raise ValueError("All OAuth settings are required in HTTP mode")
            for value in oauth[:3]:
                url = httpx.URL(value)
                if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
                    raise ValueError("OAuth URLs must be HTTPS without credentials, query or fragment")
            if not self.oauth_resource.endswith("/mcp"):
                raise ValueError("OAuth resource must end in /mcp")
        if self.transport == "stdio" and self.api_key is None:
            raise ValueError("PIAPAV_API_KEY is required for stdio")
        if self.transport == "streamable-http" and not self.mcp_credentials:
            raise ValueError("PIAPAV_MCP_CREDENTIALS is required for HTTP")
        return self


def _validate_secret(value: str) -> None:
    if not value or value != value.strip() or not value.isascii() or any(
        ord(char) < 33 or ord(char) == 127 for char in value
    ):
        raise ValueError("Keys must be nonempty ASCII strings without whitespace or control characters")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate credential identifiers")
        result[key] = value
    return result


def load_settings(
    transport: Transport = "stdio",
    environ: Mapping[str, str] | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> Settings:
    env = os.environ if environ is None else environ
    values: dict[str, object] = {"transport": transport}
    names = {
        "PIAPAV_OAUTH_ISSUER": "oauth_issuer",
        "PIAPAV_OAUTH_RESOURCE": "oauth_resource",
        "PIAPAV_OAUTH_INTROSPECTION_URL": "oauth_introspection_url",
        "PIAPAV_OAUTH_CLIENT_ID": "oauth_client_id",
        "PIAPAV_OAUTH_CLIENT_SECRET": "oauth_client_secret",
        "PIAPAV_GATEWAY_URL": "gateway_url",
        "PIAPAV_API_KEY": "api_key",
        "PIAPAV_REQUEST_TIMEOUT": "request_timeout",
        "PIAPAV_START_TIMEOUT": "start_timeout",
        "PIAPAV_POLL_AFTER_SECONDS": "poll_after_seconds",
        "PIAPAV_MCP_HOST": "host",
        "PIAPAV_MCP_PORT": "port",
    }
    for name, field in names.items():
        if name in env:
            values[field] = env[name]
    if "PIAPAV_MCP_CREDENTIALS" in env:
        values["mcp_credentials"] = json.loads(
            env["PIAPAV_MCP_CREDENTIALS"], object_pairs_hook=_unique_object,
        )
    for name, field in (
        ("PIAPAV_ALLOWED_HOSTS", "allowed_hosts"),
        ("PIAPAV_ALLOWED_ORIGINS", "allowed_origins"),
    ):
        if name in env:
            values[field] = [item.strip() for item in env[name].split(",")]
    if host is not None:
        values["host"] = host
    if port is not None:
        values["port"] = port
    return Settings.model_validate(values)
