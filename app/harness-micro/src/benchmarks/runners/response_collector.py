"""Observe connector/session boundaries, not the underlying provider transport."""

from dataclasses import dataclass
from typing import Literal

from llm_connector.interfaces.connector import AbstractLLMSession, LLMConnectorInterface
from response_models.models import FinishReasonType, ModelResponse, Prompt, ToolData, ToolResponse

ResponseStage = Literal["send_start", "send", "retry_send", "final_send"]
_FINISH_REASONS = {reason.value: reason.value for reason in FinishReasonType}


@dataclass(frozen=True, slots=True)
class ResponseObservation:
    order: int
    stage: ResponseStage
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None


def _read(obj: object, name: str) -> object:
    try:
        return getattr(obj, name, None)
    except Exception:
        return None


def _finish_reason(answer: object) -> str | None:
    choices = _read(answer, "choices")
    if type(choices) is not list and type(choices) is not tuple:
        return None
    try:
        choice = choices[0]
    except IndexError:
        return None
    reason = _read(choice, "finish_reason")
    if type(reason) is FinishReasonType:
        reason = reason.value
    return _FINISH_REASONS.get(reason) if type(reason) is str else None


def _tokens(usage: object, name: str) -> int | None:
    value = _read(usage, name)
    return value if type(value) is int and value >= 0 else None


class ResponseCollector:
    def __init__(self) -> None:
        self._claimed = False
        self._observations: list[ResponseObservation] = []

    def snapshot(self) -> tuple[ResponseObservation, ...]:
        return tuple(self._observations)

    def _claim(self) -> None:
        if self._claimed:
            raise ValueError("response collector is single-use")
        self._claimed = True

    def _record(self, stage: ResponseStage, answer: object) -> None:
        usage = _read(answer, "usage")
        self._observations.append(ResponseObservation(
            len(self._observations) + 1, stage, _finish_reason(answer),
            _tokens(usage, "prompt_tokens"), _tokens(usage, "completion_tokens"),
            _tokens(usage, "total_tokens"),
        ))


class _ObservedSession(AbstractLLMSession):
    def __init__(self, session: AbstractLLMSession, collector: ResponseCollector | None, runtime=None, session_id=None):
        self._session = session
        self._collector = collector
        self._runtime = runtime
        self._session_id = session_id

    async def _invoke(self, stage, **kwargs):
        def call():
            return getattr(self._session, stage)(**kwargs)

        answer = (await call() if self._runtime is None else await self._runtime.operation(
            stage, getattr(self._session, stage), _session_id=self._session_id, **kwargs))
        if self._collector is not None:
            self._collector._record(stage, answer)
        return answer

    async def send_start(self, messages: list[Prompt], tools: list[ToolData]) -> ModelResponse:
        return await self._invoke("send_start", messages=messages, tools=tools)

    async def send(self, messages: list[Prompt | ToolResponse]) -> ModelResponse:
        return await self._invoke("send", messages=messages)

    async def retry_send(self) -> ModelResponse:
        return await self._invoke("retry_send")

    async def final_send(self, messages: list[Prompt | ToolResponse]) -> ModelResponse:
        return await self._invoke("final_send", messages=messages)

    def close(self) -> bool:
        return self._session.close()


class ObservedConnector(LLMConnectorInterface):
    def __init__(self, connector: LLMConnectorInterface, collector: ResponseCollector | None, *, runtime=None):
        if not isinstance(connector, LLMConnectorInterface):
            raise TypeError("connector must implement LLMConnectorInterface")
        self._connector = connector
        self._collector = collector
        self._runtime = runtime

    @property
    def analyzer_model(self) -> str:
        return self._connector.analyzer_model

    async def connect(self, url, apikey):
        return await self._invoke("connect", "connect", url, apikey)

    async def create_session(self, unique_id: int) -> AbstractLLMSession:
        session = await self._invoke("create", "create_session", unique_id)
        if session is None or (self._collector is None and self._runtime is None):
            return session
        return _ObservedSession(session, self._collector, self._runtime, unique_id)

    async def close_session(self, session_id: int) -> bool:
        return await self._invoke("close", "close_session", session_id)

    async def _invoke(self, stage, name, *args):
        method = getattr(self._connector, name)
        if self._runtime is None:
            return await method(*args)
        return await self._runtime.operation(stage, method, *args)
