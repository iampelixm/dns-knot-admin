"""Scoped API-токены: выдача, права на чтение/запись, ограничение зонами."""

from __future__ import annotations

import os
import tempfile
from base64 import urlsafe_b64encode
from unittest.mock import MagicMock

import jwt
import pytest
from fastapi.testclient import TestClient

from app import db as _db

JWT_SECRET = "test-jwt-secret-for-testing"
TOKEN = jwt.encode({"sub": "admin"}, JWT_SECRET, algorithm="HS256")
_AUTH = {"Authorization": f"Bearer {TOKEN}"}
_ENCRYPTION_KEY = urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode()

ZONE = "example.com"
ZONE_TEXT = """\
$ORIGIN example.com.
$TTL 300
@ IN SOA ns1.example.com. hostmaster.example.com. (
  2026122901 ; serial
  7200 ; refresh
  3600 ; retry
  1209600 ; expire
  300 ; minimum
)
@ IN NS ns1.example.com.
@ IN A 1.2.3.4
www IN A 5.6.7.8
"""


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = tempfile.mktemp(suffix=".db")
    monkeypatch.setattr(_db, "DB_PATH", tmp)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY", _ENCRYPTION_KEY)
    _db.migrate()
    yield
    if os.path.exists(tmp):
        os.unlink(tmp)


@pytest.fixture
def client() -> TestClient:
    from app.main import app

    return TestClient(app)


@pytest.fixture(autouse=True)
def fake_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    cm = MagicMock()
    cm.data = {f"{ZONE}.zone": ZONE_TEXT}
    core = MagicMock()
    core.read_namespaced_config_map.return_value = cm
    monkeypatch.setattr("app.main.get_clients", lambda: (core, MagicMock()))
    monkeypatch.setattr(
        "app.main._apply_zone_update",
        lambda zone, content, **kw: {"status": "ok", "version_id": "1"},
    )


def _make_token(client: TestClient, **body) -> str:
    payload = {"name": "agent", "scope": "read", "zones": ["*"], **body}
    resp = client.post("/api/tokens", headers=_AUTH, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()["token"]


def test_create_requires_admin(client: TestClient) -> None:
    token = _make_token(client, scope="write")
    resp = client.post(
        "/api/tokens",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "x"},
    )
    assert resp.status_code == 403


def test_read_token_can_read(client: TestClient) -> None:
    token = _make_token(client)
    resp = client.get(
        f"/api/zones/{ZONE}/records", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200


def test_read_token_cannot_write(client: TestClient) -> None:
    token = _make_token(client)
    resp = client.post(
        f"/api/zones/{ZONE}/records",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "api", "rtype": "A", "value": "9.9.9.9"},
    )
    assert resp.status_code == 403


def test_write_token_can_write(client: TestClient) -> None:
    token = _make_token(client, scope="write")
    resp = client.post(
        f"/api/zones/{ZONE}/records",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "api", "rtype": "A", "value": "9.9.9.9"},
    )
    assert resp.status_code == 201, resp.text


def test_zone_scoped_token(client: TestClient) -> None:
    token = _make_token(client, scope="write", zones=[ZONE])
    headers = {"Authorization": f"Bearer {token}"}
    ok = client.post(
        f"/api/zones/{ZONE}/records",
        headers=headers,
        json={"name": "api", "rtype": "A", "value": "9.9.9.9"},
    )
    assert ok.status_code == 201
    denied = client.post(
        "/api/zones/other.com/records",
        headers=headers,
        json={"name": "api", "rtype": "A", "value": "9.9.9.9"},
    )
    assert denied.status_code == 403


def test_scoped_token_cannot_change_knot_conf(client: TestClient) -> None:
    token = _make_token(client, scope="write", zones=[ZONE])
    resp = client.put(
        "/api/zones/other.com",
        headers={"Authorization": f"Bearer {token}"},
        json={"content": ""},
    )
    assert resp.status_code == 403


def test_revoke(client: TestClient) -> None:
    resp = client.post("/api/tokens", headers=_AUTH, json={"name": "tmp", "scope": "read"})
    body = resp.json()
    token, token_id = body["token"], body["id"]

    assert client.post(f"/api/tokens/{token_id}/revoke", headers=_AUTH).status_code == 200
    assert (
        client.get(
            f"/api/zones/{ZONE}/records", headers={"Authorization": f"Bearer {token}"}
        ).status_code
        == 401
    )


def test_plaintext_not_stored(client: TestClient) -> None:
    token = _make_token(client)
    listed = client.get("/api/tokens", headers=_AUTH).json()["tokens"]
    assert all(token not in str(t) for t in listed)
    assert all("token_hash" not in t for t in listed)
