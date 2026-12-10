from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from database.accounts import Account
from database.harness_datamanager import HarnessDataManager
from database.projects import Project
from endpoints.dependencies.authentication import require_auth
from models.auth_context import AuthContext
from services.harness_log_service import HarnessLogService


router = APIRouter()


class TokenUsageData(BaseModel):
    period: str
    used_tokens: int
    limit_tokens: int | None
    remaining_tokens: int | None


@router.get("/token-usage", status_code=status.HTTP_200_OK, response_model=TokenUsageData)
async def get_token_usage(user: AuthContext = Depends(require_auth)) -> TokenUsageData:
    if HarnessDataManager is None:
        raise HTTPException(status_code=503, detail="Token usage is unavailable")

    account = await Account.get_account_by_id(user.id)
    _, projects = await Project.get_project_list_by_account_id(user.id)
    unique_ids = [project.harness_unique_id for project in projects if project.harness_unique_id is not None]
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + (start.month == 12), month=1 if start.month == 12 else start.month + 1)
    usage = await HarnessLogService.account_usage(unique_ids, start, end)
    used = sum(usage.values())
    limit = account.monthly_token_limit
    return TokenUsageData(
        period=start.strftime("%Y-%m"),
        used_tokens=used,
        limit_tokens=limit,
        remaining_tokens=None if limit is None else max(0, limit - used),
    )
