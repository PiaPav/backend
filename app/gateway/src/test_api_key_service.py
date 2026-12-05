import asyncio
from database.api_keys import ApiKey, ApiKeyProject
from database.projects import Project

from sqlalchemy import select

from database.accounts import Account
from database.datamanager import DataManager
from exceptions.service_exception_models import UnauthorizedError
from models.api_key_models import ApiKeyCreateData
from services.api_key_service import ApiKeyService
from services.auth_service import AuthService
from services.authentication_service import AuthenticationService
from models.account_models import AccountData
from utils.config import CONFIG


async def main():
    try:
        await DataManager.init_models()

        async with DataManager.session() as session:
            account = await session.scalar(select(Account).order_by(Account.id).limit(1))

        assert account is not None, "No accounts found"

        print("\n--- ACCOUNT ---")
        print(account.id, account.login, account.role)

        print("\n--- CREATE API KEY ---")
        created = await ApiKeyService.create_key(account.id, ApiKeyCreateData(name="Integration test", expires_in_days=1))

        print(created.model_dump_json(indent=2, exclude={"key"}))

        print("\n--- API KEY AUTH ---")
        context = await AuthenticationService.authenticate(api_key=created.key)

        print(context)

        assert context.id == account.id
        assert context.api_key_id == created.id
        assert context.role.value == account.role

        print("\n--- JWT AUTH ---")
        account_data = AccountData.model_validate(account, from_attributes=True)
        token = await AuthService.encode_to_token(account_data, 10, CONFIG.auth.ACCESS_SECRET_KEY)
        context = await AuthenticationService.authenticate(token=token)

        print(context)

        assert context.id == account.id
        assert context.api_key_id is None
        assert context.role.value == account.role

        print("\n--- LIST KEYS ---")
        keys = await ApiKeyService.get_keys(account.id)
        record = next(key for key in keys.items if key.id == created.id)

        print(record.model_dump_json(indent=2))

        assert record.last_used_at is not None
        assert record.status.value == "ACTIVE"

        print("\n--- REVOKE KEY ---")
        await ApiKeyService.revoke_key(account.id, created.id)

        try:
            await ApiKeyService.authenticate(created.key)
        except UnauthorizedError:
            print("Revoked key rejected correctly")
        else:
            raise AssertionError("Revoked key is still valid")

        print("\nALL CHECKS PASSED")

    finally:
        await DataManager.close()


if __name__ == "__main__":
    asyncio.run(main())