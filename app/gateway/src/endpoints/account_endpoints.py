from datetime import datetime, timezone

from fastapi import APIRouter, status, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

from exceptions.service_exception_middleware import get_error_responses
from exceptions.service_exception_models import ErrorType
from models.account_models import AccountFullData, AccountPatchData, VerifyEmailType
from services.account_service import AccountService
from services.auth_service import AuthService
from utils.logger import create_logger
from database.accounts import Account
from database.projects import Project
from database.harness_datamanager import HarnessDataManager
from endpoints.dependencies.authentication import require_auth
from models.auth_context import AuthContext
from services.harness_log_service import HarnessLogService
from pydantic import BaseModel

log = create_logger("AccountEndpoint")

router = APIRouter(prefix="/v1/account", tags=["Accounts"])


class TokenUsageData(BaseModel):
    period: str
    used_tokens: int
    limit_tokens: int | None
    remaining_tokens: int | None


@router.get("/token-usage", status_code=status.HTTP_200_OK, response_model=TokenUsageData)
async def get_token_usage(user: AuthContext = Depends(require_auth)):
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
    return {
        "period": start.strftime("%Y-%m"),
        "used_tokens": used,
        "limit_tokens": limit,
        "remaining_tokens": None if limit is None else max(0, limit - used),
    }

security = HTTPBearer()


@router.get("", status_code=status.HTTP_200_OK,
            responses=get_error_responses(ErrorType.INVALID_TOKEN),
            response_model=AccountFullData)
async def get_account(token: HTTPAuthorizationCredentials = Depends(security), auth_service: AuthService = Depends(),
                      service: AccountService = Depends()) -> AccountFullData:
    log.info(f"Получение данных аккаунта - начало")
    user = await auth_service.verify_token(token=token.credentials)
    result = await service.get_account_by_id(user.id)
    log.info(f"Получение данных аккаунта - конец")
    return result


@router.patch("", status_code=status.HTTP_200_OK,
              responses=get_error_responses(ErrorType.INVALID_TOKEN),
              response_model=AccountFullData)
async def patch_account(patch_data: AccountPatchData, token: HTTPAuthorizationCredentials = Depends(security),
                        auth_service: AuthService = Depends(), service: AccountService = Depends()) -> AccountFullData:
    log.info(f"Изменение данных аккаунта - начало")
    user = await auth_service.verify_token(token=token.credentials)
    result = await service.patch_account_by_id(user.id, patch_data)
    log.info(f"Изменение данных аккаунта - конец")
    return result


@router.delete("", status_code=status.HTTP_204_NO_CONTENT,
               responses=get_error_responses(ErrorType.INVALID_TOKEN))
async def delete_account(token: HTTPAuthorizationCredentials = Depends(security),
                         auth_service: AuthService = Depends(), service: AccountService = Depends()):
    log.info(f"Удаление аккаунта - начало")
    user = await auth_service.verify_token(token=token.credentials)
    await service.delete_account_by_id(user.id)
    log.info(f"Удаление аккаунта - конец")
    return


@router.post("/email", status_code=status.HTTP_200_OK,
             responses=get_error_responses(ErrorType.INVALID_TOKEN,
                                           ErrorType.EMAIL_SEND_CRASH,
                                           ErrorType.EMAIL_ALREADY_LINKED,
                                           ErrorType.EMAIL_ALREADY_TAKEN),
             response_model=bool)
async def link_email(email: str, token: HTTPAuthorizationCredentials = Depends(security),
                     auth_service: AuthService = Depends(), service: AccountService = Depends()) -> bool:
    log.info("Привязка email к аккаунту - начало")
    user = await auth_service.verify_token(token=token.credentials)
    result = await service.link_email(account_id=user.id, email=email)
    log.info("Привязка email к аккаунту - конец")
    return result


@router.post("/verification_email", status_code=status.HTTP_200_OK,
             responses=get_error_responses(ErrorType.INVALID_TOKEN,
                                           ErrorType.EMAIL_INVALID_CODE),
             response_model=bool)
async def verification_email(email: str, verify_type: VerifyEmailType, verification_code: int,
                             token: HTTPAuthorizationCredentials = Depends(security),
                             auth_service: AuthService = Depends(), service: AccountService = Depends()) -> bool:
    log.info(f"Подтверждение {verify_type.value} email к аккаунту - начало")
    user = await auth_service.verify_token(token=token.credentials)
    result = await service.verify_email(account_id=user.id, email=email, user_verification_code=verification_code,
                                        verify_type=verify_type)
    log.info(f"Подтверждение {verify_type.value} email к аккаунту - конец")
    return result


@router.delete("/email", status_code=status.HTTP_200_OK,
               responses=get_error_responses(ErrorType.INVALID_TOKEN,
                                             ErrorType.EMAIL_SEND_CRASH,
                                             ErrorType.EMAIL_DONT_LINKED),
               response_model=bool)
async def delete_email(token: HTTPAuthorizationCredentials = Depends(security), auth_service: AuthService = Depends(),
                       service: AccountService = Depends()) -> bool:
    log.info(f"Удаление почты у аккаунта - начало")
    user = await auth_service.verify_token(token=token.credentials)
    result = await service.delete_email(account_id=user.id)
    log.info(f"Удаление почты у аккаунта - конец")
    return result
