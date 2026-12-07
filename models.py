"""ORM-модели проекта: справочники POI, пользователи, свои точки.

Все таблицы живут в схеме map_app1. Геометрия — PostGIS-типы в SRID 4326
(WGS 84). Справочные таблицы _poi_* только читаются приложением — их
структура и данные формируются внешним импортом.
"""

from datetime import datetime

from geoalchemy2 import Geometry
from sqlalchemy import Boolean, ForeignKey, String, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from database import SCHEMA


class Base(DeclarativeBase):
    """Общий базовый класс всех ORM-моделей; держит реестр таблиц (metadata)."""

    pass


class SpatialMixin:
    """Миксин гео-таблиц: первичный ключ fid.

    Геометрия объявляется в самой модели, потому что тип различается
    (MULTIPOINT у точечных слоёв, MULTIPOLYGON у площадных).
    """

    fid: Mapped[int] = mapped_column(primary_key=True)


class PoiFsqPoint(Base, SpatialMixin):
    """POI из Foursquare. Справочник, только чтение.

    Колонки (категории, адреса и т.п.) формируются внешним импортом.
    В таблице нет колонки type: атрибут type мапится на основную
    категорию точки из колонки cat_name.
    """

    __tablename__ = "_poi_fsq_point"      # было: "_poi-fsq-point"
    __table_args__ = {"schema": SCHEMA}

    geom = mapped_column(Geometry("MULTIPOINT", srid=4326))
    name = mapped_column(String, nullable=True)
    type = mapped_column("cat_name", String, nullable=True)


class PoiOsmPoint(Base, SpatialMixin):
    """POI из OpenStreetMap: точечные объекты (кафе, музеи и т.д.)."""

    __tablename__ = "_poi_osm_point"      # было: "_poi-osm-point"
    __table_args__ = {"schema": SCHEMA}

    geom = mapped_column(Geometry("MULTIPOINT", srid=4326))
    name = mapped_column(String, nullable=True)
    type = mapped_column(String(50), nullable=True)


class PoiOsmPolygon(Base, SpatialMixin):
    """POI из OpenStreetMap: площадные объекты (контуры зданий, парков)."""

    __tablename__ = "_poi_osm_polygon"    # было: "_poi-osm-point"
    __table_args__ = {"schema": SCHEMA}

    geom = mapped_column(Geometry("MULTIPOLYGON", srid=4326))
    name = mapped_column(String, nullable=True)
    type = mapped_column(String(50), nullable=True)


class User(Base):
    """Пользователь приложения. Пароль хранится только в виде bcrypt-хэша."""

    __tablename__ = "users"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class UserPoi(Base):
    """Пользовательская точка на карте.

    owner_id nullable: точки, созданные до появления авторизации,
    остаются «ничьими» — видны всем, но не редактируются никем.
    """

    __tablename__ = "user_pois"
    __table_args__ = {"schema": SCHEMA}

    fid: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey(f"{SCHEMA}.users.id"), nullable=True
    )
    geom = mapped_column(Geometry("MULTIPOINT", srid=4326))


class RouteEdge(Base):
    """Ребро графа маршрутизации (пешеход + автомобиль).

    Таблицу создаёт и наполняет само приложение при старте: из слоя
    highway_line_osm дампятся отдельные отрезки LineString. Колонки
    source/target и таблицу вершин добавляет pgRouting (pgr_createTopology),
    поэтому в маппинге они не объявлены — обращения к ним идут сырым SQL.

    highway — категория дороги из колонки HIGHWAY источника (lower);
    oneway — одностороннее движение (для автомобиля reverse_cost = -1);
    car_speed — скорость профиля, км/ч; NULL у непроезжих категорий.
    """

    __tablename__ = "route_edges"
    __table_args__ = {"schema": SCHEMA}

    id: Mapped[int] = mapped_column(primary_key=True)
    layer: Mapped[str] = mapped_column(String(16), index=True)
    cost: Mapped[float | None] = mapped_column()  # длина ребра в метрах
    highway: Mapped[str | None] = mapped_column(String(32), index=True)
    oneway: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False)
    car_speed: Mapped[float | None] = mapped_column()
    geom = mapped_column(Geometry("MULTILINESTRING", srid=4326))