import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from database.accounts import Account
from database.base import DataBaseEntityNotExists
from exceptions.service_exception_models import ConflictError, ErrorType, UnauthorizedError, \
    ServiceException
from jwt import PyJWT, DecodeError
from jwt import PyJWT, InvalidTokenError
from models.account_models import AccountData, AccountCreateData, AccountEncodeData
from models.account_role import AccountRole
from models.auth_models import LoginData, AuthResponseData, RefreshData, RegistrationData
from datetime import datetime, timedelta, timezone
from jwt import PyJWT, InvalidTokenError

from models.account_role import AccountRole
from utils.config import CONFIG
from utils.logger import create_logger


JWT = PyJWT()

log = create_logger("AuthService")

argon2_hasher = PasswordHasher(
    time_cost=2,
    memory_cost=32768,
    parallelism=2,
    hash_len=32,
    salt_len=16
)

argon_executor = ThreadPoolExecutor(max_workers=CONFIG.server.cryptothread)


class AuthService:
    @staticmethod
    async def registration(data: RegistrationData) -> AccountData:
        hashed_password = await AuthService.hash_password(data.password)
        try:
            account_exist = await Account.is_login_exists(data.login)
            if account_exist:
                log.error(f"Логин {data.login} занят")
                raise ConflictError(type=ErrorType.LOGIN_ALREADY_EXISTS, message=f"Логин {data.login} занят")
            account = await Account.create_account(create_data=AccountCreateData(name=data.name,
                                                                                 surname=data.surname,
                                                                                 login=data.login,
                                                                                 hashed_password=hashed_password))

            return AccountData.model_validate(account, from_attributes=True)

        except ServiceException as e:
            raise e

    @staticmethod
    async def verify_token(token: str) -> AccountEncodeData:
        try:
            return await AuthService.check_token(token, CONFIG.auth.ACCESS_SECRET_KEY)

        except InvalidTokenError as e:
            raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Неверный токен") from e

    @staticmethod
    async def check_token(token: str, key: str) -> AccountEncodeData:
        return await AuthService.decode_token(token, secret_key=key)

    @staticmethod
    async def login(login_data: LoginData) -> AuthResponseData:
        try:
            bd_account = await Account.get_account_by_login(
                login_data.login)  # Может вызвать DataBaseEntityNotExists если нет логина
            await AuthService.verify_password(login_data.password, bd_account.hashed_password)

            data_to_token = AccountData(id=bd_account.id, name=bd_account.name, surname=bd_account.surname, role=AccountRole(bd_account.role))
            access = await AuthService.encode_to_token(data_to_token, CONFIG.auth.ACCESS_TOKEN_EXPIRE_MINUTES,
                                                       secret_key=CONFIG.auth.ACCESS_SECRET_KEY)
            refresh = await AuthService.encode_to_token(data_to_token, CONFIG.auth.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60,
                                                        secret_key=CONFIG.auth.REFRESH_SECRET_KEY)

            return AuthResponseData(access_token=access,
                                    refresh_token=refresh,
                                    token_type="bearer")

        except DataBaseEntityNotExists as e:
            log.error(f"Неверный логин. Детали: {e.message}")
            raise UnauthorizedError(type=ErrorType.INVALID_LOGIN, message="Неверный логин")

        except ServiceException as e:
            raise e

    @staticmethod
    async def refresh(refresh_data: RefreshData) -> AuthResponseData:
        try:
            user_data = await AuthService.check_token(refresh_data.refresh_token, CONFIG.auth.REFRESH_SECRET_KEY)

            db_account = await Account.get_account_by_id(user_data.id)

            token_fields = (user_data.id, user_data.name, user_data.surname)
            db_fields = (db_account.id, db_account.name, db_account.surname)

            if token_fields != db_fields:
                raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Неверный токен")

            data_to_token = AccountData(id=db_account.id, name=db_account.name, surname=db_account.surname, role=AccountRole(db_account.role))
            access = await AuthService.encode_to_token(data_to_token, CONFIG.auth.ACCESS_TOKEN_EXPIRE_MINUTES,
                                                       secret_key=CONFIG.auth.ACCESS_SECRET_KEY)
            refresh = await AuthService.encode_to_token(data_to_token, CONFIG.auth.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60,
                                                        secret_key=CONFIG.auth.REFRESH_SECRET_KEY)
        except (InvalidTokenError, DataBaseEntityNotExists) as e:
            log.error("Неверный токен")
            raise UnauthorizedError(type=ErrorType.INVALID_TOKEN, message="Неверный токен") from e

        except ServiceException as e:
            raise e

        return AuthResponseData(access_token=access,
                                refresh_token=refresh,
                                token_type="bearer")

    @staticmethod
    async def encode_to_token(data: AccountData, expire: int, secret_key: str) -> str:
        start_date = datetime.now(timezone.utc)
        end_date = start_date + timedelta(minutes=expire)

        data_dict = data.model_dump(mode="json")
        data_dict["startDate"] = start_date.isoformat()
        data_dict["endDate"] = end_date.isoformat()
        data_dict["iat"] = start_date
        data_dict["exp"] = end_date

        return JWT.encode(payload=data_dict, key=secret_key, algorithm=CONFIG.auth.ALGORITHM)

    @staticmethod
    async def decode_token(token: str, secret_key: str) -> AccountEncodeData:
        try:
            result = JWT.decode(jwt=token, key=secret_key, algorithms=[CONFIG.auth.ALGORITHM],
                                options={"require": ["exp", "iat", "id", "role"]})

            return AccountEncodeData(
                id=int(result["id"]),
                name=result["name"],
                surname=result["surname"],
                startDate=datetime.fromtimestamp(result["iat"], tz=timezone.utc),
                endDate=datetime.fromtimestamp(result["exp"], tz=timezone.utc),
                role=AccountRole(result["role"]),
            )

        except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
            raise InvalidTokenError("Invalid token payload") from exc

    @staticmethod
    async def hash_password(password: str) -> str:
        loop = asyncio.get_running_loop()

        def _sync_hash():
            return argon2_hasher.hash(password)

        return await loop.run_in_executor(argon_executor, _sync_hash)

    @staticmethod
    async def verify_password(password: str, hashed_password: str) -> bool:
        loop = asyncio.get_running_loop()

        def _sync_verify():
            try:
                return argon2_hasher.verify(hashed_password, password)
            except VerifyMismatchError:
                return False

        result = await loop.run_in_executor(argon_executor, _sync_verify)

        if not result:
            log.error("Неверный пароль")
            raise UnauthorizedError(
                type=ErrorType.INVALID_PASSWORD,
                message="Неверный пароль"
            )

        return True
