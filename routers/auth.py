"""Аутентификация: регистрация, вход и зависимости авторизации.

Чтение API остаётся публичным; зависимости get_current_user (мягкая)
и require_user (обязательная) используются мутациями.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_session
from models import User
from schemas import TokenOut, UserCreate
from security import create_token, decode_token, hash_password, verify_password

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["Auth"])

#: Схема Bearer с auto_error=False, чтобы отсутствие заголовка означало
#: «аноним», а не ошибку 403 — так работает мягкая зависимость.
bearer = HTTPBearer(auto_error=False)


@router.post("/register", status_code=201)
async def register(data: UserCreate, session: AsyncSession = Depends(get_session)):
    """Регистрация нового пользователя.

    Создаёт запись с bcrypt-хэшем пароля. При повторном email — 409.
    Возвращает id и email созданного пользователя.
    """
    exists = await session.scalar(select(User).where(User.email == data.email))
    if exists:
        logger.warning("Регистрация отклонена: email уже занят (%s)", data.email)
        raise HTTPException(409, "Пользователь с таким email уже есть")
    user = User(email=data.email, password_hash=hash_password(data.password))
    session.add(user)
    await session.commit()
    await session.refresh(user)
    logger.info("Зарегистрирован пользователь id=%d (%s)", user.id, user.email)
    return {"id": user.id, "email": user.email}


@router.post("/login", response_model=TokenOut)
async def login(data: UserCreate, session: AsyncSession = Depends(get_session)):
    """Вход: сверяет пароль с bcrypt-хэшем и выдаёт JWT.

    Неверный email или пароль — одинаковый ответ 401, чтобы не раскрывать,
    существует ли аккаунт.
    """
    user = await session.scalar(select(User).where(User.email == data.email))
    if user is None:
        logger.warning("Логин: неизвестный email (%s)", data.email)
        raise HTTPException(401, "Неверный email или пароль")
    if not verify_password(data.password, user.password_hash):
        logger.warning("Логин: неверный пароль для %s (user_id=%d)", user.email, user.id)
        raise HTTPException(401, "Неверный email или пароль")
    logger.info("Успешный логин user_id=%d (%s)", user.id, user.email)
    return TokenOut(access_token=create_token(user.id))


async def get_current_user(
    cred: HTTPAuthorizationCredentials | None = Depends(bearer),
    session: AsyncSession = Depends(get_session),
) -> User | None:
    """Мягкая зависимость: пользователь из токена или None для анонима.

    Используется публичными эндпоинтами, где авторизация опциональна.
    Недействительный или просроченный токен — 401 (клиент явно прислал
    заголовок, но он не принят).
    """
    if cred is None:
        return None
    try:
        user_id = decode_token(cred.credentials)
    except Exception:
        logger.warning("Отклонён недействительный токен")
        raise HTTPException(401, "Недействительный токен")
    return await session.get(User, user_id)


async def require_user(user: User | None = Depends(get_current_user)) -> User:
    """Обязательная зависимость для мутаций: аноним получает 401."""
    if user is None:
        raise HTTPException(401, "Требуется авторизация")
    return user
