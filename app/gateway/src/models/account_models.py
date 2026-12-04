from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Optional

from models.account_role import AccountRole
from pydantic import BaseModel


class AccountFullData(BaseModel):
    id: int
    name: str
    surname: str
    login: str
    email: str | None
    role: AccountRole = AccountRole.USER


class AccountData(BaseModel):
    id: int
    name: str
    surname: str
    role: AccountRole = AccountRole.USER


@dataclass
class AccountEncodeData:
    id: int
    name: str
    surname: str
    startDate: datetime
    endDate: datetime
    role: AccountRole = AccountRole.USER


class AccountCreateData(BaseModel):
    name: str
    surname: str
    login: str
    hashed_password: str


class AccountPatchData(BaseModel):
    name: Optional[str]
    surname: Optional[str]


class VerifyEmailType(Enum):
    link = "LINK"
    unlink = "UNLINK"
