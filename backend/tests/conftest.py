"""集成测试夹具：本地 Postgres + fakeredis + 内置角色用户。"""
import os
import uuid

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://lab@127.0.0.1:17790/lab")
os.environ.setdefault("JWT_SECRET", "0123456789abcdef0123456789abcdef")

import fakeredis  # noqa: E402

from src import cache  # noqa: E402
from src.database import pool  # noqa: E402
from src.enums import Role  # noqa: E402
from src.models import users  # noqa: E402
from src.security import password_digest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _fake_redis():
    fake = fakeredis.FakeRedis()
    original = cache.client
    cache.client = fake
    yield fake
    cache.client = original


@pytest.fixture(scope="session")
def client():
    # 由 TestClient 的 lifespan 负责 pool.open/migrate/pool.close，全程只起一次。
    from fastapi.testclient import TestClient

    from src.app import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="session")
def accounts(client):
    created = {}
    with pool.connection() as conn:
        for role in Role:
            username = f"shift-{role.value}"
            user = users.by_username(conn, username)
            if user is None:
                user_id = uuid.uuid4()
                conn.execute(
                    "INSERT INTO users(id, username, role, password_hash) VALUES (%s,%s,%s,%s)",
                    (user_id, username, role.value, password_digest("Shift-test-2026!")),
                )
                user = users.by_username(conn, username)
            created[role.value] = user
    return created


@pytest.fixture
def auth_headers(client, accounts):
    def login(role):
        response = client.post(
            "/api/auth/login",
            json={"username": f"shift-{role}", "password": "Shift-test-2026!"},
        )
        assert response.status_code == 200, response.text
        token = response.json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    return login
