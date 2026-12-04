from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
SortOrder = Literal["asc", "desc"]
LogSort = Literal[
    "id", "unique_id", "date", "created_at", "type", "event", "llm_model", "finish_reason", "prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens"]
RunSort = Literal[
    "unique_id", "started_at", "finished_at", "duration_seconds", "log_count", "llm_calls", "tool_calls", "prompt_tokens", "completion_tokens", "total_tokens", "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "warning_count", "error_count"]


class Pagination(BaseModel):
    page: int = Field(default=1, ge=1)
    limit: int = Field(default=50, ge=1, le=200)


class LogFilters(Pagination):
    id: int | None = None
    unique_id: int | None = Field(default=None, ge=-(2 ** 63), le=2 ** 63 - 1)
    date_from: datetime | None = None
    date_to: datetime | None = None
    levels: list[LogLevel] = Field(default_factory=list)
    event: str | None = None
    description: str | None = None
    llm_model: str | None = None
    finish_reason: str | None = None
    prompt_tokens_min: int | None = Field(default=None, ge=0)
    prompt_tokens_max: int | None = Field(default=None, ge=0)
    completion_tokens_min: int | None = Field(default=None, ge=0)
    completion_tokens_max: int | None = Field(default=None, ge=0)
    total_tokens_min: int | None = Field(default=None, ge=0)
    total_tokens_max: int | None = Field(default=None, ge=0)
    sort: LogSort = "date"
    order: SortOrder = "desc"


class RunFilters(Pagination):
    unique_id: int | None = Field(default=None, ge=-(2 ** 63), le=2 ** 63 - 1)
    date_from: datetime | None = None
    date_to: datetime | None = None
    llm_model: str | None = None
    has_errors: bool | None = None
    sort: RunSort = "started_at"
    order: SortOrder = "desc"


class HarnessLogData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    unique_id: str
    date: datetime
    created_at: datetime
    type: str
    event: str
    description: str
    llm_model: str | None
    llm_response_id: str | None
    finish_reason: str | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    prompt_cache_hit_tokens: int | None
    prompt_cache_miss_tokens: int | None

    @field_validator("unique_id", mode="before")
    @classmethod
    def serialize_unique_id(cls, value):
        return str(value)


class HarnessRunData(BaseModel):
    unique_id: str
    started_at: datetime
    finished_at: datetime
    duration_seconds: float
    log_count: int
    llm_calls: int
    tool_calls: int
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    prompt_cache_hit_tokens: int
    prompt_cache_miss_tokens: int
    cache_hit_rate: float | None
    warning_count: int
    error_count: int
    models: list[str]
    last_event: str
    completed: bool

    @field_validator("unique_id", mode="before")
    @classmethod
    def serialize_unique_id(cls, value):
        return str(value)


class HarnessLogListData(BaseModel):
    total: int
    page: int
    limit: int
    items: list[HarnessLogData]


class HarnessRunListData(BaseModel):
    total: int
    page: int
    limit: int
    items: list[HarnessRunData]


class HarnessRawResponseData(BaseModel):
    id: int
    raw_response: str | None
