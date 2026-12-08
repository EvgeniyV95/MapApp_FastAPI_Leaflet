"""Юнит-тесты security.py: bcrypt-хэши и JWT (без БД)."""

from datetime import datetime, timedelta, timezone

import jwt
import pytest
from jwt.exceptions import ExpiredSignatureError, InvalidSignatureError

from security import (ALGORITHM, SECRET_KEY, create_token, decode_token,
                      hash_password, verify_password)


def test_hash_and_verify_roundtrip():
    h = hash_password("p@ssw0rd-тест")
    assert h != "p@ssw0rd-тест"
    assert h.startswith("$2")          # bcrypt-формат
    assert verify_password("p@ssw0rd-тест", h)


def test_verify_wrong_password():
    h = hash_password("correct")
    assert verify_password("wrong", h) is False


def test_hash_is_salted():
    assert hash_password("same") != hash_password("same")


def test_token_roundtrip():
    token = create_token(42)
    assert decode_token(token) == 42


def test_expired_token_rejected():
    payload = {"sub": "1", "exp": datetime.now(timezone.utc) - timedelta(hours=1)}
    token = jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)
    with pytest.raises(ExpiredSignatureError):
        decode_token(token)


def test_tampered_token_rejected():
    token = create_token(1)
    with pytest.raises((InvalidSignatureError, Exception)):
        decode_token(token + "x")


def test_sub_not_a_number_rejected():
    payload = {"sub": "not-a-number",
               "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    token = jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)
    with pytest.raises(ValueError):
        decode_token(token)
