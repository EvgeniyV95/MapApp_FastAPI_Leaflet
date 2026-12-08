"""Юнит-тесты Pydantic-контрактов: валидация входа до эндпоинтов."""

import pytest
from pydantic import ValidationError

from schemas import POICreate, POIUpdate, UserCreate


def test_poi_create_ok():
    p = POICreate(name="Музей", lat=54.7, lon=20.5, type="museum")
    assert p.type == "museum"


def test_poi_create_default_type():
    p = POICreate(lat=0.0, lon=0.0)
    assert p.type == "other"
    assert p.name is None


@pytest.mark.parametrize("lat, lon", [(91, 0), (-91, 0), (0, 181), (0, -181)])
def test_poi_create_out_of_range(lat, lon):
    with pytest.raises(ValidationError):
        POICreate(lat=lat, lon=lon)


def test_poi_create_bad_type():
    with pytest.raises(ValidationError):
        POICreate(lat=0.0, lon=0.0, type="крепость")


def test_poi_update_partial():
    assert POIUpdate(name="Новое").model_dump(exclude_unset=True) == {"name": "Новое"}
    assert POIUpdate().model_dump(exclude_unset=True) == {}


def test_user_create_password_too_short():
    with pytest.raises(ValidationError):
        UserCreate(email="a@b.ru", password="short")


def test_user_create_password_max_length():
    with pytest.raises(ValidationError):
        UserCreate(email="a@b.ru", password="x" * 129)
