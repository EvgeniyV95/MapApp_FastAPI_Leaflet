"""Интеграционные тесты аутентификации (нужен PostGIS)."""


async def test_register_ok(client):
    r = await client.post("/api/auth/register",
                    json={"email": "a@example.com", "password": "password1"})
    assert r.status_code == 201
    body = r.json()
    assert body["email"] == "a@example.com"
    assert "id" in body


async def test_register_duplicate(client):
    payload = {"email": "dup@example.com", "password": "password1"}
    r = await client.post("/api/auth/register", json=payload)
    assert r.status_code == 201
    r = await client.post("/api/auth/register", json=payload)
    assert r.status_code == 409


async def test_login_ok(client):
    payload = {"email": "l@example.com", "password": "password1"}
    await client.post("/api/auth/register", json=payload)
    r = await client.post("/api/auth/login", json=payload)
    assert r.status_code == 200
    assert r.json()["token_type"] == "bearer"
    assert len(r.json()["access_token"]) > 20


async def test_login_wrong_password(client):
    await client.post("/api/auth/register",
                json={"email": "w@example.com", "password": "password1"})
    r = await client.post("/api/auth/login",
                    json={"email": "w@example.com", "password": "wrong-pass"})
    assert r.status_code == 401


async def test_login_unknown_email(client):
    r = await client.post("/api/auth/login",
                    json={"email": "ghost@example.com", "password": "whatever1"})
    assert r.status_code == 401
    # Ответ неотличим от «неверный пароль» — нет раскрытия существования аккаунта
    assert r.json()["detail"] == "Неверный email или пароль"


async def test_mutation_without_token(client):
    r = await client.post("/api/pois", json={"name": "x", "lat": 54.7, "lon": 20.5})
    assert r.status_code == 401


async def test_mutation_with_garbage_token(client):
    r = await client.post("/api/pois",
                    json={"name": "x", "lat": 54.7, "lon": 20.5},
                    headers={"Authorization": "Bearer garbage"})
    assert r.status_code == 401
