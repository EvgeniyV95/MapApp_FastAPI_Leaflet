"""Pydantic-схемы: контракт входа и выхода API.

Классы описывают тела запросов и формы ответов; валидация типов,
диапазонов координат и длин строк выполняется до входа в эндпоинт.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: Допустимые категории точек; согласованы с <select> на фронтенде.
POI_TYPES = Literal["other", "sight", "park", "museum"]


class POICreate(BaseModel):
    """Тело POST /api/pois: создание точки."""

    name: str | None = Field(None, max_length=255)
    type: POI_TYPES = "other"
    lat: float = Field(ge=-90, le=90, description="Широта")
    lon: float = Field(ge=-180, le=180, description="Долгота")


class POIUpdate(BaseModel):
    """Тело PATCH /api/pois/{fid}: частичное обновление.

    Клиент присылает только изменяемые поля. lat и lon меняются парой —
    проверка парности делается в эндпоинте.
    """

    name: str | None = Field(None, max_length=255)
    type: POI_TYPES | None = None
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)


class POIOut(BaseModel):
    """Точка в ответе API. name может быть null, если не задан."""

    id: int
    lat: float
    lon: float
    name: str | None
    type: str | None = "other"

    model_config = ConfigDict(from_attributes=True)


class POIListOut(BaseModel):
    """Обёртка списка точек: массив + фактическое число записей страницы."""

    items: list[POIOut]
    count: int


class UserCreate(BaseModel):
    """Тело /api/auth/register и /api/auth/login."""

    email: str = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)


class TokenOut(BaseModel):
    """Ответ /api/auth/login: JWT-токен доступа."""

    access_token: str
    token_type: str = "bearer"
