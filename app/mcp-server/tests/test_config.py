import pytest
from pydantic import SecretStr, ValidationError

from piapav_mcp.config import Settings, load_settings


def test_stdio_loads_explicit_environment_and_masks_secrets():
    settings = load_settings(environ={
        "PIAPAV_API_KEY": "gateway-private",
        "PIAPAV_GATEWAY_URL": "https://gateway.example/api/",
        "PIAPAV_START_TIMEOUT": "120",
    })
    assert settings.gateway_url == "https://gateway.example/api"
    assert settings.start_timeout == 120
    assert settings.api_key.get_secret_value() == "gateway-private"
    assert "gateway-private" not in repr(settings)


def test_http_requires_its_own_credentials_without_stdio_fallback():
    with pytest.raises(ValidationError):
        Settings(transport="streamable-http", api_key="gateway-private")
    settings = load_settings("streamable-http", environ={
        "PIAPAV_MCP_CREDENTIALS": '{"client-private":"gateway-private"}',
        "PIAPAV_MCP_HOST": "0.0.0.0",
        "PIAPAV_MCP_PORT": "8002",
        "PIAPAV_ALLOWED_HOSTS": "mcp.example.com,mcp.example.com:443",
        "PIAPAV_ALLOWED_ORIGINS": "https://mcp.example.com",
    }, port=8003)
    assert settings.mcp_credentials == {"client-private": SecretStr("gateway-private")}
    assert settings.host == "0.0.0.0"
    assert settings.port == 8003
    assert settings.allowed_hosts == ["mcp.example.com", "mcp.example.com:443"]
    assert "private" not in repr(settings)


@pytest.mark.parametrize("url", [
    "ftp://gateway.example", "http://user:password@gateway.example", "http:///",
    "http://gateway.example?token=private", "http://gateway.example#fragment",
    "http://gateway.example?", "http://gateway.example#",
])
def test_rejects_unsafe_gateway_urls(url):
    with pytest.raises(ValidationError):
        Settings(api_key="private", gateway_url=url)


@pytest.mark.parametrize("name,value", [
    ("request_timeout", 0), ("request_timeout", -1), ("request_timeout", float("inf")),
    ("start_timeout", float("nan")), ("poll_after_seconds", 0), ("port", 65536),
    ("api_key", ""), ("api_key", "secret\r\nheader:value"),
    ("allowed_hosts", []), ("allowed_hosts", ["*"]),
])
def test_rejects_invalid_settings(name, value):
    with pytest.raises(ValidationError):
        Settings.model_validate({"api_key": "private", name: value})


@pytest.mark.parametrize("credentials", [
    "[]", "{}", '{"client":""}', '{"":"gateway"}',
    '{"client":"first","client":"second"}', "not-json",
])
def test_rejects_bad_http_credentials(credentials):
    with pytest.raises(ValueError):
        load_settings("streamable-http", environ={"PIAPAV_MCP_CREDENTIALS": credentials})
