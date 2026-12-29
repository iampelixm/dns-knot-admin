"""Эндпоинты установки MCP: только для авторизованных, скрипт с токеном."""

from __future__ import annotations

import os
import tempfile
from base64 import urlsafe_b64encode

import jwt
import pytest
from fastapi.testclient import TestClient

from app import db as _db

JWT_SECRET = "test-jwt-secret-for-testing"
TOKEN = jwt.encode({"sub": "admin"}, JWT_SECRET, algorithm="HS256")
_AUTH = {"Authorization": f"Bearer {TOKEN}"}
_ENCRYPTION_KEY = urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode()


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = tempfile.mktemp(suffix=".db")
    monkeypatch.setattr(_db, "DB_PATH", tmp)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY", _ENCRYPTION_KEY)
    monkeypatch.setenv("DNSADMIN_PUBLIC_URL", "https://dnsadmin.example")
    _db.migrate()
    yield
    if os.path.exists(tmp):
        os.unlink(tmp)


@pytest.fixture
def client() -> TestClient:
    from app.main import app

    return TestClient(app)


def test_install_requires_auth(client: TestClient) -> None:
    assert client.get("/api/mcp/install.sh").status_code == 401
    assert client.get("/api/mcp/server.py").status_code == 401


def test_install_script_has_token(client: TestClient) -> None:
    resp = client.get("/api/mcp/install.sh", headers=_AUTH)
    assert resp.status_code == 200
    body = resp.text
    assert "dnsa_" in body
    assert "https://dnsadmin.example" in body
    assert "opencode mcp add dnsadmin" in body
    # токен реально создан и действует
    token = body.split('TOKEN="', 1)[1].split('"', 1)[0]
    assert client.get("/api/zones", headers={"Authorization": f"Bearer {token}"}).status_code == 200


def test_install_script_rotates_token(client: TestClient) -> None:
    first = client.get("/api/mcp/install.sh", headers=_AUTH).text
    second = client.get("/api/mcp/install.sh", headers=_AUTH).text
    t1 = first.split('TOKEN="', 1)[1].split('"', 1)[0]
    t2 = second.split('TOKEN="', 1)[1].split('"', 1)[0]
    assert t1 != t2
    assert client.get("/api/zones", headers={"Authorization": f"Bearer {t1}"}).status_code == 401
    assert client.get("/api/zones", headers={"Authorization": f"Bearer {t2}"}).status_code == 200
