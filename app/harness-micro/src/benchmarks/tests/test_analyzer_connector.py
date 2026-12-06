import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from benchmarks.config import load_config
from benchmarks.runners import analyzer_connector as module
from benchmarks.runners.run_configuration import resolve_run_configuration
from response_models.models import ModelResponse, Prompt, Role


def _reply(content="answer"):
    return {
        "id": "test", "object": "chat.completion", "created": 1, "model": "test",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {
            "role": "assistant", "content": content,
        }}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12,
                  "prompt_cache_hit_tokens": 4, "prompt_cache_miss_tokens": 5,
                  "prompt_tokens_details": {"cached_tokens": 4}},
    }


def _connector(handler):
    resolved = resolve_run_configuration(load_config(), "baseline")
    transport = httpx.MockTransport(handler)
    transport.aclose = AsyncMock()
    return resolved, transport, module.AnalyzerConnector(resolved, transport=transport)


def test_retry_replays_payload_and_usage_and_closes_transport(monkeypatch):
    requests = []

    async def handler(request):
        assert request.url.path.endswith("/beta/chat/completions")
        assert request.headers["authorization"] == "Bearer offline"
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            raise httpx.ReadTimeout("sensitive diagnostics")
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json=_reply("replacement" if len(requests) == 4 else "answer"))

    resolved, transport, connector = _connector(handler)
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)

    async def exercise():
        async with connector:
            await connector.connect(resolved.provider_url, "offline")
            session = await connector.create_session(1)
            answer = await session.send_start([Prompt(role=Role.user, content="start")], [])
            assert isinstance(answer, ModelResponse)
            assert answer.model_dump()["usage"] == _reply()["usage"]
            await session.retry_send()
            await session.final_send([Prompt(role=Role.user, content="finish")])
            assert await connector.close_session(1)
            with pytest.raises(module.AnalyzerConnectorError):
                await session.retry_send()
        await connector.aclose()
        transport.aclose.assert_awaited_once()

    asyncio.run(exercise())
    assert sleep.await_count == 2
    assert requests[0] == requests[1] == requests[2] == requests[3]
    assert requests[0]["model"] == resolved.analyzer_model
    assert "temperature" not in requests[0]
    assert requests[-1]["response_format"] == {"type": "json_object"}
    assert requests[-1]["messages"] == [
        {"role": "user", "content": "start"}, {"role": "assistant", "content": "replacement"},
        {"role": "user", "content": "finish"},
    ]
    assert module.analyzer_http_snapshot(connector) == {"http_attempts": 5, "http_retries": 2}
    assert module.analyzer_http_snapshot(object()) is None


@pytest.mark.parametrize("case", ["ordinary_4xx", "invalid_json", "empty_choices", "cancel", "exhausted"])
def test_retry_boundaries(case, monkeypatch):
    async def handler(request):
        if case == "cancel":
            raise asyncio.CancelledError
        if case == "ordinary_4xx":
            return httpx.Response(400, text="sensitive body")
        if case == "invalid_json":
            return httpx.Response(200, text="sensitive body")
        if case == "empty_choices":
            return httpx.Response(200, json={**_reply(), "choices": []})
        return httpx.Response(429, text="sensitive body")

    resolved, transport, connector = _connector(AsyncMock(side_effect=handler))
    sleep = AsyncMock()
    monkeypatch.setattr(module.asyncio, "sleep", sleep)

    async def exercise():
        async with connector:
            await connector.connect(resolved.provider_url, "offline")
            session = await connector.create_session(1)
            expected = asyncio.CancelledError if case == "cancel" else module.AnalyzerConnectorError
            with pytest.raises(expected) as info:
                await session.send_start([Prompt(role=Role.user, content="start")], [])
            assert "sensitive" not in str(info.value)

    asyncio.run(exercise())
    retries = resolved.limits.max_provider_retries if case == "exhausted" else 0
    assert module.analyzer_http_snapshot(connector) == {"http_attempts": 1 + retries, "http_retries": retries}
    assert sleep.await_count == retries
    transport.aclose.assert_awaited_once()
