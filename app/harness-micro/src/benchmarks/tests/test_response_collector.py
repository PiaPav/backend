import asyncio
from dataclasses import FrozenInstanceError, asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from benchmarks.runners.response_collector import ObservedConnector, ResponseCollector, ResponseObservation
from benchmarks.tests.test_direct_run import _Connector, _answer


def test_delegation_snapshot_and_malformed_metadata():
    class OddUsage:
        prompt_tokens = True
        completion_tokens = -1

        @property
        def total_tokens(self):
            raise ValueError("private metadata error")

    async def scenario():
        connector = _Connector("actual-model")
        collector = ResponseCollector()
        wrapped = ObservedConnector(connector, collector)
        marker = object()
        connector.connect = AsyncMock(return_value=marker)
        assert wrapped.analyzer_model == connector.analyzer_model
        assert await wrapped.connect("url", "key") is marker
        connector.connect.assert_awaited_once_with("url", "key")
        answer = _answer("aborted", content="private answer")
        odd = SimpleNamespace(choices=[SimpleNamespace(finish_reason="private reason")], usage=OddUsage())
        empty = SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens="1", total_tokens=0))
        connector.session.send_start = AsyncMock(return_value=answer)
        connector.session.send = AsyncMock(return_value=odd)
        connector.session.retry_send = AsyncMock(return_value=empty)
        connector.session.final_send = AsyncMock(return_value=None)
        connector.session.close = Mock(return_value=marker)
        session = await wrapped.create_session(23)
        messages, tools = [], []
        assert await session.send_start(messages, tools) is answer
        assert connector.session.send_start.await_args.kwargs["messages"] is messages
        assert connector.session.send_start.await_args.kwargs["tools"] is tools
        before = collector.snapshot()
        assert await session.send(messages) is odd
        assert await session.retry_send() is empty
        assert await session.final_send(messages) is None
        assert session.close() is marker
        assert await wrapped.close_session(23) is marker
        assert connector.closed == [23]
        assert connector.session.close.call_count == 2
        assert before == (ResponseObservation(1, "send_start", "aborted", 0, 0, 0),)
        assert collector.snapshot()[1:] == (
            ResponseObservation(2, "send", None, None, None, None),
            ResponseObservation(3, "retry_send", None, None, None, 0),
            ResponseObservation(4, "final_send", None, None, None, None),
        )
        with pytest.raises(FrozenInstanceError):
            before[0].order = 99
        assert set(asdict(before[0])) == {
            "order", "stage", "finish_reason", "prompt_tokens", "completion_tokens", "total_tokens",
        }
        assert "private" not in repr(collector.snapshot())

    asyncio.run(scenario())


def test_cancelled_and_failed_calls_do_not_record_or_change_return_order():
    async def scenario():
        started = asyncio.Event()
        error = RuntimeError("private provider error")

        async def blocked(messages, tools):
            started.set()
            await asyncio.Event().wait()

        connector = _Connector("actual-model")
        connector.session.send_start = blocked
        connector.session.retry_send = AsyncMock(side_effect=error)
        collector = ResponseCollector()
        session = await ObservedConnector(connector, collector).create_session(1)
        pending = asyncio.create_task(session.send_start([], []))
        await started.wait()
        await session.final_send([])
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        with pytest.raises(RuntimeError) as raised:
            await session.retry_send()
        assert raised.value is error
        assert collector.snapshot() == (ResponseObservation(1, "final_send", "stop", 0, 0, 0),)

    asyncio.run(scenario())
