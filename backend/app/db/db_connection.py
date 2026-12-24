import asyncpg
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.app_settings import Settings, settings


class DatabaseConfigurationError(RuntimeError):
    def __init__(self, missing: list[str]) -> None:
        names = ", ".join(missing)
        super().__init__(f"Missing PostgreSQL settings: {names}")


def build_database_url(
    config: Settings = settings,
    *,
    database: str | None = None,
) -> URL:
    database_name = database or config.postgres_db
    values = {
        "POSTGRES_USER": config.postgres_user,
        "POSTGRES_PASSWORD": config.postgres_password,
        "POSTGRES_DB": database_name,
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise DatabaseConfigurationError(missing)

    return URL.create(
        "postgresql+asyncpg",
        username=config.postgres_user,
        password=config.postgres_password,
        host=config.postgres_host,
        port=config.postgres_port,
        database=database_name,
    )


def create_database_engine(url: URL | str | None = None) -> AsyncEngine:
    return create_async_engine(
        url or build_database_url(),
        pool_pre_ping=True,
    )


def create_session_factory(
    engine: AsyncEngine,
) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


async def check_database() -> bool:
    if not all(
        [settings.postgres_user, settings.postgres_password, settings.postgres_db]
    ):
        return False

    connection = None

    try:
        connection = await asyncpg.connect(
            host=settings.postgres_host,
            port=settings.postgres_port,
            user=settings.postgres_user,
            password=settings.postgres_password,
            database=settings.postgres_db,
            timeout=3,
        )

        await connection.execute("SELECT 1")

    except (asyncpg.PostgresError, OSError, TimeoutError):
        return False
    else:
        return True

    finally:
        if connection is not None:
            await connection.close()
