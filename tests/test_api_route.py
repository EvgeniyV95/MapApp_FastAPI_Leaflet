"""Тесты эндпоинта маршрута без реального графа: подмена find_route.

Сам pgr_dijkstra требует собранного графа (pgRouting + слой дорог),
поэтому бизнес-логику роутера проверяем через monkeypatch.
"""

import routers.route as route_module
from routing import RoutingNotReady

GOOD_RESULT = {
    "type": "FeatureCollection",
    "length_m": 1200,
    "time_min": 15.0,
    "snapped_m": {"start": 10, "end": 20},
    "warnings": [],
    "features": [{
        "type": "Feature",
        "properties": {"kind": "route"},
        "geometry": {"type": "LineString", "coordinates": [[20.5, 54.7], [20.6, 54.8]]},
    }],
}

QUERY = ("start_lat=54.7&start_lon=20.5&end_lat=54.8&end_lon=20.6"
         "&mode=walk")


async def test_route_503_when_not_ready(client, monkeypatch):
    async def fake(*args, **kwargs):
        raise RoutingNotReady("граф не построен")

    monkeypatch.setattr(route_module, "find_route", fake)
    r = await client.get("/api/route?" + QUERY)
    assert r.status_code == 503
    assert "граф" in r.json()["detail"]


async def test_route_404_when_unreachable(client, monkeypatch):
    async def fake(*args, **kwargs):
        return None

    monkeypatch.setattr(route_module, "find_route", fake)
    r = await client.get("/api/route?" + QUERY)
    assert r.status_code == 404


async def test_route_ok_geojson(client, monkeypatch):
    async def fake(*args, **kwargs):
        return GOOD_RESULT

    monkeypatch.setattr(route_module, "find_route", fake)
    r = await client.get("/api/route?" + QUERY)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/geo+json")
    body = r.json()
    assert body["length_m"] == 1200
    assert body["time_min"] == 15.0
    assert body["snapped_m"]["start"] == 10


async def test_route_bad_mode(client):
    r = await client.get("/api/route?" + QUERY + "&mode=flying")
    assert r.status_code == 422


async def test_route_missing_points(client):
    r = await client.get("/api/route?start_lat=54.7&start_lon=20.5")
    assert r.status_code == 422