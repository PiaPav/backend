"""Intercept the actual Orchestrator LogRecord before sink dispatch.

Benchmark records are re-emitted to the console and quarantined in memory
instead of reaching DBHandler. Unscoped records follow normal dispatch.
"""

import json
import logging
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from threading import RLock

from utils.logger.custom_logger import DBHandler

_scope = ContextVar("benchmark_log_scope", default=None)
_lock = RLock()

EVENTS = {
    "Начат обмен с LLM": "start",
    "Получены вызовы инструментов": "calls",
    "Обработан вызов инструмента": "tool",
    "Запрошен финальный ответ": "final_request",
    "Финальный ответ принят": "final_accepted",
    "Повтор запроса к провайдеру": "retry",
    "Исчерпаны повторы запроса к провайдеру": "retry_exhausted",
    "Достигнут лимит вызовов инструментов": "budget",
    "Достигнут лимит итераций": "iterations",
    "Преждевременная остановка анализа": "early_stop",
    "Анализ завершён моделью": "stop",
    "Получен пустой список вызовов инструментов": "empty_calls",
    "Ошибка валидации финального ответа": "invalid_final",
    "Получен пустой финальный ответ": "empty_final",
    "Финальный ответ завершён нештатно": "abnormal_final",
    "Превышен лимит генерации": "length",
    "Сработал фильтр содержимого": "content_filter",
    "Генерация прервана": "aborted",
    "Неизвестная причина завершения генерации": "unknown_finish",
}
_NUMBERS = ("used", "limit", "attempt", "attempts", "tool_call_count",
            "serialized_utf8_size", "issues_count", "strengths_count")


class LogEvidence:
    def __init__(self):
        self.console = Counter()
        self.quarantine = Counter()
        self.expected = Counter()
        self.console_unavailable = Counter()
        self.quarantine_unavailable = Counter()
        self.console_available = self.quarantine_available = False
        self.task_id = None
        self.wrong_task = False
        self.active = False


def bind_log_task(task_id):
    scoped = _scope.get()
    if scoped is not None:
        scoped[0].task_id = task_id


@contextmanager
def protect_task_logs(logger):
    if _scope.get() is not None:
        yield
    else:
        with protect_logs(logger, LogEvidence()):
            yield


def _handlers(base):
    while base is not None:
        yield from base.handlers
        base = base.parent if base.propagate else None


def _intercept(record):
    scoped = _scope.get()
    if scoped is None:
        return True
    evidence, base = scoped
    if not evidence.active:
        return False  # A child task may retain the expired context.
    try:
        # Never format the source record (including args, extras or traceback).
        if type(record.msg) is not str or record.args:
            return False
        data = json.loads(record.msg)
        event = EVENTS.get(data.get("event"))
        if event is None:
            return False
        if evidence.task_id is None or type(data.get("unique_id")) is not int or data["unique_id"] != evidence.task_id:
            evidence.wrong_task = True
            return False
        try:
            metadata = json.loads(data.get("description", ""))
        except (TypeError, ValueError):
            metadata = {}
        safe = {"event": event}
        if type(metadata) is dict:
            for key in _NUMBERS:
                value = metadata.get(key)
                if type(value) is int and 0 <= value <= 2**63 - 1:
                    safe[key] = value
            phase = metadata.get("phase")
            if phase in ("analysis", "finalize"):
                safe["phase"] = phase
            status = metadata.get("status")
            if status in ("success", "error"):
                safe["status"] = status
        handlers = tuple(_handlers(base))
        # Count eligible routes blocked at the logger, not DB acceptance.
        # Never pass even a projected record to DB filters or handlers.
        if any(isinstance(h, DBHandler) and record.levelno >= h.level for h in handlers):
            evidence.quarantine[event] += 1
        else:
            evidence.quarantine_unavailable[event] += 1
        emitted = False
        for console in handlers:
            if type(console) is logging.StreamHandler and record.levelno >= console.level:
                clean = logging.LogRecord("Benchmark.Orchestrator", record.levelno, "", 0,
                                          json.dumps(safe), (), None)
                if console.handle(clean) is not False:
                    emitted = True
        (evidence.console if emitted else evidence.console_unavailable)[event] += 1
    except Exception:
        # Fail closed even if projection or the safe sink fails.
        evidence.console_available = evidence.quarantine_available = False
    return False


@contextmanager
def protect_logs(logger, evidence):
    base = getattr(logger, "base", None)
    if not isinstance(base, logging.Logger):
        yield
        return
    handlers = tuple(_handlers(base))
    enabled = base.isEnabledFor(logging.INFO)
    evidence.console_available = any(type(h) is logging.StreamHandler for h in handlers) and enabled
    evidence.quarantine_available = any(isinstance(h, DBHandler) for h in handlers) and enabled
    with _lock:
        if _intercept not in base.filters:
            base.addFilter(_intercept)
    evidence.active = True
    token = _scope.set((evidence, base))
    try:
        yield
    finally:
        evidence.active = False
        _scope.reset(token)
