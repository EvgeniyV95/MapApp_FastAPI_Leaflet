"""Маршруты: HTTP-эндпоинт над routing.py (пешеход и автомобиль)."""

import json
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_session
from routing import RoutingNotReady, find_route

router = APIRouter(prefix="/api/route", tags=["Route"])


@router.get("")
async def get_route(
    start_lat: float = Query(ge=-90, le=90),
    start_lon: float = Query(ge=-180, le=180),
    end_lat: float = Query(ge=-90, le=90),
    end_lon: float = Query(ge=-180, le=180),
    layer: Literal["both", "osm"] = Query(
        "both", description="Сеть дорог"),
    mode: Literal["walk", "car"] = Query(
        "walk", description="Способ передвижения"),
    session: AsyncSession = Depends(get_session),
):
    """Маршрут между двумя точками: пешком или на автомобиле.

    Ответ — GeoJSON FeatureCollection с одной фичей-линией; метаданные:
    length_m (метры), time_min (минуты: пешком или по профилю скоростей),
    snapped_m (насколько кликнутые точки отстоят от сети) и warnings.
    """
    try:
        result = await find_route(
            session, layer, start_lat, start_lon, end_lat, end_lon, mode=mode)
    except RoutingNotReady as e:
        raise HTTPException(503, str(e))
    if result is None:
        raise HTTPException(
            404, "Маршрут не найден: точки не связаны дорожной сетью"
        )
    return Response(
        content=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
        media_type="application/geo+json",
    )
