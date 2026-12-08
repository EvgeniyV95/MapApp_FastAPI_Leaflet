"""Пользовательские точки: CRUD, радиальный поиск и GeoJSON-слой.

Все мутации требуют авторизации; право владения проверяется в самом
WHERE-условии — чужая точка неотличима от несуществующей (404).
"""

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from geoalchemy2 import functions as geo_func
from sqlalchemy import func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from database import get_session
from models import User, UserPoi
from queries import nearby_stmt
from routers.auth import require_user
from schemas import POICreate, POIOut, POIListOut, POIUpdate

logger = logging.getLogger(__name__)

#: Значение категории по умолчанию; единственное место в модуле.
DEFAULT_POI_TYPE = "other"
SRID = 4326
#: Жёсткий потолок числа точек в одном ответе GeoJSON.
USER_POI_LIMIT_MAX = 20000

router = APIRouter(prefix="/api/pois", tags=["POI"])


def _as_geometry(raw: str | None) -> dict | None:
    """Разбирает текст GeoJSON в объект; NULL-геометрия → None.

    GeoJSON-спека допускает "geometry": null, и Leaflet корректно
    пропускает такие фичи. Прямой json.loads(None) бросил бы TypeError
    и обнулил весь слой ответом 500 из-за одного ряда.
    """
    return json.loads(raw) if raw is not None else None


def _as_props(raw) -> dict:
    """Возвращает JSON-объект properties независимо от способа материализации.

    Колонка jsonb без явного приведения типа приходит из asyncpg строкой —
    парсим её; если драйвер уже вернул dict, оставляем как есть;
    None → пустой объект.
    """
    if isinstance(raw, str):
        return json.loads(raw)
    return raw if isinstance(raw, dict) else {}


def _rows_to_pois(rows) -> list[POIOut]:
    """Преобразует строки результата запроса в Pydantic-объекты.

    NULL-тип подменяется на DEFAULT_POI_TYPE — «грязные» данные БД
    нормализуются до отдачи клиенту.
    """
    return [
        POIOut(
            id=r.fid,
            lat=r.lat,
            lon=r.lon,
            name=r.name,
            type=r.type or DEFAULT_POI_TYPE,
        )
        for r in rows
    ]


@router.get("")
async def get_pois(
    poi_type: str | None = Query(None, alias="type"),
    limit: int = Query(1000, ge=1, le=10000),
    offset: int = Query(0, ge=0),
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Список точек с пагинацией и фильтром по категории.

    Фильтр выполняется в SQL (WHERE), пагинация стабильна благодаря
    сортировке по fid. Координаты считаются на стороне СУБД через
    ST_PointOnSurface. URL-параметр называется type (алиас), а не poi_type.
    """
    stmt = (
        select(
            UserPoi.fid,
            func.ST_Y(geo_func.ST_PointOnSurface(UserPoi.geom)).label("lat"),
            func.ST_X(geo_func.ST_PointOnSurface(UserPoi.geom)).label("lon"),
            UserPoi.name,
            UserPoi.type,
        )
        .where(UserPoi.owner_id == user.id)
        .order_by(UserPoi.fid)
        .limit(limit)
        .offset(offset)
    )

    if poi_type:
        stmt = stmt.where(UserPoi.type == poi_type)

    rows = (await session.execute(stmt)).all()
    return POIListOut(items=_rows_to_pois(rows), count=len(rows))


@router.get("/nearby")
async def get_pois_nearby(  # объявлен ДО /{fid}: иначе "nearby" поймали бы как fid
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    radius_m: float = Query(500, gt=0, le=50000),
    limit: int = Query(100, ge=1, le=1000),
    session: AsyncSession = Depends(get_session),
):
    """Радиальный поиск по своим точкам.

    Возвращает точки в радиусе radius_m метров от (lat, lon),
    отсортированные по удалённости, с полем distance_m (метры, округлённые).
    """
    stmt = await nearby_stmt(session, UserPoi, lat, lon, radius_m, limit)
    rows = (await session.execute(stmt)).all()
    return [
        {"id": r.fid, "lat": r.lat, "lon": r.lon,
         "name": r.name, "type": r.type, "distance_m": round(r.distance_m)}
        for r in rows
    ]


@router.get("/pois-geojson")
async def get_pois_geojson(
    limit: int = Query(5000, ge=1, le=USER_POI_LIMIT_MAX),
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Слой своих точек в формате GeoJSON FeatureCollection.

    Геометрия сериализуется на стороне СУБД (ST_AsGeoJSON), properties
    собираются из всех колонок таблицы, кроме geom и fid. Слой не имеет
    bbox-фильтра: пользовательских точек немного, а фронт кэширует слой.
    Флаг truncated сообщает клиенту, что ответ обрезан лимитом.

    to_jsonb принимает ссылку на строку FROM по её алиасу, поэтому таблице
    даётся короткий алиас t — как и в слоях справочников.
    """
    tbl = aliased(UserPoi, name="t")

    stmt = (
        select(
            tbl.fid,
            func.ST_AsGeoJSON(func.ST_GeometryN(tbl.geom, 1), 6).label("geometry"),
            func.to_jsonb(literal_column('"t"'))
            .op("-")("geom")
            .op("-")("fid")
            .label("properties"),
        )
        .where(tbl.owner_id == user.id)
        .order_by(tbl.fid)
        .limit(limit)
    )
    rows = (await session.execute(stmt)).all()

    total = await session.scalar(
        select(func.count()).select_from(UserPoi).where(UserPoi.owner_id == user.id)
    )
    if not rows and total:
        # Слой пуст, хотя записи в таблице есть: обычно геометрия лежит
        # не в SRID 4326. ST_AsGeoJSON сам по себе не падает, но bbox-фильтр
        # и ST_DWithin молча не находят точек при несовпадении SRID.
        logger.info(
            "pois-geojson: 0 объектов при total=%d — проверьте ST_SRID(geom)", total
        )

    features = [
        {
            "type": "Feature",
            "id": r.fid,
            "geometry": _as_geometry(r.geometry),
            "properties": _as_props(r.properties),
        }
        for r in rows
    ]
    return Response(
        content=json.dumps(
            {
                "type": "FeatureCollection",
                "features": features,
                "count": len(features),
                "truncated": len(features) >= USER_POI_LIMIT_MAX,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        media_type="application/geo+json",
    )


@router.post("", response_model=POIOut, status_code=201)
async def add_poi(
    poi: POICreate,
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Создаёт точку от имени текущего пользователя.

    Геометрия собирается SQL-выражением ST_Multi(ST_SetSRID(ST_MakePoint(...))):
    точка → присвоение SRID 4326 → оборачивание в MULTIPOINT под тип колонки.
    Код ответа 201 по REST-конвенции.
    """
    obj = UserPoi(
        name=poi.name,
        type=poi.type or DEFAULT_POI_TYPE,
        owner_id=user.id,
        geom=geo_func.ST_Multi(
            geo_func.ST_SetSRID(geo_func.ST_MakePoint(poi.lon, poi.lat), SRID)
        ),
    )
    session.add(obj)
    await session.commit()
    await session.refresh(obj)

    return POIOut(id=obj.fid, name=obj.name, lat=poi.lat, lon=poi.lon, type=obj.type)


@router.patch("/{fid}", response_model=POIOut)
async def update_poi(
    fid: int,
    data: POIUpdate,
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Частично обновляет свою точку.

    Применяются только переданные поля (exclude_unset). Координаты меняются
    строго парой — иначе 400. Право владения проверяется в WHERE: чужая или
    несуществующая точка дают одинаковый 404. Координаты для ответа
    перечитываются из БД через ST_X/ST_Y.
    """
    obj = await session.scalar(
        select(UserPoi).where(UserPoi.fid == fid, UserPoi.owner_id == user.id)
    )
    if obj is None:
        raise HTTPException(404, "Точка не найдена")

    fields = data.model_dump(exclude_unset=True)
    lat, lon = fields.pop("lat", None), fields.pop("lon", None)

    if (lat is None) != (lon is None):
        raise HTTPException(400, "Для изменения координат передайте lat и lon вместе")
    if lat is not None and lon is not None:
        obj.geom = geo_func.ST_Multi(
            geo_func.ST_SetSRID(geo_func.ST_MakePoint(lon, lat), SRID)
        )

    for field, value in fields.items():
        setattr(obj, field, value)

    await session.commit()
    await session.refresh(obj)

    row = (await session.execute(
        select(
            func.ST_Y(geo_func.ST_PointOnSurface(UserPoi.geom)).label("lat"),
            func.ST_X(geo_func.ST_PointOnSurface(UserPoi.geom)).label("lon"),
        ).where(UserPoi.fid == fid)
    )).one()
    return POIOut(id=obj.fid, name=obj.name, lat=row.lat, lon=row.lon, type=obj.type)


@router.delete("/{fid}", status_code=204)
async def delete_poi(
    fid: int,
    user: User = Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Удаляет свою точку. Успех — пустой ответ 204; иначе 404."""
    obj = await session.scalar(
        select(UserPoi).where(UserPoi.fid == fid, UserPoi.owner_id == user.id)
    )
    if obj is None:
        raise HTTPException(404, "Точка не найдена")
    await session.delete(obj)
    await session.commit()
