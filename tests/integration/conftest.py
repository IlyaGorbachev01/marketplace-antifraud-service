import os

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.settings import Settings


def integration_database_url() -> str:
    explicit = os.getenv("INTEGRATION_DATABASE_URL")
    if explicit:
        return explicit
    if os.getenv("POSTGRES_HOST") and os.getenv("POSTGRES_DATABASE_NAME"):
        return Settings().database_url
    pytest.skip(
        "integration database is not configured: "
        "set INTEGRATION_DATABASE_URL or POSTGRES_* variables"
    )


@pytest_asyncio.fixture
async def engine():
    url = integration_database_url()
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(engine) -> async_sessionmaker[AsyncSession]:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        await session.execute(
            text(
                "TRUNCATE TABLE moderation_tasks, moderation_checks, "
                "account_enforcements RESTART IDENTITY CASCADE"
            )
        )
        await session.execute(
            text(
                "UPDATE jev_budget SET total_requests = NULL, "
                "remaining_requests = NULL, spent_requests = 0, "
                "in_flight_questions = 0 WHERE id = 1"
            )
        )
    return factory
