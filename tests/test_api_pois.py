"""Интеграционные тесты CRUD пользовательских точек (нужен PostGIS)."""

import pytest


async def _create(client, headers, name="Точка", lat=54.7, lon=20.5, type_="park"):
    r = await client.post("/api/pois",
                          json={"name": name, "lat": lat, "lon": lon, "type": type_},
                          headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def test_create_returns_201_and_fields(client, user):
    poi = await _create(client, user["headers"])
    assert poi["name"] == "Точка"
    assert poi["type"] == "park"
    assert poi["lat"] == 54.7 and poi["lon"] == 20.5
    assert "id" in poi


async def test_create_requires_auth(client):
    r = await client.post("/api/pois", json={"lat": 54.7, "lon": 20.5})
    assert r.status_code == 401


async def test_list_contains_created(client, user):
    poi = await _create(client, user["headers"])
    r = await client.get("/api/pois", headers=user["headers"])
    assert r.status_code == 200
    body = r.json()
    assert body["count"] >= 1
    assert any(i["id"] == poi["id"] for i in body["items"])


async def test_list_filter_by_type(client, user):
    await _create(client, user["headers"], type_="park")
    await _create(client, user["headers"], name="Музей", type_="museum")
    r = await client.get("/api/pois?type=museum", headers=user["headers"])
    types = {i["type"] for i in r.json()["items"]}
    assert types == {"museum"}


async def test_patch_name_and_type(client, user):
    poi = await _create(client, user["headers"])
    r = await client.patch(f"/api/pois/{poi['id']}",
                           json={"name": "Обновлено", "type": "sight"},
                           headers=user["headers"])
    assert r.status_code == 200
    assert r.json()["name"] == "Обновлено"
    assert r.json()["type"] == "sight"


async def test_patch_requires_coords_as_pair(client, user):
    poi = await _create(client, user["headers"])
    r = await client.patch(f"/api/pois/{poi['id']}",
                           json={"lat": 54.8}, headers=user["headers"])
    assert r.status_code == 400


async def test_patch_coords_roundtrip(client, user):
    poi = await _create(client, user["headers"])
    r = await client.patch(f"/api/pois/{poi['id']}",
                           json={"lat": 54.9, "lon": 20.9}, headers=user["headers"])
    assert r.status_code == 200
    assert r.json()["lat"] == pytest.approx(54.9)
    assert r.json()["lon"] == pytest.approx(20.9)


async def test_patch_foreign_point_is_404(client, user, other_user):
    poi = await _create(client, user["headers"])
    r = await client.patch(f"/api/pois/{poi['id']}",
                           json={"name": "взломано"}, headers=other_user["headers"])
    assert r.status_code == 404


async def test_delete_ok_then_404(client, user):
    poi = await _create(client, user["headers"])
    r = await client.delete(f"/api/pois/{poi['id']}", headers=user["headers"])
    assert r.status_code == 204
    r = await client.delete(f"/api/pois/{poi['id']}", headers=user["headers"])
    assert r.status_code == 404


async def test_delete_foreign_point_is_404(client, user, other_user):
    poi = await _create(client, user["headers"])
    r = await client.delete(f"/api/pois/{poi['id']}", headers=other_user["headers"])
    assert r.status_code == 404


async def test_nearby_finds_own_point(client, user):
    poi = await _create(client, user["headers"], lat=54.71, lon=20.51)
    r = await client.get("/api/pois/nearby?lat=54.7101&lon=20.5101&radius_m=200",
                         headers=user["headers"])
    assert r.status_code == 200
    items = r.json()
    assert any(i["id"] == poi["id"] for i in items)
    assert all("distance_m" in i for i in items)


async def test_nearby_sorted_by_distance(client, session, user):
    from sqlalchemy import text
    from database import SCHEMA

    # Две точки на разном удалении от (54.7, 20.5)
    async with session() as s:
        for lat, lon in ((54.7, 20.5), (54.75, 20.55)):
            await s.execute(text(
                f'INSERT INTO "{SCHEMA}".user_pois (name, owner_id, geom) '
                f"SELECT 'p', u.id, ST_Multi(ST_SetSRID("
                f"ST_MakePoint({lon}, {lat}), 4326)) "
                f'FROM "{SCHEMA}".users u WHERE u.email = :email'),
                {"email": user["email"]})
        await s.commit()

    r = await client.get("/api/pois/nearby?lat=54.7&lon=20.5&radius_m=10000",
                         headers=user["headers"])
    dists = [i["distance_m"] for i in r.json()]
    assert dists == sorted(dists)
    assert dists[0] == 0


async def test_geojson_layer_shape(client, user):
    poi = await _create(client, user["headers"])
    r = await client.get("/api/pois/pois-geojson", headers=user["headers"])
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/geo+json")
    fc = r.json()
    assert fc["type"] == "FeatureCollection"
    feature = next(f for f in fc["features"] if f["id"] == poi["id"])
    assert feature["geometry"]["type"] == "Point"
    assert feature["properties"]["name"] == "Точка"
    assert "geom" not in feature["properties"]
    assert "fid" not in feature["properties"]


@pytest.mark.xfail(reason="GET /api/pois и pois-geojson не фильтруют по owner_id — "
                          "точки всех пользователей видны каждому (см. обзор кода)")
async def test_user_pois_are_private(client, user, other_user):
    other_poi = await _create(client, other_user["headers"], name="Чужая")
    r = await client.get("/api/pois", headers=user["headers"])
    assert all(i["id"] != other_poi["id"] for i in r.json()["items"])
