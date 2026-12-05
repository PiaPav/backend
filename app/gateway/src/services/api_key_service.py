import hashlib
import secrets

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from database.accounts import Account
from database.api_keys import ApiKey, ApiKeyProject
from database.datamanager import DataManager
from exceptions.service_exception_models import ErrorType, UnauthorizedError, NotFoundError, InternalServerError
from models.account_role import AccountRole
from models.auth_context import AuthContext, AuthType
from models.api_key_models import ApiKeyCreateData, ApiKeyData, ApiKeyCreatedData, ApiKeyListData, ApiKeyStatus


class ApiKeyService:

    @staticmethod
    def _generate_key() -> tuple[str, str, str]:
        identifier = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)

        prefix = f"pp_{identifier}"
        key = f"{prefix}_{secret}"
        key_hash = ApiKeyService._hash_key(key)

        return key, prefix, key_hash

    @staticmethod
    def _hash_key(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    @staticmethod
    def _get_status(key: ApiKey) -> ApiKeyStatus:
        if key.revoked_at is not None:
            return ApiKeyStatus.REVOKED

        if key.expires_at <= datetime.now(timezone.utc):
            return ApiKeyStatus.EXPIRED

        return ApiKeyStatus.ACTIVE

    @staticmethod
    def _to_data(key: ApiKey, project_ids: list[int] | None = None) -> ApiKeyData:
        return ApiKeyData(
            id=key.id,
            account_id=key.account_id,
            name=key.name,
            key_prefix=key.key_prefix,
            created_at=key.created_at,
            expires_at=key.expires_at,
            last_used_at=key.last_used_at,
            revoked_at=key.revoked_at,
            status=ApiKeyService._get_status(key),
            project_ids=project_ids or [],
        )

    @staticmethod
    async def create_key(account_id: int, data: ApiKeyCreateData) -> ApiKeyCreatedData:
        for _ in range(3):
            key, prefix, key_hash = ApiKeyService._generate_key()
            now = datetime.now(timezone.utc)

            try:
                async with DataManager.session() as session:
                    record = ApiKey(
                        account_id=account_id,
                        name=data.name,
                        key_prefix=prefix,
                        key_hash=key_hash,
                        created_at=now,
                        expires_at=now + timedelta(days=data.expires_in_days),
                    )

                    session.add(record)
                    await session.flush()

                    result = ApiKeyCreatedData(**ApiKeyService._to_data(record).model_dump(), key=key)

                return result

            except IntegrityError as exc:
                if getattr(exc.orig, "sqlstate", None) != "23505":
                    raise

        raise InternalServerError(type="API_KEY_GENERATION_FAILED", message="Не удалось создать API-ключ")

    @staticmethod
    async def get_keys(account_id: int) -> ApiKeyListData:
        async with DataManager.session() as session:
            result = await session.execute(select(ApiKey).where(ApiKey.account_id == account_id).order_by(ApiKey.created_at.desc(), ApiKey.id.desc()))
            keys = result.scalars().all()

            links_query = select(ApiKeyProject.api_key_id, ApiKeyProject.project_id).join(ApiKey, ApiKey.id == ApiKeyProject.api_key_id).where(ApiKey.account_id == account_id).order_by(ApiKeyProject.project_id)

            links = await session.execute(links_query)
            projects_by_key = {}

            for key_id, project_id in links:
                projects_by_key.setdefault(key_id, []).append(project_id)

            items = [ApiKeyService._to_data(key, projects_by_key.get(key.id)) for key in keys]

        return ApiKeyListData(total=len(items), items=items)

    @staticmethod
    async def revoke_key(account_id: int, key_id: int) -> None:
        async with DataManager.session() as session:
            query = select(ApiKey).where(ApiKey.id == key_id, ApiKey.account_id == account_id).with_for_update()
            key = (await session.execute(query)).scalar_one_or_none()

            if key is None:
                raise NotFoundError(type=ErrorType.API_KEY_NOT_FOUND, message="API-ключ не найден")

            if key.revoked_at is None:
                key.revoked_at = datetime.now(timezone.utc)

    @staticmethod
    async def authenticate(key: str) -> AuthContext:
        if not key.startswith("pp_") or len(key) != 63:
            raise UnauthorizedError(type=ErrorType.INVALID_API_KEY, message="API-ключ недействителен")

        prefix = key[:19]

        if key[19] != "_":
            raise UnauthorizedError(type=ErrorType.INVALID_API_KEY, message="API-ключ недействителен")

        key_hash = ApiKeyService._hash_key(key)

        async with DataManager.session() as session:
            query = select(ApiKey, Account).join(Account, Account.id == ApiKey.account_id).where(ApiKey.key_prefix == prefix)
            row = (await session.execute(query)).one_or_none()

            if row is None:
                raise UnauthorizedError(type=ErrorType.INVALID_API_KEY, message="API-ключ недействителен")

            record, account = row

            if not secrets.compare_digest(record.key_hash, key_hash):
                raise UnauthorizedError(type=ErrorType.INVALID_API_KEY, message="API-ключ недействителен")

            now = datetime.now(timezone.utc)

            update_query = update(ApiKey).where(ApiKey.id == record.id, ApiKey.revoked_at.is_(None), ApiKey.expires_at > now).values(last_used_at=now).returning(ApiKey.id)

            updated_id = await session.scalar(update_query)

            if updated_id is None:
                raise UnauthorizedError(type=ErrorType.INVALID_API_KEY, message="API-ключ недействителен")

            return AuthContext(
                id=account.id,
                name=account.name,
                surname=account.surname,
                role=AccountRole(account.role),
                auth_type=AuthType.API_KEY,
                api_key_id=record.id,
            )
