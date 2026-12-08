"""Геослои справочников POI: GeoJSON-отдача и радиальный поиск.

Один универсальный эндпоинт обслуживает три таблицы через словарь LAYERS —
добавление нового слоя не требует правки кода эндпоинтов. Хелперы схемы
и типа объектов живут в queries.py — едином источнике для слоёв и поиска.
"""

import json
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from database import get_session
from models import PoiFsqPoint, PoiOsmPoint, PoiOsmPolygon
from queries import nearby_stmt, table_columns, type_expr

logger = logging.getLogger(__name__)

#: Система координат WGS 84 (GPS).
SRID = 4326
LIMIT_DEFAULT = 2000
LIMIT_MAX = 20000

#: Общая валидация лимита для эндпоинтов слоя. Дефолт задаётся через `=`
#: в эндпоинте: FastAPI запрещает дефолт внутри Annotated[...] Query(...).
LimitParam = Annotated[int, Query(ge=1, le=LIMIT_MAX, description="Максимум объектов в ответе")]

router = APIRouter(prefix="/api/layers", tags=["Layers"])

#: Реестр «имя слоя из URL → ORM-модель». Ключи совпадают с именами таблиц.
LAYERS: dict[str, type] = {
    "poi_fsq_point": PoiFsqPoint,
    "poi_osm_point": PoiOsmPoint,
    "poi_osm_polygon": PoiOsmPolygon,
}

BoundingBox = tuple[float, float, float, float]


def parse_bbox(raw: str) -> BoundingBox:
    """Разбирает и валидирует строку bbox: minLon,minLat,maxLon,maxLat."""
    parts = raw.split(",")
    if len(parts) != 4:
        raise HTTPException(400, "bbox должен содержать ровно 4 значения: minLon,minLat,maxLon,maxLat")
    try:
        min_lon, min_lat, max_lon, max_lat = map(float, parts)
    except ValueError:
        raise HTTPException(400, "bbox: все 4 значения должны быть числами")

    if not (-180 <= min_lon <= 180 and -180 <= max_lon <= 180):
        raise HTTPException(400, "bbox: долгота должна быть в диапазоне [-180, 180]")
    if not (-90 <= min_lat <= 90 and -90 <= max_lat <= 90):
        raise HTTPException(400, "bbox: широта должна быть в диапазоне [-90, 90]")
    if min_lon > max_lon or min_lat > max_lat:
        raise HTTPException(400, "bbox: min-координаты должны быть не больше max-координат")

    return min_lon, min_lat, max_lon, max_lat


def _properties_expr(tbl, columns: set[str]):
    """SQL-выражение свойств фичи: name + type (если тип вычислим)."""
    t_expr = type_expr(tbl, columns)
    if t_expr is None:
        return func.jsonb_build_object("name", tbl.name)
    return func.jsonb_build_object("name", tbl.name, "type", t_expr)


def _as_geometry(raw: str | None) -> dict | None:
    """Разбирает текст GeoJSON в объект; NULL-геометрия → None.

    GeoJSON-спека допускает "geometry": null, и Leaflet корректно
    пропускает такие фичи. Прямой json.loads(None) бросил бы TypeError
    и обнулил весь слой ответом 500 из-за одного ряда.
    """
    return json.loads(raw) if raw is not None else None


def _as_props(raw) -> dict:
    """Возвращает JSON-объект properties независимо от способа материализации.

    Колонка jsonb без явного приведения типа приходит из asyncpg строкой,
    поэтому перед сериализацией в ответ её нужно распарсить. Если драйвер
    уже вернул dict — оставляем как есть; None → пустой объект.
    """
    if isinstance(raw, str):
        return json.loads(raw)
    return raw if isinstance(raw, dict) else {}


def build_feature_collection(rows, limit: int) -> dict:
    """Собирает GeoJSON FeatureCollection с метаданными count и truncated."""
    features = [
        {
            "type": "Feature",
            "id": r.fid,
            "geometry": _as_geometry(r.geometry),
            "properties": _as_props(r.properties),
        }
        for r in rows
    ]
    return {
        "type": "FeatureCollection",
        "features": features,
        "count": len(features),
        "truncated": len(features) >= limit,
    }


@router.get("/{layer}")
async def get_layer_geojson(
    layer: str,
    bbox: Annotated[str | None, Query(description="minLon,minLat,maxLon,maxLat")] = None,
    limit: LimitParam = LIMIT_DEFAULT,
    session: AsyncSession = Depends(get_session),
):
    """Отдаёт слой справочника как GeoJSON FeatureCollection.

    Фильтр по bbox — оператор && (пересечение bounding box'ов): грубая,
    но индексируемая фильтрация. Неизвестный слой — 404.

    Свойства собираются явно (name, type) с опорой на фактические
    колонки БД: у OSM-таблиц тип выводится из категорийных тегов
    (amenity, leisure, tourism...), у Foursquare — из cat_name.
    """
    model = LAYERS.get(layer)
    if model is None:
        raise HTTPException(404, f"Слой '{layer}' не найден")

    columns = await table_columns(session, model)
    tbl = aliased(model, name="t")

    geom_src = tbl.geom
    if model.__table__.c["geom"].type.geometry_type == "MULTIPOINT":
        geom_src = func.ST_GeometryN(tbl.geom, 1)

    stmt = (
        select(
            tbl.fid,
            func.ST_AsGeoJSON(geom_src, 6).label("geometry"),
            _properties_expr(tbl, columns).label("properties"),
        )
        .limit(limit)
    )

    if bbox:
        min_lon, min_lat, max_lon, max_lat = parse_bbox(bbox)
        envelope = func.ST_MakeEnvelope(min_lon, min_lat, max_lon, max_lat, SRID)
        stmt = stmt.where(tbl.geom.op("&&")(envelope))

    rows = (await session.execute(stmt)).all()

    if not rows and bbox:
        # Оператор && не проверяет SRID и молча не находит пересечений,
        # если геометрия в БД лежит не в 4326 (например, 0 или 3857).
        # Отдельно проверяется запросом: SELECT DISTINCT ST_SRID(geom) ...
        logger.info("Слой %s: 0 объектов в bbox=%s — проверьте SRID данных", layer, bbox)

    body = build_feature_collection(rows, limit)
    return Response(
        content=json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        media_type="application/geo+json",
    )


@router.get("/{layer}/nearby")
async def get_layer_nearby(
    layer: str,
    lat: float = Query(ge=-90, le=90),
    lon: float = Query(ge=-180, le=180),
    radius_m: float = Query(500, gt=0, le=50000),
    limit: LimitParam = LIMIT_DEFAULT,
    session: AsyncSession = Depends(get_session),
):
    """Радиальный поиск по слою справочника.

    Пример: /api/layers/poi_fsq_point/nearby?lat=55.75&lon=37.62&radius_m=1000
    """
    model = LAYERS.get(layer)
    if model is None:
        raise HTTPException(404, f"Слой '{layer}' не найден")

    stmt = await nearby_stmt(session, model, lat, lon, radius_m, limit)
    rows = (await session.execute(stmt)).all()
    return [
        {"id": r.fid, "lat": r.lat, "lon": r.lon,
         "name": r.name, "type": r.type, "distance_m": round(r.distance_m)}
        for r in rows
    ]
