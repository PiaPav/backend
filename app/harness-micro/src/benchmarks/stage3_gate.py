"""In-memory contract checks at the direct benchmark boundaries."""

import hashlib
import json
from collections import Counter

from benchmarks.benchmark_logs import LogEvidence
from response_models.models import Prompt, Role, ToolData, ToolResponse
from tools_engine.models.tool_result import ToolResult

_EARLY_STOP = "Перед финальным ответом подтверди гипотезы с помощью инструментов."
_FINAL = ("Анализ завершён. Сформируй итоговый отчёт в соответствии с JSON-контрактом. "
          "Используй только полученные данные. Не вызывай инструменты. Верни исключительно JSON.")


def digest(text):
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()


def schema_contract(tools):
    if type(tools) is not list or any(type(tool) is not ToolData for tool in tools):
        return None
    return {tool.function.name: digest(json.dumps(tool.model_dump(mode="json"), sort_keys=True))
            for tool in tools} if len({tool.function.name for tool in tools}) == len(tools) else None


class Stage3Gate:
    def __init__(self, *, strict):
        self.strict = strict
        self.logs = LogEvidence()
        self.violations = set()
        self.missing = set()
        self.attempts = Counter()
        self.returns = Counter()
        self.iterations = self.retries = self.executed = self.skipped = 0
        self.session = None
        self.start_contract = None
        self.pending = None
        self.call_ids = set()
        self.batch = None
        self.active_batch = None
        self.result_digests = []
        self.last_reason = None
        self.final_phase = False
        self.final_finish = None
        self.early_stop = False

    def bind(self, composition, startup):
        self.graph_id = composition.graph_profile_id
        self.metrics_id = composition.metrics_profile_id
        self.budget = composition.tool_budget
        self.iteration_limit = composition.max_iterations
        self.retry_limit = composition.max_provider_retries
        self.context_limit = composition.max_start_context_size
        self.allowed = frozenset(composition.tools)
        self.startup = startup

    def check(self, condition, code):
        if not condition:
            self.violations.add(code)

    def request(self, stage, args, kwargs, session_id):
        self.attempts[stage] += 1
        if stage == "connect":
            self.check(self.attempts[stage] == 1 and not self.attempts["create"], "lifecycle")
            return
        if stage == "create":
            self.session = args[0]
            self.check(self.attempts[stage] == 1 and self.session == self.logs.task_id
                       and (not self.startup or self.returns["connect"] == 1), "lifecycle")
            return
        if stage == "close":
            self.check(self.returns["create"] == 1 and self.attempts[stage] == 1
                       and args[0] == self.session, "lifecycle")
            return
        self.check(self.returns["create"] == 1 and not self.attempts["close"]
                   and self.session == session_id, "lifecycle")
        if stage == "retry_send":
            self.retries += 1
            self.check(self.last_reason == "insufficient_system_resource"
                       and self.retries <= self.retry_limit, "retry_limit")
            return
        self.retries = 0
        self.check(self.attempts["send_start"] == 1 and not self.final_phase, "lifecycle")
        if stage == "send_start":
            messages = kwargs.get("messages")
            if self.start_contract is None:
                self.missing.add("start_contract")
            else:
                expected, schemas = self.start_contract
                self.check(type(messages) is list and len(messages) == 2 and all(
                    type(message) is Prompt and message.role == Role.system and type(message.content) is str
                    for message in messages) and tuple(digest(m.content) for m in messages) == expected,
                    "start_profiles_budget")
                self.check(schema_contract(kwargs.get("tools")) == schemas, "start_tool_schemas")
            if type(messages) is list and all(type(m) is Prompt and (m.content is None or type(m.content) is str)
                                               for m in messages):
                self.check(sum(len((m.content or "").encode("utf-8")) for m in messages)
                           <= self.context_limit, "start_context_limit")
            self.logs.expected["start"] += 1
        else:
            self.check(self.returns["send_start"] == 1, "lifecycle")
            messages = kwargs.get("messages")
            expected = [(Role.tool, *row) for row in self.pending or []]
            if stage == "final_send":
                expected.append((Role.system, digest(_FINAL)))
            elif self.early_stop:
                expected.append((Role.system, digest(_EARLY_STOP)))
            actual = []
            if type(messages) is list:
                for message in messages:
                    if (type(message) is ToolResponse and message.role == Role.tool
                            and type(message.content) is str and type(message.tool_call_id) is str):
                        actual.append((Role.tool, digest(message.tool_call_id), digest(message.content)))
                    elif type(message) is Prompt and message.role == Role.system and type(message.content) is str:
                        actual.append((Role.system, digest(message.content)))
                    else:
                        actual.append(None)
            self.check(type(messages) is list and actual == expected and bool(expected),
                       "final_message_packet" if stage == "final_send" else "send_message_packet")
            self.check([row[1:] for row in actual if row and row[0] == Role.tool] == (self.pending or []),
                       "tool_response_ids_payload")
            self.pending = None
            self.early_stop = False
            if stage == "final_send":
                self.final_phase = True

    def accepted(self, stage, outcome, reason):
        if outcome != "returned":
            return
        self.returns[stage] += 1
        if stage in {"send_start", "send", "retry_send", "final_send"}:
            self.last_reason = reason

    def analysis(self, choice):
        self.iterations += 1
        self.early_stop = (choice.finish_reason == "stop" and not self.executed
                           and self.iterations < self.iteration_limit)
        self.check(self.iterations <= self.iteration_limit, "iteration_limit")
        calls = choice.message.tool_calls or []
        self.batch = self.call_contract(calls) if calls else None
        if choice.finish_reason == "tool_calls":
            self.logs.expected["calls" if calls else "empty_calls"] += 1
        elif choice.finish_reason == "stop":
            self.logs.expected["early_stop" if not self.executed and self.iterations < self.iteration_limit else "stop"] += 1
            self.check(not calls, "native_tool_call")

    def call_contract(self, calls):
        signatures = []
        for call in calls:
            valid = (getattr(call, "type", None) == "function" and type(call.id) is str
                     and bool(call.id.strip()) and call.function.name in self.allowed
                     and type(call.function.arguments) is str)
            self.check(valid, "native_tool_call")
            signatures.append((digest(call.id) if type(call.id) is str else None,
                               digest(call.function.name) if isinstance(call.function.name, str) else None,
                               digest(call.function.arguments) if type(call.function.arguments) is str else None))
        return signatures

    def begin_batch(self, calls):
        contract = self.call_contract(calls)
        self.check(self.batch == contract and self.pending is None, "tool_batch")
        self.batch = None
        self.active_batch = contract
        ids = [row[0] for row in contract]
        for key in ids:
            self.check(key not in self.call_ids, "duplicate_tool_id")
            self.call_ids.add(key)
        self.result_digests = []
        self.pending = []
        return ids

    def end_batch(self, ids):
        self.check(len(ids) == len(self.result_digests), "tool_batch_count")
        self.pending = list(zip(ids, self.result_digests))
        self.active_batch = None
        self.logs.expected["tool"] += len(ids)

    def engine_request(self, name, arguments):
        index = len(self.result_digests)
        self.check(self.active_batch is not None and index < len(self.active_batch)
                   and isinstance(name, str) and type(arguments) is str
                   and self.active_batch[index][1:] == (digest(name), digest(arguments)), "tool_dispatch")

    def tool(self, status, result):
        if status == "budget_skipped":
            self.check(self.executed == self.budget, "tool_budget")
            self.skipped += 1
        else:
            self.executed += 1
            self.check(self.executed <= self.budget, "tool_budget")
            self.check(status in {"success", "error", "cancelled", "raised"}, "native_tool_result")
        if status in {"success", "error", "budget_skipped"}:
            self.check(isinstance(result, ToolResult), "native_tool_result")
        if isinstance(result, ToolResult):
            self.result_digests.append(digest(result.to_json()))

    def finalizing(self, reason):
        self.logs.expected["final_request"] += 1
        self.check(self.logs.expected["final_request"] == 1 and reason != "unclassified", "finalization")
        if reason in {"tool_budget", "tool_budget_and_iteration_limit"}:
            self.logs.expected["budget"] += 1
        if reason in {"iteration_limit", "tool_budget_and_iteration_limit", "stop_at_iteration_limit"}:
            self.logs.expected["iterations"] += 1

    def verdict(self, status, recorder):
        self.check(not self.logs.wrong_task, "log_task_scope")
        if status == "infrastructure_error":
            # An interrupted run cannot prove missing end-of-run evidence, but
            # a violation already witnessed at a boundary remains a failure.
            return "failed" if self.violations else None
        self.check(recorder.tool_calls_used <= self.budget and recorder.iterations <= self.iteration_limit,
                   "runtime_limits")
        self.check(recorder.iterations == self.iterations
                   and recorder.tool_calls_used == self.executed
                   and recorder.budget_skips == self.skipped
                   and recorder.operation_counts == self.attempts, "runtime_counters")
        if status == "passed":
            for stage in (("connect",) if self.startup else ()) + ("create", "send_start", "final_send", "close"):
                if not self.attempts[stage]:
                    self.missing.add(stage)
                else:
                    self.check(self.returns[stage] == 1, "lifecycle")
            if self.attempts["final_send"]:
                if self.final_finish is None or recorder.finalization_reason is None:
                    self.missing.add("finalization")
                else:
                    self.check(self.final_finish == "stop" and self.last_reason == "stop"
                               and self.pending is None and self.batch is None, "finalization")
            self.logs.expected["final_accepted"] += 1
        self.logs.expected["retry"] += self.attempts["retry_send"]
        for available, counts, unavailable in (
            (self.logs.console_available, self.logs.console, self.logs.console_unavailable),
            (self.logs.quarantine_available, self.logs.quarantine, self.logs.quarantine_unavailable),
        ):
            if available or counts:
                self.check(self.logs.expected <= counts + unavailable, "required_log_events")
            if not self.logs.expected <= counts:
                self.missing.add("log_sinks")
        if self.violations:
            return "failed"
        if status == "passed" and self.strict and self.missing:
            return "infrastructure_error"
        return None
