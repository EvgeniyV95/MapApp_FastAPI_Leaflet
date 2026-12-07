"""Подключение к PostgreSQL: движок, пул соединений, фабрика сессий.

Центральная точка доступа к БД для всего приложения. Данные для подключения
берутся из переменной окружения DATABASE_URL, fallback — локальная dev-база.
"""

import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

#: Имя схемы БД, в которой живут все таблицы проекта.
SCHEMA = "map_app1"

#: Строка подключения (асинхронный драйвер asyncpg).
DB_DSN = os.getenv(
    "DATABASE_URL",
    "postgresql+asyncpg://app:app@localhost:5432/map_app",
)

#: Единственный на процесс асинхронный движок с пулом соединений.
engine = create_async_engine(DB_DSN, echo=False, pool_size=5, max_overflow=10)

#: Фабрика сессий. expire_on_commit=False обязателен для async: без него
#: обращение к атрибутам ORM-объекта после commit вызвало бы скрытый
#: синхронный I/O и ошибку MissingGreenlet.
SessionMaker = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


async def get_session() -> AsyncSession:
    """Dependency FastAPI: отдаёт сессию БД на время одного запроса.

    Сессия открывается до yield и закрывается после ответа; при исключении
    в эндпоинте транзакция откатывается, чтобы незавершённые изменения
    не «висели» в открытом соединении.

    Yields:
        AsyncSession: активная сессия SQLAlchemy для запроса.
    """
    async with SessionMaker() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
