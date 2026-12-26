from fastapi import APIRouter, Depends, Response, status

from endpoints.dependencies.authentication import require_jwt
from exceptions.service_exception_middleware import get_error_responses
from exceptions.service_exception_models import ErrorType
from models.api_key_models import ApiKeyCreateData, ApiKeyCreatedData, ApiKeyListData
from models.auth_context import AuthContext
from services.api_key_service import ApiKeyService


router = APIRouter(prefix="/v1/api-keys", tags=["API Keys"])


@router.post("", status_code=status.HTTP_201_CREATED, response_model=ApiKeyCreatedData, responses=get_error_responses(ErrorType.INVALID_TOKEN))
async def create_api_key(data: ApiKeyCreateData, response: Response, user: AuthContext = Depends(require_jwt)) -> ApiKeyCreatedData:
    response.headers["Cache-Control"] = "no-store"

    return await ApiKeyService.create_key(account_id=user.id, data=data)


@router.get("", status_code=status.HTTP_200_OK, response_model=ApiKeyListData, responses=get_error_responses(ErrorType.INVALID_TOKEN))
async def get_api_keys(response: Response, user: AuthContext = Depends(require_jwt)) -> ApiKeyListData:
    response.headers["Cache-Control"] = "no-store"

    return await ApiKeyService.get_keys(account_id=user.id)


@router.delete("/{key_id}", status_code=status.HTTP_204_NO_CONTENT, responses=get_error_responses(ErrorType.INVALID_TOKEN, ErrorType.API_KEY_NOT_FOUND))
async def revoke_api_key(key_id: int, user: AuthContext = Depends(require_jwt)) -> None:
    await ApiKeyService.revoke_key(account_id=user.id, key_id=key_id)