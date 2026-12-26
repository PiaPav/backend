import datetime

from sqlalchemy import BigInteger, DateTime, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class HarnessBase(DeclarativeBase):
    """Отдельная metadata для таблиц харнесса."""
    pass


class HarnessLogs(HarnessBase):
    """ORM-модель логов харнесса для чтения."""

    __tablename__ = "harness_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    unique_id: Mapped[int] = mapped_column(BigInteger)
    date: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True))
    type: Mapped[str] = mapped_column(String(16))
    event: Mapped[str] = mapped_column(String(256))
    description: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=False))

    # LLM response metadata
    llm_model: Mapped[str | None] = mapped_column(String(64))
    llm_response_id: Mapped[str | None] = mapped_column(String(128))
    finish_reason: Mapped[str | None] = mapped_column(String(64))

    # LLM token usage
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    prompt_cache_hit_tokens: Mapped[int | None] = mapped_column(Integer)
    prompt_cache_miss_tokens: Mapped[int | None] = mapped_column(Integer)
    raw_response: Mapped[str | None] = mapped_column(Text, nullable=True, deferred=True)