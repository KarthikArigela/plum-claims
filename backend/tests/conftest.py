import asyncio
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine

from app.app_settings import settings
from app.db.db_connection import (
    build_database_url,
    create_database_engine,
    create_session_factory,
)
from app.document_storage import LocalDocumentStorage

BACKEND_ROOT = Path(__file__).resolve().parents[1]


async def _connect_to_maintenance_database(database: str) -> asyncpg.Connection:
    build_database_url(settings, database=database)
    assert settings.postgres_user is not None
    assert settings.postgres_password is not None
    return await asyncpg.connect(
        host=settings.postgres_host,
        port=settings.postgres_port,
        user=settings.postgres_user,
        password=settings.postgres_password,
        database=database,
    )


@contextmanager
def temporary_postgres_database():
    database_name = f"{settings.postgres_db}_test_{uuid4().hex[:10]}"

    async def create_database() -> None:
        connection = await _connect_to_maintenance_database("postgres")
        try:
            await connection.execute(f'CREATE DATABASE "{database_name}"')
        finally:
            await connection.close()

    async def drop_database() -> None:
        connection = await _connect_to_maintenance_database("postgres")
        try:
            await connection.execute(
                """
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = $1 AND pid <> pg_backend_pid()
                """,
                database_name,
            )
            await connection.execute(f'DROP DATABASE IF EXISTS "{database_name}"')
        finally:
            await connection.close()

    asyncio.run(create_database())
    database_url: URL = build_database_url(settings, database=database_name)
    try:
        yield database_url
    finally:
        asyncio.run(drop_database())


def run_alembic_upgrade(database_url: URL) -> None:
    config = Config()
    config.set_main_option(
        "script_location",
        str(BACKEND_ROOT / "migrations"),
    )
    config.attributes["database_url"] = database_url
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
def test_database_url():
    with temporary_postgres_database() as database_url:
        run_alembic_upgrade(database_url)
        yield database_url


@pytest_asyncio.fixture
async def db_engine(test_database_url: URL):
    engine = create_database_engine(test_database_url)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine: AsyncEngine):
    async with db_engine.begin() as connection:
        await connection.execute(
            text(
                "TRUNCATE TABLE claim_events, documents, upload_attempts, "
                "rate_limit_buckets, claims RESTART IDENTITY CASCADE"
            )
        )

    factory = create_session_factory(db_engine)
    async with factory() as session:
        yield session


@pytest.fixture
def document_storage(tmp_path: Path) -> LocalDocumentStorage:
    return LocalDocumentStorage(tmp_path / "claim-documents")
