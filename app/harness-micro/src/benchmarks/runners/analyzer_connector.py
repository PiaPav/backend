"""Run-scoped, non-streaming analyzer client for the benchmark runner."""

import asyncio

import httpx
from pydantic import ConfigDict, ValidationError

from benchmarks.runners.run_configuration import ResolvedRunConfiguration, validate_effective_configuration
from llm_connector.interfaces.connector import AbstractLLMSession, LLMConnectorInterface
from response_models.models import FinishReasonType, ModelResponse, ModelUsage, Prompt, Role, ToolData, ToolResponse

__all__ = ["AnalyzerConnector", "AnalyzerConnectorError", "analyzer_http_snapshot"]

_TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_IO = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)


class AnalyzerConnectorError(RuntimeError):
    """Provider errors with diagnostics safe to expose in benchmark results."""


class _ProviderUsage(ModelUsage):
    model_config = ConfigDict(extra="allow")


class _ProviderResponse(ModelResponse):
    usage: _ProviderUsage


class AnalyzerConnector(LLMConnectorInterface):
    """One instance per run; own the transport, including an injected transport.

    Use as an async context manager around the run, or await aclose() in finally.
    The runner supplies credentials through connect; construction performs no I/O.
    """

    def __init__(self, resolved: ResolvedRunConfiguration, *, transport: httpx.AsyncBaseTransport | None = None):
        validate_effective_configuration(resolved)
        self._model = resolved.analyzer_model
        self._url = resolved.provider_url
        self._temperature = resolved.temperature
        self._timeout = resolved.limits.timeout_seconds
        self._max_retries = resolved.limits.max_provider_retries
        self._transport = transport
        self._sessions: dict[int, _AnalyzerSession] = {}
        self._send_request = None
        self._closed = False
        self._attempts = 0
        self._retries = 0

    @property
    def analyzer_model(self) -> str:
        return self._model

    def _validate_configuration(self, resolved: ResolvedRunConfiguration) -> None:
        if (self._model, self._url, self._temperature, self._timeout, self._max_retries) != (
            resolved.analyzer_model, resolved.provider_url, resolved.temperature,
            resolved.limits.timeout_seconds, resolved.limits.max_provider_retries,
        ):
            raise ValueError("Managed analyzer settings do not match benchmark configuration")

    async def __aenter__(self) -> "AnalyzerConnector":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            await self.aclose()
        except AnalyzerConnectorError:
            if exc is None:
                raise

    async def connect(self, url, apikey):
        if self._closed or self._send_request is not None:
            raise AnalyzerConnectorError("Analyzer connector is closed or already connected")
        if url != self._url:
            raise AnalyzerConnectorError("Analyzer endpoint does not match configuration")
        try:
            endpoint = httpx.URL(url)
            if (endpoint.scheme not in {"http", "https"} or not endpoint.host or endpoint.userinfo
                    or endpoint.query or endpoint.fragment):
                raise ValueError
            endpoint = endpoint.copy_with(path=endpoint.path.rstrip("/") + "/chat/completions")
            headers = httpx.Headers({"Authorization": f"Bearer {apikey}", "Accept": "application/json"})
        except (ValueError, httpx.InvalidURL):
            raise AnalyzerConnectorError("Invalid analyzer connection settings") from None

        if self._transport is None:
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        transport = self._transport
        timeout = httpx.Timeout(self._timeout).as_dict()

        async def send(payload):
            # Use the public transport API directly: AsyncClient emits the request URL at INFO.
            request = httpx.Request("POST", endpoint, headers=headers, json=payload,
                                    extensions={"timeout": timeout})
            response = await transport.handle_async_request(request)
            try:
                if 200 <= response.status_code < 300:
                    await response.aread()
                return response
            finally:
                await response.aclose()

        self._send_request = send

    async def create_session(self, unique_id: int) -> AbstractLLMSession:
        if self._send_request is None or unique_id in self._sessions:
            raise AnalyzerConnectorError("Cannot open analyzer session")
        session = _AnalyzerSession(self)
        self._sessions[unique_id] = session
        return session

    async def close_session(self, session_id: int) -> bool:
        session = self._sessions.pop(session_id, None)
        return session.close() if session is not None else False

    async def aclose(self) -> None:
        self._closed = True
        self._send_request = None
        for session in self._sessions.values():
            session.close()
        self._sessions.clear()
        if self._transport is not None:
            try:
                await self._transport.aclose()
            except Exception:
                raise AnalyzerConnectorError("Analyzer HTTP transport close failed") from None
            self._transport = None

    def http_snapshot(self) -> dict[str, int]:
        return {"http_attempts": self._attempts, "http_retries": self._retries}

    async def _complete(self, payload: dict) -> ModelResponse:
        send = self._send_request
        if send is None:
            raise AnalyzerConnectorError("Analyzer connector is not connected")
        for attempt in range(self._max_retries + 1):
            if attempt:
                await asyncio.sleep(min(2.0, 0.25 * 2 ** min(attempt - 1, 3)))
                if self._send_request is None:
                    raise AnalyzerConnectorError("Analyzer connector is closed")
                self._retries += 1
            self._attempts += 1
            try:
                response = await send(payload)
            except _TRANSIENT_IO:
                if attempt < self._max_retries:
                    continue
                raise AnalyzerConnectorError("Analyzer HTTP transport retries exhausted") from None
            except (httpx.HTTPError, ValueError):
                raise AnalyzerConnectorError("Analyzer HTTP request failed") from None

            status = response.status_code
            if status in _TRANSIENT_STATUS and attempt < self._max_retries:
                continue
            if not 200 <= status < 300:
                raise AnalyzerConnectorError(f"Analyzer HTTP status {status}")
            try:
                answer = _ProviderResponse.model_validate(response.json())
                if not answer.choices or answer.choices[0].message.role != Role.assistant:
                    raise ValueError
            except (ValidationError, ValueError):
                raise AnalyzerConnectorError("Invalid analyzer response") from None
            return answer
        raise AssertionError("Unreachable analyzer retry state")


def analyzer_http_snapshot(connector: object) -> dict[str, int] | None:
    """Snapshot the original connector, not its wrapper; external connectors are unobserved (None)."""
    return connector.http_snapshot() if isinstance(connector, AnalyzerConnector) else None


class _AnalyzerSession(AbstractLLMSession):
    def __init__(self, connector: AnalyzerConnector):
        self._connector = connector
        self._history: list[dict] = []
        self._tools: list[dict] = []
        self._last_request: dict | None = None
        self._closed = False
        self._lock = asyncio.Lock()

    def close(self) -> bool:
        self._closed = True
        self._history.clear()
        self._tools.clear()
        self._last_request = None
        return True

    async def send_start(self, messages: list[Prompt], tools: list[ToolData]) -> ModelResponse:
        async with self._lock:
            if self._last_request is not None:
                raise AnalyzerConnectorError("Analyzer session already started")
            self._tools = [tool.model_dump(mode="json", exclude_none=True) for tool in tools]
            return await self._send(messages)

    async def send(self, messages: list[Prompt | ToolResponse]) -> ModelResponse:
        async with self._lock:
            return await self._send(messages)

    async def final_send(self, messages: list[Prompt | ToolResponse]) -> ModelResponse:
        async with self._lock:
            return await self._send(messages, final=True)

    async def retry_send(self) -> ModelResponse:
        async with self._lock:
            if self._last_request is None:
                raise AnalyzerConnectorError("No analyzer request to retry")
            return await self._execute(self._last_request)

    async def _send(self, messages, *, final=False) -> ModelResponse:
        connector = self._connector
        payload = {
            "model": connector.analyzer_model,
            "messages": self._history + [message.model_dump(mode="json", exclude_none=True) for message in messages],
            "stream": False,
        }
        if connector._temperature is not None:
            payload["temperature"] = connector._temperature
        if final:
            payload["response_format"] = {"type": "json_object"}
        elif self._tools:
            payload.update(tools=self._tools, tool_choice="auto")
        return await self._execute(payload)

    async def _execute(self, payload: dict) -> ModelResponse:
        if self._closed:
            raise AnalyzerConnectorError("Analyzer session is closed")
        self._last_request = payload
        answer = await self._connector._complete(payload)
        if self._closed:
            raise AnalyzerConnectorError("Analyzer session is closed")
        choice = answer.choices[0]
        self._history = list(payload["messages"])
        if choice.finish_reason != FinishReasonType.insufficient_system_resource:
            self._history.append(choice.message.model_dump(mode="json", exclude_none=True))
        return answer
