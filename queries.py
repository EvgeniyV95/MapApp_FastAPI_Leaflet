"""Радиальный поиск по слоям справочников POI.

Тип объекта строится по фактическим колонкам таблицы (information_schema):
у OSM-таблиц колонки type нет, категория собирается из тегов
(amenity, leisure, tourism...), у Foursquare — из cat_name,
у Overture — из basic_cat (запасной вариант categories->>'primary').

Схему таблиц берём из модели, если она задана явно; иначе ищем по имени
таблицы без фильтра по схеме — current_schema() соединения может
указывать не туда, где реально живут таблицы (search_path).

Для таблиц с нестандартной схемой (нет колонки name или type) работает
реестр _TABLE_EXPRS: nearby_stmt берёт из него выражения имени и типа,
а флаг dedup_fid — для таблиц «одна строка — одна категория»:
их строки схлопываются через DISTINCT ON (fid).
"""

import logging

from geoalchemy2 import Geography
from sqlalchemy import cast, func, inspect as sa_inspect, literal_column, select, text
from sqlalchemy.orm import aliased

logger = logging.getLogger(__name__)

#: Система координат WGS 84 (GPS).
SRID = 4326

#: OSM-колонки-категории: первая непустая считается типом объекта.
OSM_CATEGORY_COLUMNS = ("amenity", "leisure", "tourism", "shop", "office", "man_made")

#: Кэш фактических колонок таблиц — заполняется один раз за жизнь процесса.
_columns_cache: dict[type, set[str]] = {}


async def table_columns(session, model) -> set[str]:
    """Фактический набор колонок таблицы из information_schema, с кэшем.

    ORM-модель может отображать атрибуты на колонки, которых в БД нет
    (как type у PoiOsmPoint) — опираемся на реальную схему, а не на маппинг.
    """
    cols = _columns_cache.get(model)
    if cols is None:
        if model.__table__.schema:
            where = "table_schema = :schema AND table_name = :name"
            params = {"schema": model.__table__.schema, "name": model.__tablename__}
        else:
            where = "table_name = :name"
            params = {"name": model.__tablename__}
        rows = await session.execute(
            text(f"SELECT column_name FROM information_schema.columns WHERE {where}"),
            params,
        )
        cols = {r[0] for r in rows}
        if not cols:
            logger.warning(
                "table_columns: для таблицы %r (schema=%r) колонки не найдены — "
                "тип объекта будет заменён на имя",
                model.__tablename__, model.__table__.schema,
            )
        else:
            logger.info("table_columns: %s → %s", model.__tablename__, sorted(cols))
        _columns_cache[model] = cols
    return cols


def _table_ref(tbl) -> str:
    """Имя таблицы в SQL с учётом алиаса: у aliased(model, name='t')
    это 't', у обычного класса — имя таблицы.

    getattr(tbl, 'name') не подходит: на алиасе он вернёт
    инструментированный атрибут модели name (repr вида
    aliased(PoiOsmPoint).name), а не строку 't'.
    """
    info = sa_inspect(tbl)
    alias = getattr(info, "name", None)
    if not alias or alias == tbl.__table__.name:
        return tbl.__table__.name
    return alias


def _col(tbl, name: str):
    def _col(tbl, name: str):
    """Ссылка на колонку таблицы с учётом алиаса.

    Если модель объявляет атрибут — берём инструментированное
    обращение: SQLAlchemy сам подставит алиас в SQL. Иначе строим
    SQL-фрагмент вида t.<колонка> вручную (алиас уже подставлен).
    tbl.__table__.c[name] здесь запрещён: он возвращает колонку
    НЕалиасной таблицы, и она попадает в FROM вторым элементом —
    запрос превращается в декартово произведение и дублирует строки.
    """
    if hasattr(tbl, name):
        return getattr(tbl, name)
    return literal_column(f"{_table_ref(tbl)}.{name}")



def type_expr(tbl, columns: set[str]):
    """Выражение «типа объекта» с учётом реальных колонок таблицы.

    Приоритет: колонка type → cat_name (Foursquare) → первая непустая
    из OSM-категорий → osm_type (node/way). None, если не вычислим.
    """
    if "type" in columns:
        return _col(tbl, "type")
    if "cat_name" in columns:
        return _col(tbl, "cat_name")
    cats = [_col(tbl, c) for c in OSM_CATEGORY_COLUMNS if c in columns]
    if cats:
        return func.coalesce(*cats)
    if "osm_type" in columns:
        return _col(tbl, "osm_type")
    return None


def _overture_type(tbl):
    """Тип объекта Overture: basic_cat, а если пуст — categories->>'primary'.

    categories — JSONB вида {"primary": "...", "alternate": [...]},
    так что «primary» достаём оператором ->>.
    """
    ref = _table_ref(tbl)
    return func.coalesce(
        _col(tbl, "basic_cat"),
        literal_column(f"{ref}.categories->>'primary'"),
    )


def _overture_name(tbl):
    """Имя объекта Overture: names_pri — простая текстовая колонка
    с primary-именем; запасной вариант — brand."""
    return func.coalesce(_col(tbl, "names_pri"), _col(tbl, "brand"), "—")


#: Реестр таблиц с нестандартной схемой: выражения имени и типа,
#: которые nearby_stmt использует вместо общих type_expr/tbl.name,
#: а также флаг dedup_fid для таблиц «одна строка — одна категория»
#: (Foursquare хранит по строке на каждую категорию места).
_TABLE_EXPRS: dict[str, dict] = {
    "_poi_overture_point": {"type": _overture_type, "name": _overture_name},
    "_poi_fsq_point": {"dedup_fid": True},
}


async def nearby_stmt(session, model, lat: float, lon: float,
                      radius_m: float, limit: int):
    """Строит запрос радиального поиска по слою справочника.

    Радиус в метрах: геометрия приводится к geography, где ST_Distance
    и ST_DWithin считают в метрах на референц-эллипсоиде WGS 84.
    Приведение делается без geometry_type: геометрии в таблицах
    могут быть и POINT, и MULTIPOINT, а фиксированный тип в cast
    вызывает у PostgreSQL «Geometry type does not match column type».
    Координаты берём через ST_Centroid: ST_Y/ST_X напрямую принимают
    только POINT и падают на MULTIPOINT с ошибкой
    «Argument to ST_Y() must have type POINT».

    Для таблиц с флагом dedup_fid строки одного объекта схлопываются
    через DISTINCT ON (fid): остаётся ближайшая к точке строка каждого
    объекта, финальная сортировка по расстоянию — в подзапросе.

    Имя и тип всегда оборачиваются в coalesce(..., '—'), чтобы в ответ
    не попадали NULL.
    """
    columns = await table_columns(session, model)
    tbl = aliased(model, name="t")

    point = func.ST_SetSRID(func.ST_MakePoint(lon, lat), SRID)
    geom_geog = cast(tbl.geom, Geography())
    point_geog = cast(point, Geography())

    distance_m = func.ST_Distance(geom_geog, point_geog).label("distance_m")

    extra = _TABLE_EXPRS.get(model.__tablename__, {})
    if "type" in extra:
        t_expr = extra["type"](tbl)
    else:
        t_expr = type_expr(tbl, columns)

    if "name" in extra:
        name_expr = extra["name"](tbl)
    else:
        name_expr = tbl.name if hasattr(tbl, "name") else None

    if t_expr is None:
        t_expr = func.coalesce(name_expr, "—") if name_expr is not None else literal_column("'—'")

    if name_expr is None:
        name_expr = literal_column("'—'")

    stmt = (
        select(
            tbl.fid,
            func.ST_Y(func.ST_Centroid(tbl.geom)).label("lat"),
            func.ST_X(func.ST_Centroid(tbl.geom)).label("lon"),
            func.coalesce(name_expr, "—").label("name"),
            func.coalesce(t_expr, "—").label("type"),
            distance_m,
        )
        .where(func.ST_DWithin(geom_geog, point_geog, radius_m))
    )

    if "dedup_fid" in extra:
        # DISTINCT ON требует, чтобы сортировка начиналась с fid:
        # выбираем ближайшую к точке строку каждого объекта.
        inner = stmt.distinct(tbl.fid).order_by(tbl.fid, distance_m.asc()).subquery()
        return select(inner).order_by(inner.c.distance_m.asc()).limit(limit)

    return stmt.order_by(distance_m.asc()).limit(limit)
