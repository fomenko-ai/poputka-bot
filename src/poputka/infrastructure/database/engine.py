import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import event, text
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import ConnectionPoolEntry

from poputka.application.ports import WorkPort
from poputka.infrastructure.repositories.sqlite import SQLiteWork


class Database:
    def __init__(self, url: str) -> None:
        self.url = url
        self.engine = create_async_engine(url, connect_args={"timeout": 10})

        @event.listens_for(self.engine.sync_engine, "connect")
        def configure(connection: DBAPIConnection, record: ConnectionPoolEntry) -> None:
            cursor = connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.close()

        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def migrate(self, project_root: Path) -> None:
        def apply() -> None:
            config = Config(str(project_root / "alembic.ini"))
            config.set_main_option("script_location", str(project_root / "migrations"))
            config.set_main_option("sqlalchemy.url", self.url.replace("%", "%%"))
            command.upgrade(config, "head")

        await asyncio.to_thread(apply)

    @asynccontextmanager
    async def work(self) -> AsyncGenerator[WorkPort]:
        async with self.sessions() as session:
            # Acquire the write lock before reading slots or price offer versions.
            await session.connection()
            await session.execute(text("BEGIN IMMEDIATE"))
            try:
                yield SQLiteWork(session)
                await session.commit()
            except BaseException:
                await session.rollback()
                raise

    async def close(self) -> None:
        await self.engine.dispose()
