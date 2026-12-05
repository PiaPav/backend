from fastapi import Depends, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials, APIKeyHeader

from exceptions.service_exception_models import ErrorType, UnauthorizedError, ClientError
from models.auth_context import AuthContext
from services.authentication_service import AuthenticationService


bearer_security = HTTPBearer(auto_error=False, scheme_name="AccessToken")
api_key_security = APIKeyHeader(name="X-API-Key", auto_error=False, scheme_name="ApiKey")


async def require_auth(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer_security), api_key: str | None = Depends(api_key_security)) -> AuthContext:
    if "Authorization" in request.headers and "X-API-Key" in request.headers:
        raise ClientError(type=ErrorType.AMBIGUOUS_AUTH, message="Передано несколько способов аутентификации")

    if "Authorization" in request.headers and credentials is None:
        raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Неверный токен")

    token = credentials.credentials if credentials else None

    return await AuthenticationService.authenticate(token=token, api_key=api_key)


async def require_jwt(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(bearer_security)) -> AuthContext:
    if "X-API-Key" in request.headers:
        raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Требуется пользовательский токен")

    if credentials is None:
        raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Требуется пользовательский токен")

    return await AuthenticationService.authenticate_jwt(credentials.credentials)


async def require_admin(context: AuthContext = Depends(require_jwt)) -> AuthContext:
    return AuthenticationService.require_admin(context)