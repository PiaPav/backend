from database.accounts import Account
from database.base import DataBaseEntityNotExists
from exceptions.service_exception_models import ErrorType, UnauthorizedError, ForbiddenError, ClientError
from models.account_role import AccountRole
from models.auth_context import AuthContext, AuthType
from services.auth_service import AuthService
from services.api_key_service import ApiKeyService


class AuthenticationService:

    @staticmethod
    async def authenticate_jwt(token: str) -> AuthContext:
        user_data = await AuthService.verify_token(token)

        try:
            account = await Account.get_account_by_id(user_data.id)
        except DataBaseEntityNotExists as exc:
            raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Неверный токен") from exc

        return AuthContext(
            id=account.id,
            name=account.name,
            surname=account.surname,
            role=AccountRole(account.role),
            auth_type=AuthType.JWT,
        )

    @staticmethod
    async def authenticate(token: str | None = None, api_key: str | None = None) -> AuthContext:
        if token is not None and api_key is not None:
            raise ClientError(type=ErrorType.AMBIGUOUS_AUTH, message="Передано несколько способов аутентификации")

        if token is not None:
            return await AuthenticationService.authenticate_jwt(token)

        if api_key is not None:
            return await ApiKeyService.authenticate(api_key)

        raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Требуется аутентификация")

    @staticmethod
    def require_admin(context: AuthContext) -> AuthContext:
        if context.auth_type != AuthType.JWT or context.role != AccountRole.ADMIN:
            raise ForbiddenError(type=ErrorType.ACCESS_DENIED, message="Недостаточно прав доступа")

        return context