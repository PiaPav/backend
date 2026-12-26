from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy import URL
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from utils.config import CONFIG, ConfigDB


class HarnessDatabaseManager:
    """Подключение к БД логов харнесса для чтения."""

    def __init__(self, config: ConfigDB):
        url = URL.create(drivername="postgresql+asyncpg", username=config.user, password=config.password, host=config.host, port=config.port, database=config.name)

        self.engine = create_async_engine(url, echo=config.echo, pool_size=2, max_overflow=3, pool_pre_ping=True,
                                          pool_timeout=5, connect_args={
                "timeout": 5,
                "server_settings": {
                    "default_transaction_read_only": "on",
                    "statement_timeout": "5000",
                },},)

        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False, class_=AsyncSession, autoflush=False)

    @asynccontextmanager
    async def session(self) -> AsyncGenerator[AsyncSession, None]:
        async with self.session_factory() as session:
            yield session

    async def close(self) -> None:
        await self.engine.dispose()


HarnessDataManager = HarnessDatabaseManager(CONFIG.harness_db) if CONFIG.harness_db is not None else None