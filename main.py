"""Точка входа приложения: сборка FastAPI, lifespan, роутеры, статика.

Запуск: uvicorn main:app. При старте создаёт схему, расширения PostGIS
и pgRouting, только собственные таблицы (users, user_pois, route_edges) —
импортированные справочники уже существуют. Отдельной транзакцией
собирает граф маршрутизации из слоя дорог highway_line_osm.
"""

import logging
import sys
import traceback
from contextlib import asynccontextmanager

# --- Логирование: настраиваем ДО импорта роутеров и моделей -----------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    stream=sys.stdout,
)
logger = logging.getLogger("app")

from fastapi import FastAPI, Request                 # noqa: E402
from fastapi.responses import FileResponse, JSONResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles          # noqa: E402
from sqlalchemy import text                          # noqa: E402

from database import SCHEMA, engine                  # noqa: E402
from models import Base, User, UserPoi, RouteEdge    # noqa: E402
from routers import auth, layers, poi, route         # noqa: E402
from routing import RoutingNotReady, ensure_route_network  # noqa: E402


@asynccontextmanager
async def lifespan(app: FastAPI):
    """События запуска и остановки приложения.

    До yield — startup: расширения PostGIS и pgRouting, схема и
    собственные таблицы (create_all идемпотентен, безопасен при каждом
    старте), затем сборка графа маршрутизации в отдельной транзакции.
    После yield — shutdown: корректное закрытие пула соединений.
    """
    logger.info("Startup: инициализация БД (PostGIS, схема %s, таблицы)", SCHEMA)
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        await conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))
        await conn.run_sync(
            Base.metadata.create_all,
            tables=[User.__table__, UserPoi.__table__, RouteEdge.__table__],
        )
    logger.info("Startup завершён, сервер готов")

    # Граф маршрутизации строим в отдельной транзакции: если pgRouting
    # недоступен или сборка упала, таблицы приложения уже созданы, а
    # маршрутизация просто отключится с предупреждением в логе.
    try:
        async with engine.begin() as conn:
            await ensure_route_network(conn)
    except RoutingNotReady as e:
        logger.warning("Маршрутизация отключена: %s", e)
    except Exception:
        logger.exception("Не удалось построить граф маршрутизации")

    yield
    logger.info("Shutdown: закрываем пул соединений")
    await engine.dispose()


app = FastAPI(title="Map App", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(poi.router)
app.include_router(layers.router)
app.include_router(route.router)

app.mount("/static", StaticFiles(directory="static"), name="static")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Ловит любое необработанное исключение и печатает полный трейсбек.

    Без этого обработчика часть ошибок глушится Starlette, и вместо
    причины в консоли остаётся только «Internal Server Error».
    """
    logger.error(
        "Unhandled error on %s %s\n%s",
        request.method,
        request.url.path,
        traceback.format_exc(),
    )
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


@app.get("/")
async def index():
    """Главная страница: отдаёт static/index.html с картой."""
    return FileResponse("static/index.html")


if __name__ == '__main__':
    import subprocess
    import sys
    import uvicorn

    print("Прогон тестов перед запуском сервера...")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q", "--no-header"],
    )
    if result.returncode != 0:
        sys.exit("Тесты не прошли — сервер не запущен. "
                 "Полный вывод: pytest -v")

    uvicorn.run(app, host="0.0.0.0", port=8000)
