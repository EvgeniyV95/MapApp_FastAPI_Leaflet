"""Криптографические примитивы: хэширование паролей и JWT-токены.

Пароли — bcrypt напрямую (без passlib: библиотека не обновляется с 2020
года и несовместима с bcrypt 4.1+). Токены — HS256 с TTL 12 часов.
"""

import os
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from dotenv import load_dotenv

# Читает .env из корня проекта (то место, откуда запускается main.py).
# Вызов до чтения SECRET_KEY — иначе фолбэк сработает раньше, чем файл.
load_dotenv()

#: Секрет для подписи токенов. В продакшене задаётся только через окружение;
#: dev-фолбэк годится исключительно для локальной разработки.
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
ALGORITHM = "HS256"
TOKEN_TTL = timedelta(hours=12)


def hash_password(password: str) -> str:
    """Вычисляет bcrypt-хэш пароля для хранения в БД."""
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    """Проверяет пароль против сохранённого bcrypt-хэша."""
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def create_token(user_id: int) -> str:
    """Создаёт JWT доступа для пользователя со сроком жизни TOKEN_TTL.

    Args:
        user_id: Идентификатор пользователя, кладётся в claim sub.

    Returns:
        Подписанный JWT-токен строкой.
    """
    payload = {"sub": str(user_id), "exp": datetime.now(timezone.utc) + TOKEN_TTL}
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def decode_token(token: str) -> int:
    """Разбирает и проверяет JWT, возвращает id пользователя.

    Бросает jwt.InvalidTokenError при неверной подписи или истёкшем
    сроке — вызывающий код обязан это перехватить.
    """
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    return int(payload["sub"])
