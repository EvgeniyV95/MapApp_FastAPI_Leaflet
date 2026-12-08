"""Интеграционные тесты слоёв справочников POI (нужен PostGIS)."""

import pytest
from sqlalchemy import text

from database import SCHEMA


async def _insert_osm_point(session, name, type_, lat, lon):
    async with session() as s:
        await s.execute(text(
            f'INSERT INTO "{SCHEMA}"._poi_osm_point (name, type, geom) '
            f"VALUES (:name, :type, "
            f"ST_Multi(ST_SetSRID(ST_MakePoint(:lon, :lat), 4326)))"),
            {"name": name, "type": type_, "lat": lat, "lon": lon})
        await s.commit()


async def test_unknown_layer_404(client):
    r = await client.get("/api/layers/no_such_layer")
    assert r.status_code == 404


async def test_bbox_bad_count(client):
    r = await client.get("/api/layers/poi_osm_point?bbox=1,2,3")
    assert r.status_code == 400


async def test_bbox_not_numeric(client):
    r = await client.get("/api/layers/poi_osm_point?bbox=a,b,c,d")
    assert r.status_code == 400


async def test_bbox_inverted(client):
    r = await client.get("/api/layers/poi_osm_point?bbox=10,0,5,1")
    assert r.status_code == 400
    assert "min" in r.json()["detail"]


async def test_limit_validation(client):
    r = await client.get("/api/layers/poi_osm_point?limit=0")
    assert r.status_code == 422
    r = await client.get("/api/layers/poi_osm_point?limit=999999")
    assert r.status_code == 422


async def test_layer_geojson_bbox_filter(client, session):
    await _insert_osm_point(session, "Кафе", "cafe", lat=54.7, lon=20.5)
    await _insert_osm_point(session, "Далеко", "shop", lat=55.0, lon=21.0)

    async with session() as s:
        rows = (await s.execute(text(
            f'SELECT name, ST_AsText(geom), ST_SRID(geom) '
            f'FROM "{SCHEMA}"._poi_osm_point'))).all()
        n_in = (await s.execute(text(
            f'SELECT count(*) FROM "{SCHEMA}"._poi_osm_point '
            f"WHERE geom && ST_MakeEnvelope(20.4, 54.6, 20.6, 54.8, 4326)"))).scalar()
        print("\n--- ДИАГНОСТИКА ---")
        print("Строки в таблице:", rows)
        print("Прямой SQL: попадает в bbox:", n_in)

    r = await client.get("/api/layers/poi_osm_point?bbox=20.4,54.6,20.6,54.8")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/geo+json")
    fc = r.json()
    print("Ответ API:", [(f["properties"].get("name"), f["geometry"])
                          for f in fc["features"]])
    print("--- КОНЕЦ ДИАГНОСТИКИ ---")

    assert fc["type"] == "FeatureCollection"
    assert fc["count"] == 1
    feature = fc["features"][0]
    assert feature["properties"]["name"] == "Кафе"
    assert feature["properties"]["type"] == "cafe"
    assert feature["geometry"]["type"] == "Point"


async def test_layer_truncated_flag(client, session):
    await _insert_osm_point(session, "A", "cafe", lat=54.7, lon=20.5)
    await _insert_osm_point(session, "B", "cafe", lat=54.71, lon=20.51)
    r = await client.get("/api/layers/poi_osm_point?bbox=20.4,54.6,20.6,54.8&limit=1")
    fc = r.json()
    assert fc["count"] == 1
    assert fc["truncated"] is True


async def test_layer_empty_bbox_outside_data(client, session):
    await _insert_osm_point(session, "Кафе", "cafe", lat=54.7, lon=20.5)
    r = await client.get("/api/layers/poi_osm_point?bbox=0,0,1,1")
    fc = r.json()
    assert fc["count"] == 0
    assert fc["features"] == []


async def test_nearby_finds_point(client, session):
    await _insert_osm_point(session, "Музей", "museum", lat=54.7101, lon=20.5101)
    r = await client.get("/api/layers/poi_osm_point/nearby"
                   "?lat=54.71&lon=20.51&radius_m=500")
    assert r.status_code == 200
    items = r.json()
    assert len(items) == 1
    assert items[0]["name"] == "Музей"
    assert items[0]["type"] == "museum"
    assert items[0]["distance_m"] < 50
    assert items[0]["lat"] == pytest.approx(54.7101)
    assert items[0]["lon"] == pytest.approx(20.5101)


async def test_nearby_radius_too_big(client):
    r = await client.get("/api/layers/poi_osm_point/nearby"
                   "?lat=54.7&lon=20.5&radius_m=100000")
    assert r.status_code == 422

