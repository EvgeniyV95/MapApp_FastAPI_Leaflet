"""Фикстуры: тестовая БД (PostGIS) и HTTP-клиент поверх приложения.

Lifespan приложения в тестах не запускается — ASGITransport его не поднимает,
поэтому схему, расширения и таблицы создаём сами (без pgRouting:
маршрутизация тестируется отдельно, через подмену find_route).
"""

import os
import uuid

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import main  # noqa: F401 — импорт регистрирует роутеры и обработчики
from database import SCHEMA, get_session
from models import Base

TEST_DSN = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://app:app@localhost:5432/map_app_test",
)


@pytest_asyncio.fixture
async def engine():
    """Движок к тестовой БД с созданной схемой и всеми таблицами."""
    engine = create_async_engine(TEST_DSN, pool_pre_ping=True)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@pytest_asyncio.fixture
async def session(session_factory):
    """Чистая сессия: перед каждым тестом таблицы приложения опустошаются."""
    async with session_factory() as s:
        for table in ("user_pois", "users", "_poi_osm_point",
                      "_poi_fsq_point", "_poi_osm_polygon"):
            await s.execute(
                text(f'TRUNCATE TABLE "{SCHEMA}".{table} RESTART IDENTITY CASCADE'))
        await s.commit()
    yield session_factory


@pytest_asyncio.fixture
async def client(session_factory):
    """HTTP-клиент с подменённой зависимостью get_session на тестовую БД."""
    from main import app

    async def override_session():
        async with session_factory() as s:
            yield s

    app.dependency_overrides[get_session] = override_session
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _make_user(client):
    """Регистрирует и логинит пользователя, возвращает (email, headers)."""
    email = f"u{uuid.uuid4().hex[:10]}@example.com"
    password = "sup3rsecret!"
    r = await client.post("/api/auth/register",
                          json={"email": email, "password": password})
    assert r.status_code == 201, r.text
    r = await client.post("/api/auth/login",
                          json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return email, {"Authorization": "Bearer " + r.json()["access_token"]}


@pytest_asyncio.fixture
async def user(client):
    email, headers = await _make_user(client)
    return {"email": email, "headers": headers}


@pytest_asyncio.fixture
async def other_user(client):
    email, headers = await _make_user(client)
    return {"email": email, "headers": headers}
