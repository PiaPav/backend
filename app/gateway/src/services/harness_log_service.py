from datetime import datetime

from sqlalchemy import select, func, distinct

from database.harness_datamanager import HarnessDataManager
from database.harness_logs import HarnessLogs
from models.harness_log_models import (
    LogFilters,
    RunFilters,
    HarnessLogData,
    HarnessRunData,
    HarnessLogListData,
    HarnessRunListData,
)
from models.harness_log_models import HarnessRawResponseData


class HarnessLogService:
    @staticmethod
    async def account_usage(unique_ids: list[int], start: datetime, end: datetime) -> dict[int, int]:
        if HarnessDataManager is None or not unique_ids:
            return {}
        query = select(HarnessLogs.unique_id, func.coalesce(func.sum(HarnessLogs.total_tokens), 0)).where(
            HarnessLogs.unique_id.in_(unique_ids), HarnessLogs.date >= start, HarnessLogs.date < end
        ).group_by(HarnessLogs.unique_id)
        async with HarnessDataManager.session() as session:
            result = await session.execute(query)
            return {int(unique_id): int(tokens) for unique_id, tokens in result.all()}

    @staticmethod
    async def get_logs(filters: LogFilters) -> HarnessLogListData:
        if HarnessDataManager is None:
            raise RuntimeError("Harness database is not configured")

        conditions = []

        if filters.id is not None:
            conditions.append(HarnessLogs.id == filters.id)

        if filters.unique_id is not None:
            conditions.append(HarnessLogs.unique_id == filters.unique_id)

        if filters.date_from is not None:
            conditions.append(HarnessLogs.date >= filters.date_from)

        if filters.date_to is not None:
            conditions.append(HarnessLogs.date <= filters.date_to)

        if filters.levels:
            conditions.append(HarnessLogs.type.in_(filters.levels))

        if filters.event:
            conditions.append(HarnessLogs.event.icontains(filters.event, autoescape=True))

        if filters.description:
            conditions.append(HarnessLogs.description.icontains(filters.description, autoescape=True))

        if filters.llm_model:
            conditions.append(HarnessLogs.llm_model == filters.llm_model)

        if filters.finish_reason:
            conditions.append(HarnessLogs.finish_reason == filters.finish_reason)

        for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
            column = getattr(HarnessLogs, field)
            min_value = getattr(filters, f"{field}_min")
            max_value = getattr(filters, f"{field}_max")

            if min_value is not None:
                conditions.append(column >= min_value)

            if max_value is not None:
                conditions.append(column <= max_value)

        sort_column = getattr(HarnessLogs, filters.sort)
        ordering = sort_column.asc() if filters.order == "asc" else sort_column.desc()
        ordering = ordering.nulls_last()

        offset = (filters.page - 1) * filters.limit

        count_query = select(func.count(HarnessLogs.id)).where(*conditions)
        data_query = select(HarnessLogs).where(*conditions).order_by(ordering, HarnessLogs.id.desc()).offset(offset).limit(filters.limit)

        async with HarnessDataManager.session() as session:
            total = await session.scalar(count_query)
            result = await session.execute(data_query)
            items = [HarnessLogData.model_validate(log) for log in result.scalars().all()]

        return HarnessLogListData(total=total, page=filters.page, limit=filters.limit, items=items)

    @staticmethod
    async def get_runs(filters: RunFilters) -> HarnessRunListData:
        if HarnessDataManager is None:
            raise RuntimeError("Harness database is not configured")

        log = HarnessLogs

        aggregation = select(
            log.unique_id.label("unique_id"),
            func.min(log.date).label("started_at"),
            func.max(log.date).label("finished_at"),
            func.extract("epoch", func.max(log.date) - func.min(log.date)).label("duration_seconds"),
            func.count(log.id).label("log_count"),
            func.count(log.llm_response_id).label("llm_calls"),
            func.count(log.id).filter(log.event == "Обработан вызов инструмента").label("tool_calls"),
            func.coalesce(func.sum(log.prompt_tokens), 0).label("prompt_tokens"),
            func.coalesce(func.sum(log.completion_tokens), 0).label("completion_tokens"),
            func.coalesce(func.sum(log.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(log.prompt_cache_hit_tokens), 0).label("prompt_cache_hit_tokens"),
            func.coalesce(func.sum(log.prompt_cache_miss_tokens), 0).label("prompt_cache_miss_tokens"),
            func.count(log.id).filter(log.type == "WARNING").label("warning_count"),
            func.count(log.id).filter(log.type.in_(["ERROR", "CRITICAL"])).label("error_count"),
            func.array_agg(distinct(log.llm_model)).filter(log.llm_model.is_not(None)).label("models"),
            func.bool_or(log.event == "Задача успешно завершена").label("completed"),
        ).group_by(log.unique_id)

        if filters.unique_id is not None:
            aggregation = aggregation.where(log.unique_id == filters.unique_id)

        if filters.llm_model:
            aggregation = aggregation.having(func.bool_or(log.llm_model == filters.llm_model))

        runs = aggregation.subquery()
        conditions = []

        if filters.date_from is not None:
            conditions.append(runs.c.started_at >= filters.date_from)

        if filters.date_to is not None:
            conditions.append(runs.c.started_at <= filters.date_to)

        if filters.has_errors is not None:
            conditions.append(runs.c.error_count > 0 if filters.has_errors else runs.c.error_count == 0)

        sort_column = runs.c[filters.sort]
        ordering = sort_column.asc() if filters.order == "asc" else sort_column.desc()

        offset = (filters.page - 1) * filters.limit

        last_event = select(log.event).where(log.unique_id == runs.c.unique_id).order_by(log.date.desc(), log.id.desc()).limit(1).correlate(runs).scalar_subquery()

        count_query = select(func.count()).select_from(runs).where(*conditions)
        data_query = select(runs, last_event.label("last_event")).where(*conditions).order_by(ordering, runs.c.unique_id.desc()).offset(offset).limit(filters.limit)

        async with HarnessDataManager.session() as session:
            total = await session.scalar(count_query)
            result = await session.execute(data_query)

            items = []

            for row in result.mappings():
                data = dict(row)

                hits = data["prompt_cache_hit_tokens"]
                misses = data["prompt_cache_miss_tokens"]
                cache_total = hits + misses

                data["cache_hit_rate"] = round(hits / cache_total * 100, 2) if cache_total else None
                data["models"] = data["models"] or []

                items.append(HarnessRunData.model_validate(data))

        return HarnessRunListData(total=total, page=filters.page, limit=filters.limit, items=items)

    @staticmethod
    async def get_raw_response(log_id: int) -> HarnessRawResponseData | None:
        if HarnessDataManager is None:
            raise RuntimeError("Harness database is not configured")

        query = select(HarnessLogs.id, HarnessLogs.raw_response).where(HarnessLogs.id == log_id)

        async with HarnessDataManager.session() as session:
            result = await session.execute(query)
            row = result.one_or_none()

        if row is None:
            return None

        return HarnessRawResponseData(id=row.id, raw_response=row.raw_response)
