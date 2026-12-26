from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated


MAX_API_KEY_LIFETIME_DAYS = 365


class ApiKeyStatus(StrEnum):
    ACTIVE = "ACTIVE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class ApiKeyCreateData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    expires_in_days: int = Field(ge=1, le=MAX_API_KEY_LIFETIME_DAYS)


class ApiKeyData(BaseModel):
    id: int
    account_id: int
    name: str
    key_prefix: str
    created_at: datetime
    expires_at: datetime
    last_used_at: datetime | None
    revoked_at: datetime | None
    status: ApiKeyStatus
    project_ids: list[int] = Field(default_factory=list)


class ApiKeyCreatedData(ApiKeyData):
    key: str


class ApiKeyListData(BaseModel):
    total: int
    items: list[ApiKeyData]