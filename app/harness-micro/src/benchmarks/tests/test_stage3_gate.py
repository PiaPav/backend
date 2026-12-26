"""Offline regressions for the opt-in direct benchmark gate."""

import asyncio
import io
import json
import logging
from uuid import uuid4

import pytest

from benchmarks import runtime_telemetry
from benchmarks.benchmark_logs import LogEvidence, bind_log_task, protect_logs
from benchmarks.runners.direct_composition import _compose_direct
from benchmarks.runners.direct_input import prepare_direct_input
from benchmarks.runners.direct_run import execute_direct_run
from benchmarks.runtime_telemetry import RuntimeRecorder, RuntimeTelemetry
from benchmarks.stage3_gate import Stage3Gate, _EARLY_STOP, _FINAL
from benchmarks.tests.test_direct_run import _Connector, _answer, _spec, _staged
from core_server.logic import orchestrator
from response_models.models import FunctionCall, Prompt, Role, ToolCall
from utils.logger.custom_logger import CustomLogger


@pytest.fixture
def sinks(monkeypatch):
    stream, db_records = io.StringIO(), []
    logger = CustomLogger(f"stage3-test-{uuid4()}", stream=stream)
    monkeypatch.setattr(logger._db_handler, "emit", db_records.append)
    monkeypatch.setattr(orchestrator, "log", logger)
    return logger, stream, db_records


def _run(tmp_path, mutate=None, *, strict=True):
    bundle, resolved = _staged(tmp_path)
    directory = tmp_path / "runtime"
    directory.mkdir()
    prepared = prepare_direct_input(bundle, resolved, directory)
    connector = _Connector(resolved.analyzer_model)
    recorder = RuntimeRecorder(resolved.analyzer_model, resolved.tools, stage3=True, strict=strict)
    composition = _compose_direct(resolved, connector=connector, runtime=recorder)
    if mutate:
        mutate(composition, connector, recorder)
    envelope = asyncio.run(execute_direct_run(
        _spec(prepared), prepared, composition,
        _startup=lambda: composition.core.start(resolved.provider_url, "offline"),
    ))
    RuntimeTelemetry.model_validate(recorder.snapshot(envelope))
    return envelope, recorder, connector


def test_handled_tool_error_is_not_a_contract_violation(tmp_path, sinks):
    def mutate(_, connector, __):
        async def send_start(messages, tools):
            call = ToolCall(id="private-call-id", function=FunctionCall(name="GET-CONTENT", arguments="{"))
            return _answer("tool_calls", calls=[call], content="private provider content")

        connector.session.send_start = send_start

    envelope, recorder, connector = _run(tmp_path, mutate)
    assert envelope.status == "passed"
    assert recorder.tools[0]["status"] == "error"
    assert connector.session.tool_result[0].tool_call_id == "private-call-id"
    _, stream, db = sinks
    assert recorder.gate.logs.console["tool"] == recorder.gate.logs.quarantine["tool"] == 1
    assert '"status": "error"' in stream.getvalue()
    assert all(value not in stream.getvalue() for value in ("private-call-id", "private provider content", "offline-response"))
    assert db == []


@pytest.mark.parametrize("drift,check", [
    ("start", "stage3_start_profiles_budget"), ("schemas", "stage3_start_tool_schemas"),
    ("response_id", "stage3_tool_response_ids_payload"),
])
def test_checks_values_at_session_call_boundary(tmp_path, sinks, drift, check):
    def mutate(composition, _, __):
        validator = composition.validator
        if drift == "start":
            original = validator.create_start_messages
            validator.create_start_messages = lambda *args: original(*args[:-1], args[-1] + 1)
        elif drift == "schemas":
            original = validator.load_tools_models

            def tools():
                result = original()
                result[0].function.description = "wrong schema, same name"
                return result

            validator.load_tools_models = tools
        else:
            original = validator.create_tool_message
            validator.create_tool_message = lambda *args: original(*args).model_copy(update={"tool_call_id": "wrong"})

    envelope, _, connector = _run(tmp_path, mutate, strict=False)
    assert envelope.status == "failed" and connector.session.closed
    assert check in {item.name for item in envelope.checks if not item.passed}


@pytest.mark.parametrize("drift", ["empty", "changed", "extra"])
@pytest.mark.parametrize("provider_error", [False, True])
def test_final_packet_defect_survives_provider_error(tmp_path, sinks, drift, provider_error):
    def mutate(composition, connector, _):
        original = composition.orchestrator._finalize
        final_send = connector.session.final_send

        async def answer(messages):
            if provider_error:
                raise RuntimeError("provider failure")
            return await final_send(messages)

        async def finalize(session, unique_id, prior_messages=None):
            observed_send = session.final_send

            async def altered(messages):
                if drift == "empty":
                    messages = []
                elif drift == "changed":
                    messages = [*messages[:-1], Prompt(role=Role.system, content="different instruction")]
                else:
                    messages = [*messages, messages[-1]]
                return await observed_send(messages=messages)

            session.final_send = altered
            return await original(session, unique_id, prior_messages)

        connector.session.final_send = answer
        composition.orchestrator._finalize = finalize

    envelope, _, connector = _run(tmp_path, mutate)
    assert connector.session.closed and envelope.status == "failed"
    assert envelope.error.type == "stage3_contract_violation"
    assert "stage3_final_message_packet" in {check.name for check in envelope.checks}


def test_checks_counters_after_truncation(tmp_path, sinks, monkeypatch):
    monkeypatch.setattr(runtime_telemetry, "TRACE_LIMIT", 1)

    def mutate(composition, _, __):
        original = composition.orchestrator.run_loop

        async def run_loop(unique_id, *args):
            result = await original(unique_id, *args)
            composition.orchestrator.tasks[unique_id].current_iteration += composition.max_iterations
            return result

        composition.orchestrator.run_loop = run_loop

    envelope, recorder, _ = _run(tmp_path, mutate)
    assert len(recorder.operations) == 1 and recorder.operation_counts["close"] == 1
    assert envelope.status == "failed"
    assert {"stage3_runtime_limits", "stage3_runtime_counters"} <= {check.name for check in envelope.checks}


def test_duplicate_native_call_ids_fail_even_with_valid_results(tmp_path, sinks):
    def mutate(_, connector, __):
        original = connector.session.send_start

        async def repeated(*args, **kwargs):
            answer = await original(*args, **kwargs)
            calls = answer.choices[0].message.tool_calls
            calls.append(calls[0].model_copy())
            return answer

        connector.session.send_start = repeated

    envelope, _, _ = _run(tmp_path, mutate)
    assert envelope.status == "failed"
    assert "stage3_duplicate_tool_id" in {check.name for check in envelope.checks}


def test_retry_limit_is_per_request_chain_including_final_send():
    gate = Stage3Gate(strict=True)
    gate.retry_limit = 1
    gate.session = 4
    gate.returns.update(create=1, send_start=1)
    gate.attempts.update(send_start=1)
    gate.early_stop = True
    for stage, instruction in (("send", _EARLY_STOP), ("final_send", _FINAL)):
        gate.request(stage, (), {"messages": [Prompt(role=Role.system, content=instruction)]}, 4)
        gate.accepted(stage, "returned", "insufficient_system_resource")
        gate.request("retry_send", (), {}, 4)
        gate.accepted("retry_send", "returned", "stop")
    assert gate.attempts["retry_send"] == 2 and not gate.violations
    gate.request("retry_send", (), {}, 4)
    assert gate.violations == {"retry_limit"}


@pytest.mark.parametrize("strict,status", [(True, "infrastructure_error"), (False, "passed")])
def test_missing_sink_has_strict_only_effect(tmp_path, sinks, strict, status):
    logger, _, _ = sinks
    logger.base.removeHandler(logger._db_handler)
    envelope, _, _ = _run(tmp_path, strict=strict)
    assert envelope.status == status
    if strict:
        assert envelope.error.type == "stage3_observation_missing"


def test_missing_actual_required_event_fails(tmp_path, sinks, monkeypatch):
    logger, _, _ = sinks
    original = logger.info

    def info(**kwargs):
        if kwargs["event"] != "Запрошен финальный ответ":
            original(**kwargs)

    monkeypatch.setattr(logger, "info", info)
    envelope, _, _ = _run(tmp_path)
    assert envelope.status == "failed"
    assert "stage3_required_log_events" in {check.name for check in envelope.checks}


def test_original_infrastructure_error_is_not_replaced(tmp_path, sinks):
    logger, _, _ = sinks
    logger.base.removeHandler(logger._db_handler)

    def mutate(_, connector, __):
        async def broken(*args, **kwargs):
            raise RuntimeError("provider failure")

        connector.session.send_start = broken

    envelope, _, connector = _run(tmp_path, mutate)
    assert envelope.status == "infrastructure_error" and connector.session.closed
    assert envelope.error.type == "execution_boundary_error"


def test_logs_are_scoped_by_context_not_id_and_late_children_are_dropped(sinks):
    logger, stream, db = sinks
    evidence = LogEvidence()

    def emit(marker):
        logger.info(unique_id=7, event="Начат обмен с LLM", raw_response=marker,
                    description=json.dumps({"phase": "analysis", "secret": marker}))

    async def scenario():
        ready, release = asyncio.Event(), asyncio.Event()

        async def child():
            await release.wait()
            emit("late-marker")

        async def scoped():
            with protect_logs(logger, evidence):
                bind_log_task(7)
                emit("scoped-marker")
                task = asyncio.create_task(child())
                ready.set()
                await asyncio.sleep(0)
            release.set()
            await task

        task = asyncio.create_task(scoped())
        await ready.wait()
        emit("unscoped-marker")
        await task

    asyncio.run(scenario())
    assert evidence.console == evidence.quarantine == {"start": 1}
    assert [record.raw_response for record in db] == ["unscoped-marker"]
    output = stream.getvalue()
    assert "unscoped-marker" in output and "scoped-marker" not in output.replace("unscoped-marker", "")
    assert "late-marker" not in output


def test_console_threshold_filters_and_current_db_route(sinks):
    logger, stream, db = sinks
    console = next(h for h in logger.base.handlers if type(h) is logging.StreamHandler)
    evidence = LogEvidence()
    with protect_logs(logger, evidence):
        bind_log_task(7)
        console.setLevel(logging.WARNING)
        logger.info(unique_id=7, event="Начат обмен с LLM", description="", raw_response="private payload")
        console.setLevel(logging.INFO)
        console.addFilter(lambda _: False)
        logger.base.removeHandler(logger._db_handler)
        logger.info(unique_id=7, event="Начат обмен с LLM", description="", raw_response="private payload")

    assert evidence.console == {} and evidence.console_unavailable == {"start": 2}
    assert evidence.quarantine == evidence.quarantine_unavailable == {"start": 1}
    assert stream.getvalue() == "" and db == []
