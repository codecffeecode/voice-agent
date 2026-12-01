import asyncio
import os

import asyncpg
import pytest

ADMIN_DSN = os.getenv("TEST_ADMIN_DSN", "postgresql://voice:voice@localhost:5432/voice")
TEST_DB = "voice_test"

os.environ["DATABASE_URL"] = f"postgresql+asyncpg://voice:voice@localhost:5432/{TEST_DB}"
os.environ["GROQ_API_KEY"] = "test"


async def _ensure_db() -> None:
    conn = await asyncpg.connect(ADMIN_DSN)
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", TEST_DB):
            await conn.execute(f'CREATE DATABASE "{TEST_DB}"')
    finally:
        await conn.close()


asyncio.run(_ensure_db())


@pytest.fixture
async def db():
    from backend.app.db import Base, engine, init_db

    await init_db()
    yield
    async with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            await conn.execute(table.delete())
    await engine.dispose()
