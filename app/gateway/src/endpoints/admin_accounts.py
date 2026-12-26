from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from database.accounts import Account
from database.datamanager import DataManager
from database.projects import Project
from endpoints.dependencies.authentication import require_admin
from services.harness_log_service import HarnessLogService

router = APIRouter(prefix="/v1/admin/accounts", tags=["Admin | Accounts"], dependencies=[Depends(require_admin)])


class LimitUpdate(BaseModel):
    monthly_token_limit: int | None = Field(ge=0)


def month_bounds():
    now = datetime.now(timezone.utc)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = start.replace(year=start.year + (start.month == 12), month=1 if start.month == 12 else start.month + 1)
    return start, end


@router.get("")
async def accounts():
    async with DataManager.session() as session:
        rows = (await session.execute(select(Account).order_by(Account.id))).scalars().all()
        projects = (await session.execute(select(Project))).scalars().all()
    by_account = {}
    for p in projects:
        by_account.setdefault(p.author_id, []).append(p)
    start, end = month_bounds()
    ids = [p.harness_unique_id for p in projects if p.harness_unique_id is not None]
    usage_by_run = await HarnessLogService.account_usage(ids, start, end)
    result = []
    for account in rows:
        owned = by_account.get(account.id, [])
        spent = sum(usage_by_run.get(p.harness_unique_id, 0) for p in owned if p.harness_unique_id is not None)
        result.append({"id": account.id, "login": account.login, "name": account.name,
                       "surname": account.surname, "email": account.email, "role": account.role,
                       "monthly_token_limit": account.monthly_token_limit, "used_tokens": spent,
                       "remaining_tokens": None if account.monthly_token_limit is None else max(0, account.monthly_token_limit-spent),
                       "projects": [{"id": p.id, "name": p.name, "status": p.status,
                                     "correlation_id": p.correlation_id, "unique_id": p.harness_unique_id,
                                     "used_tokens": usage_by_run.get(p.harness_unique_id, 0) if p.harness_unique_id else 0}
                                    for p in owned]})
    return {"month": start.strftime("%Y-%m"), "accounts": result}


@router.put("/{account_id}/limit")
async def set_limit(account_id: int, data: LimitUpdate):
    async with DataManager.session() as session:
        account = await session.get(Account, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="Account not found")
        account.monthly_token_limit = data.monthly_token_limit
        await session.flush()
    return {"account_id": account_id, "monthly_token_limit": data.monthly_token_limit}
