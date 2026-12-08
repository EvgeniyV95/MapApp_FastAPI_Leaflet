"""Юнит-тесты чистой логики: bbox, геометрия, SQL-сборка, GeoJSON."""

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routers.layers import _as_geometry, _as_props, build_feature_collection, parse_bbox
from routing import _edges_sql, _oriented_parts, haversine_m


# ---------- parse_bbox ----------

def test_parse_bbox_ok():
    assert parse_bbox("20.4,54.6,20.6,54.8") == (20.4, 54.6, 20.6, 54.8)


def test_parse_bbox_int_values():
    assert parse_bbox("0,0,1,1") == (0.0, 0.0, 1.0, 1.0)


def test_parse_bbox_three_values():
    with pytest.raises(HTTPException) as e:
        parse_bbox("1,2,3")
    assert e.value.status_code == 400


def test_parse_bbox_not_numeric():
    with pytest.raises(HTTPException) as e:
        parse_bbox("a,b,c,d")
    assert e.value.status_code == 400


def test_parse_bbox_lon_out_of_range():
    with pytest.raises(HTTPException):
        parse_bbox("-181,0,180,1")
    with pytest.raises(HTTPException):
        parse_bbox("0,0,181,1")


def test_parse_bbox_lat_out_of_range():
    with pytest.raises(HTTPException):
        parse_bbox("0,-91,1,1")


def test_parse_bbox_inverted():
    with pytest.raises(HTTPException):
        parse_bbox("10,0,5,1")     # min_lon > max_lon
    with pytest.raises(HTTPException):
        parse_bbox("0,10,1,5")     # min_lat > max_lat


# ---------- нормализация GeoJSON ----------

def test_as_geometry_parses_string():
    assert _as_geometry('{"type": "Point"}') == {"type": "Point"}


def test_as_geometry_null():
    assert _as_geometry(None) is None


def test_as_props_string_dict_none():
    assert _as_props('{"name": "x"}') == {"name": "x"}
    assert _as_props({"name": "x"}) == {"name": "x"}
    assert _as_props(None) == {}


def test_build_feature_collection_meta():
    rows = [
        SimpleNamespace(fid=1, geometry='{"type": "Point", "coordinates": [1, 2]}',
                        properties='{"name": "Кафе"}'),
        SimpleNamespace(fid=2, geometry=None, properties=None),
    ]
    fc = build_feature_collection(rows, limit=10)
    assert fc["type"] == "FeatureCollection"
    assert fc["count"] == 2
    assert fc["truncated"] is False
    assert fc["features"][0]["geometry"] == {"type": "Point", "coordinates": [1, 2]}
    assert fc["features"][0]["properties"] == {"name": "Кафе"}
    assert fc["features"][1]["geometry"] is None
    assert fc["features"][1]["properties"] == {}


def test_build_feature_collection_truncated():
    rows = [SimpleNamespace(fid=i, geometry=None, properties={}) for i in range(3)]
    assert build_feature_collection(rows, limit=3)["truncated"] is True


# ---------- haversine ----------

def test_haversine_zero():
    assert haversine_m(54.7, 20.5, 54.7, 20.5) == 0.0


def test_haversine_one_degree_lat():
    # 1° широты ≈ 111 км, допуск 1%
    d = haversine_m(54.0, 20.0, 55.0, 20.0)
    assert abs(d - 111_195) / 111_195 < 0.01


# ---------- _oriented_parts ----------

def test_oriented_forward():
    geom = {"type": "LineString", "coordinates": [[0, 0], [1, 1]]}
    parts = _oriented_parts(geom, [0.1, 0.1])
    assert parts == [[[0, 0], [1, 1]]]


def test_oriented_reversed():
    geom = {"type": "LineString", "coordinates": [[0, 0], [1, 1]]}
    parts = _oriented_parts(geom, [0.9, 0.9])
    assert parts == [[[1, 1], [0, 0]]]


def test_oriented_multilinestring_reversed():
    geom = {"type": "MultiLineString",
            "coordinates": [[[0, 0], [1, 1]], [[2, 2], [3, 3]]]}
    parts = _oriented_parts(geom, [2.9, 2.9])
    assert parts == [[[3, 3], [2, 2]], [[1, 1], [0, 0]]]


def test_oriented_empty():
    assert _oriented_parts({"type": "LineString", "coordinates": []}, [0, 0]) == []


# ---------- _edges_sql ----------

def test_edges_sql_walk():
    sql = _edges_sql("osm", "walk")
    assert "reverse_cost" not in sql
    assert "highway NOT IN" in sql
    assert "layer = 'osm'" in sql


def test_edges_sql_car():
    sql = _edges_sql("osm", "car")
    assert "car_speed IS NOT NULL" in sql
    assert "reverse_cost" in sql
    assert "CASE WHEN oneway THEN -1" in sql
