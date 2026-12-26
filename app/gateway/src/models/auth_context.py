from dataclasses import dataclass
from enum import StrEnum

from models.account_role import AccountRole


class AuthType(StrEnum):
    JWT = "jwt"
    API_KEY = "api_key"


@dataclass(frozen=True, slots=True)
class AuthContext:
    id: int
    name: str
    surname: str
    role: AccountRole
    auth_type: AuthType
    api_key_id: int | None = None