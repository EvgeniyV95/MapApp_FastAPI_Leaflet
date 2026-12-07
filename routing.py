"""Маршрутизация: сборка графа и поиск пути (пешеход и автомобиль).

Сеть строится один раз при старте из слоя дорог highway_line_osm
(схема map_app1): дампится до отдельных LineString и складывается в
собственную таблицу route_edges, pgRouting строит по ней топологию
(source/target + таблица вершин). Исходные справочники не изменяются.
Категория дороги берётся из колонки HIGHWAY исходной таблицы;
значения приводятся к нижнему регистру при загрузке.

Пешеход — pgr_dijkstra по неориентированному графу: направление
односторонних улиц не важно. Автомобиль — направленный граф: рёбра
с oneway не проходятся в обратную сторону (reverse_cost = -1),
непроезжие категории (тротуары, лестницы и т. п.) получают
car_speed IS NULL и отсекаются фильтром. Время считается по профилю
скоростей категорий HIGHWAY; «последняя миля» от кликнутой точки до
ближайшей вершины графа — прямая (пешком или на малой скорости).
"""

import json
import logging
import math

from sqlalchemy import text

from database import SCHEMA
from models import RouteEdge

logger = logging.getLogger(__name__)

SRID = 4326

#: Ключ слоя → имя исходной таблицы в схеме SCHEMA.
#: Граф дорожной сети проекта — highway_line_osm. При добавлении других
#: слоёв (например, муниципального) нужно дописать пару "ключ": "таблица".
HIGHWAY_TABLES = {
    "osm": "highway_line_osm",
}

#: Категории OSM (колонка HIGHWAY), по которым пешеходу идти нельзя. motorway/motorway_link оставлены для устойчивости — в этой выгрузке.
# Их нет, но появятся в других без последствий.
NOT_WALKABLE = (
    "trunk", "trunk_link",          # магистральные дороги — движение по ним запрещено
    "construction",                  # строящиеся дороги
    "proposed",                      # спроектированные, ещё не построенные
    "raceway",                       # гоночные трассы
)

#: Категории OSM, недоступные для автомобиля.
NOT_DRIVABLE = (
    "footway", "path", "steps", "pedestrian",   # пешеходная инфраструктура
    "cycleway", "bridleway",                    # велосипедные и конные дорожки
    "corridor", "platform",                     # проходы и платформы
    "construction", "proposed",                 # несуществующие дороги
    "raceway",                                  # гоночные трассы — нет общего доступа
)

#: Усреднённые скорости по категориям HIGHWAY, км/ч (городской профиль).
CAR_SPEED_KMH = {
    "motorway": 90, "motorway_link": 60,   # в выгрузке нет, но пусть будут
    "trunk": 80, "trunk_link": 50,
    "primary": 60, "primary_link": 40,
    "secondary": 50, "secondary_link": 35,
    "tertiary": 40, "tertiary_link": 30,
    "unclassified": 30, "residential": 30, "road": 30,
    "living_street": 15, "service": 20, "track": 20,
    "raceway": 40,   # на случай снятия запрета: это всё же дороги
}
DEFAULT_CAR_SPEED_KMH = 30

#: Допуск стыковки концов отрезков в градусах (~1 м).
TOPOLOGY_TOLERANCE = 1e-5

#: Средняя скорость пешехода, м/с (~4.9 км/ч).
WALK_SPEED_MPS = 1.35

MODES = ("walk", "car")

EDGES_TABLE = f"{SCHEMA}.route_edges"
VERTICES_TABLE = f"{SCHEMA}.route_edges_vertices_pgr"


class RoutingNotReady(Exception):
    """Граф маршрутизации недоступен: нет pgRouting или сеть пуста."""


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Расстояние между двумя точками WGS 84 в метрах."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


async def _columns(conn, schema_name: str, table: str) -> set[str]:
    rows = (await conn.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = :schema AND table_name = :name"
    ), {"schema": schema_name, "name": table})).all()
    return {r[0] for r in rows}


def _find_column(cols: set[str], wanted: str) -> str | None:
    """Фактическое имя колонки без учёта регистра ('HIGHWAY' → 'HIGHWAY')."""
    lowered = {c.lower(): c for c in cols}
    return lowered.get(wanted.lower())


async def _find_source_table(conn, table: str) -> tuple[str, str] | None:
    """Ищет слой дорог в geometry_columns: схема проекта или public.

    Возвращает (schema, имя геометрической колонки), если тип — LINESTRING
    или MULTILINESTRING. Не угадываем имя колонки — берём фактическое.
    """
    rows = (await conn.execute(text(
        "SELECT f_table_schema, f_geometry_column, type FROM geometry_columns "
        "WHERE f_table_name = :name"
    ), {"name": table})).all()
    preferred = [r for r in rows if r[0] == SCHEMA] or rows
    for schema_name, geomcol, gtype in preferred:
        if (gtype or "").upper().endswith("LINESTRING"):
            return schema_name, geomcol
    return None


async def _load_layer(conn, layer: str, table: str) -> None:
    filled = (await conn.execute(text(
        f"SELECT count(*) FROM {EDGES_TABLE} WHERE layer = :layer"
    ), {"layer": layer})).scalar()
    if filled:
        logger.info("routing: слой %s уже загружен (%s рёбер)", layer, filled)
        return

    src = await _find_source_table(conn, table)
    if src is None:
        logger.warning(
            "routing: таблица %s не найдена или без линейной геометрии — слой %s пропущен",
            table, layer,
        )
        return
    schema_name, geomcol = src

    cols = await _columns(conn, schema_name, table)

    # Категория дороги — колонка HIGHWAY (регистр имени не важен:
    # информация_schema хранит фактическое написание).
    cat_col = _find_column(cols, "highway")

    where = ["ST_SRID(seg.g) = 4326", "NOT ST_IsEmpty(seg.g)"]

    # Переносим категорию и признак односторонности, если они есть:
    # они нужны для автомобильного профиля. Категория приводится к
    # нижнему регистру — фильтры и профиль скоростей сравнивают уже
    # нормализованные значения.
    extra_select = ""
    if cat_col:
        extra_select += f", LOWER(src.\"{cat_col}\")"
    oneway_col = _find_column(cols, "oneway")
    if oneway_col:
        # yes/true/1 — односторонняя; '-1' (reverse) для простоты трактуем
        # как двустороннюю, тегов maxspeed:forward/backward не разбираем.
        extra_select += f", (src.\"{oneway_col}\"::text IN ('yes', 'true', '1'))"

    logger.info("routing: загружаем слой %s из %s.%s", layer, schema_name, table)
    await conn.execute(text(f"""
        INSERT INTO {EDGES_TABLE} (layer, geom{extra_select})
        SELECT :layer, seg.g{extra_select}
        FROM {schema_name}."{table}" src
        CROSS JOIN LATERAL (SELECT (ST_Dump(src.{geomcol})).geom AS g) seg
        WHERE {' AND '.join(where)}
    """), {"layer": layer})

    await conn.execute(text(
        f"UPDATE {EDGES_TABLE} SET cost = ST_Length(geom::geography) "
        "WHERE layer = :layer AND cost IS NULL"
    ), {"layer": layer})

    # Профиль скоростей для автомобиля: непроезжим категориям — NULL
    # (именно NULL, а не дефолт: фильтр car_speed IS NOT NULL отсекает их
    # из car-графа), остальным — скорость категории или дефолт.
    non_drivable = ", ".join(f"'{c}'" for c in NOT_DRIVABLE)
    cases = " ".join(f"WHEN '{c}' THEN {s}" for c, s in CAR_SPEED_KMH.items())
    await conn.execute(text(
        f"UPDATE {EDGES_TABLE} SET car_speed = "
        f"CASE WHEN highway IN ({non_drivable}) THEN NULL "
        f"ELSE COALESCE(CASE highway {cases} END, {DEFAULT_CAR_SPEED_KMH}) END "
        "WHERE layer = :layer"
    ), {"layer": layer})

    # pgr_createTopology добавляет source/target и таблицу вершин. Первый
    # запуск размечает рёбра первого слоя, второй добирает оставшиеся
    # (clean := false не пересоздаёт уже размеченные строки).
    await conn.execute(text(
        "SELECT pgr_createTopology(:table, :tol, 'geom', 'id', rows_where := :rows)"
    ), {"table": EDGES_TABLE, "tol": TOPOLOGY_TOLERANCE, "rows": f"layer = '{layer}'"})

    await conn.execute(text(
        f"CREATE INDEX IF NOT EXISTS route_edges_src_idx ON {EDGES_TABLE} (source)"))
    await conn.execute(text(
        f"CREATE INDEX IF NOT EXISTS route_edges_tgt_idx ON {EDGES_TABLE} (target)"))
    await conn.execute(text(
        f"CREATE INDEX IF NOT EXISTS route_edges_vert_gix "
        f"ON {VERTICES_TABLE} USING gist (the_geom)"))


async def ensure_route_network(conn) -> None:
    """Создаёт pgRouting и собирает граф, если он ещё пуст.

    Вызывается в lifespan после create_all (route_edges уже существует).
    """
    await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgrouting"))

    # Колонки для автомобильного режима. create_all не добавит их в уже
    # существующую таблицу — добавляем идемпотентно.
    await conn.execute(text(f"""
        ALTER TABLE {EDGES_TABLE}
            ADD COLUMN IF NOT EXISTS highway text,
            ADD COLUMN IF NOT EXISTS oneway boolean NOT NULL DEFAULT false,
            ADD COLUMN IF NOT EXISTS car_speed double precision
    """))

    for layer, table in HIGHWAY_TABLES.items():
        await _load_layer(conn, layer, table)
    total = (await conn.execute(text(f"SELECT count(*) FROM {EDGES_TABLE}"))).scalar()
    logger.info("routing: граф готов, рёбер: %s", total)


def _vertex_filter_sql(layer: str, mode: str) -> str:
    """Подзапрос рёбер, пригодных для режима (для привязки вершин).

    Вершина считается подходящей, если к ней примыкает хотя бы одно
    ребро этого режима: для авто — ребро с car_speed IS NOT NULL,
    для пешехода — ребро не из NOT_WALKABLE.
    """
    if mode == "car":
        cond = "car_speed IS NOT NULL"
    else:
        bad = ", ".join(f"'{c}'" for c in NOT_WALKABLE)
        cond = f"(highway IS NULL OR highway NOT IN ({bad}))"
    return (f"SELECT source FROM {EDGES_TABLE} WHERE layer = :layer AND {cond} "
            f"UNION SELECT target FROM {EDGES_TABLE} WHERE layer = :layer AND {cond}")


async def _nearest_vertex(session, lat: float, lon: float,
                          mode: str = "walk") -> tuple[int, float] | None:
    """Ближайшая вершина графа для режима: (id, метры) или None.

    KNN-оператор <-> идёт по GiST. Для авто привязываемся только к
    вершинам с проезжими рёбрами — иначе Дijkstra не стартует с
    вершины тротуара, у которого нет автомобильного продолжения.
    Если же вершин в таблице нет вовсе — граф не построен,
    это RoutingNotReady.
    """
    row = (await session.execute(text(
        f"SELECT id, ST_Distance(the_geom::geography, "
        f"ST_SetSRID(ST_MakePoint(:lon, :lat), {SRID})::geography) AS d "
        f"FROM {VERTICES_TABLE} "
        f"WHERE id IN ({_vertex_filter_sql(layer='osm', mode=mode)}) "
        f"ORDER BY the_geom <-> ST_SetSRID(ST_MakePoint(:lon, :lat), {SRID}) LIMIT 1"
    ), {"lat": lat, "lon": lon, "layer": "osm"})).first()
    if row is None:
        total = (await session.execute(
            text(f"SELECT count(*) FROM {VERTICES_TABLE}"))).scalar()
        if not total:
            raise RoutingNotReady(f"Таблица вершин {VERTICES_TABLE} пуста")
        return None
    return row.id, float(row.d)


def _oriented_parts(geom: dict, prev_pt: list[float]) -> list:
    """Части геометрии в направлении маршрута.

    Работает и с LineString, и с MultiLineString: у второй складываем
    отдельные части, у первой координаты уже являются частью из одной
    линии. Сторона ребра, чья первая точка ближе к предыдущей точке
    пути, становится началом — иначе линия рисуется «лесенкой».
    """
    if geom.get("type") == "LineString":
        parts = [geom.get("coordinates") or []]
    else:
        parts = geom.get("coordinates") or []
    if not parts or not parts[0]:
        return []
    first, last = parts[0][0], parts[-1][-1]
    d_fwd = (first[0] - prev_pt[0]) ** 2 + (first[1] - prev_pt[1]) ** 2
    d_rev = (last[0] - prev_pt[0]) ** 2 + (last[1] - prev_pt[1]) ** 2
    if d_rev < d_fwd:
        return [part[::-1] for part in reversed(parts)]
    return parts


def _edges_sql(layer: str, mode: str) -> str:
    """SQL для pgr_dijkstra: фильтр категорий и направление под режим.

    В route_edges категория хранится в нижнем регистре (lower() при
    загрузке), поэтому сравнивать можно напрямую со словарями выше.
    reverse_cost = -1 делает односторонние рёбра непроходимыми в
    обратную сторону; для двусторонних reverse_cost равен cost.
    """
    conds = []
    if layer in HIGHWAY_TABLES:
        conds.append(f"layer = '{layer}'")
    if mode == "walk":
        bad = ", ".join(f"'{c}'" for c in NOT_WALKABLE)
        conds.append(f"(highway IS NULL OR highway NOT IN ({bad}))")
        cols = "id, source, target, cost"
    else:
        conds.append("car_speed IS NOT NULL")
        cols = ("id, source, target, cost, "
                "CASE WHEN oneway THEN -1 ELSE cost END AS reverse_cost")
    return f"SELECT {cols} FROM {EDGES_TABLE} WHERE {' AND '.join(conds)}"


async def find_route(session, layer: str, lat1: float, lon1: float,
                     lat2: float, lon2: float, mode: str = "walk") -> dict | None:
    """Маршрут между двумя точками. mode: 'walk' или 'car'.

    Возвращает GeoJSON FeatureCollection с одной фичей-линией и
    метаданными (length_m, time_min, snapped_m, warnings).
    None — путь не найден; RoutingNotReady — граф не построен.
    """
    if mode not in MODES:
        mode = "walk"

    snap_start = await _nearest_vertex(session, lat1, lon1, mode)
    snap_end = await _nearest_vertex(session, lat2, lon2, mode)
    if snap_start is None or snap_end is None:
        # Рядом с точкой нет вершин подходящего режима (для авто —
        # нет проезжих улиц) — маршрут невозможен.
        return None
    start_vid, start_dist = snap_start
    end_vid, end_dist = snap_end

    rows = (await session.execute(text(
        "SELECT seq, node, edge, agg_cost "
        "FROM pgr_dijkstra("
        "CAST(:edges_sql AS text), "
        "CAST(:start_vid AS bigint), "
        "CAST(:end_vid AS bigint), "
        "directed := CAST(:directed AS boolean)) "
        "ORDER BY seq"
    ), {
        "edges_sql": _edges_sql(layer, mode),
        "start_vid": start_vid,
        "end_vid": end_vid,
        "directed": mode == "car",
    })).all()
    if not rows:
        return None

    edge_ids = [r.edge for r in rows if r.edge != -1]
    length_m = float(rows[-1].agg_cost or 0.0) + start_dist + end_dist

    geoms: dict[int, dict] = {}
    edge_meta: dict[int, tuple[float, float]] = {}  # id -> (длина, км/ч)
    if edge_ids:
        for r in (await session.execute(text(
            f"SELECT id, ST_AsGeoJSON(geom, 6) AS gj, "
            f"ST_Length(geom::geography) AS len, "
            f"COALESCE(car_speed, {DEFAULT_CAR_SPEED_KMH}) AS speed "
            f"FROM {EDGES_TABLE} WHERE id = ANY(:ids)"
        ), {"ids": edge_ids})).all():
            geoms[r.id] = json.loads(r.gj)
            edge_meta[r.id] = (float(r.len), float(r.speed))

    coords: list[list[float]] = [[lon1, lat1]]
    for eid in edge_ids:
        geom = geoms.get(eid)
        if not geom:
            continue
        for part in _oriented_parts(geom, coords[-1]):
            for pt in part:
                if pt != coords[-1]:
                    coords.append(pt)
    coords.append([lon2, lat2])

    # Время: пешеход — по средней скорости; автомобиль — по скорости
    # каждой категории на её участке. «Последняя миля» (подъезд от клика
    # до ближайшей вершины) считается на пешеходной скорости.
    if mode == "car":
        time_s = (start_dist + end_dist) / WALK_SPEED_MPS
        for eid in edge_ids:
            edge_len, speed = edge_meta.get(eid, (0.0, float(DEFAULT_CAR_SPEED_KMH)))
            time_s += edge_len / (speed / 3.6)
        length_m = sum(edge_meta.get(eid, (0.0, 0.0))[0] for eid in edge_ids) \
            + start_dist + end_dist
    else:
        time_s = length_m / WALK_SPEED_MPS

    warnings = []
    if start_dist > 300:
        warnings.append(f"старт в {round(start_dist)} м от дорожной сети")
    if end_dist > 300:
        warnings.append(f"финиш в {round(end_dist)} м от дорожной сети")

    return {
        "type": "FeatureCollection",
        "length_m": round(length_m),
        "time_min": round(time_s / 60, 1),
        "snapped_m": {"start": round(start_dist), "end": round(end_dist)},
        "warnings": warnings,
        "features": [{
            "type": "Feature",
            "properties": {"kind": "route", "layer": layer, "mode": mode},
            "geometry": {"type": "LineString", "coordinates": coords},
        }],
    }
