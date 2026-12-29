"""Записи зоны: логика records.py и CRUD API поверх ConfigMap."""

from __future__ import annotations

import os
import tempfile
from base64 import urlsafe_b64encode

import jwt
import pytest
from fastapi.testclient import TestClient

from app import db as _db
from app import records as rl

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
mail IN A 5.6.7.9
@ IN MX 10 mx.example.com.
txt IN TXT "hello world"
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


@pytest.fixture
def apply_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Подменить применение зоны: не ходим в Kubernetes."""
    calls: list[tuple[str, str]] = []

    def fake_apply(zone_name: str, content: str, *, version_source: str | None = "api"):
        calls.append((zone_name, content))
        return {"status": "ok", "version_id": "1"}

    monkeypatch.setattr("app.main._apply_zone_update", fake_apply)
    return calls


# ── Логика ──


def test_list_records_has_stable_ids() -> None:
    first = rl.list_records(ZONE, ZONE_TEXT)
    second = rl.list_records(ZONE, ZONE_TEXT)
    assert [r["id"] for r in first] == [r["id"] for r in second]
    www = next(r for r in first if r["name"] == "www")
    assert www["fqdn"] == "www.example.com."
    assert www["value"] == "5.6.7.8"


def test_record_id_ignores_ttl() -> None:
    a = rl.record_id(ZONE, "www", "A", "5.6.7.8")
    assert rl.record_id(ZONE, "www.example.com.", "a", "5.6.7.8") == a


def test_add_record_and_render() -> None:
    form, rec, created = rl.add_record(
        ZONE, ZONE_TEXT, name="api", rtype="A", value="9.9.9.9", ttl=120
    )
    assert created is True
    assert rec["fqdn"] == "api.example.com."
    text = rl.render(ZONE, form)
    assert "api 120 IN A 9.9.9.9" in text


def test_add_duplicate_is_noop() -> None:
    form, rec, created = rl.add_record(ZONE, ZONE_TEXT, name="www", rtype="A", value="5.6.7.8")
    assert created is False
    assert len(rl.list_records(ZONE, rl.render(ZONE, form))) == len(
        rl.list_records(ZONE, ZONE_TEXT)
    )


def test_cname_conflict_rejected() -> None:
    with pytest.raises(rl.RecordError) as e:
        rl.add_record(ZONE, ZONE_TEXT, name="www", rtype="CNAME", value="other.example.com")
    assert e.value.code == "conflict"

    with pytest.raises(rl.RecordError):
        rl.add_record(ZONE, ZONE_TEXT, name="alias", rtype="CNAME", value="www.example.com")
        rl.add_record(
            ZONE,
            rl.render(ZONE, rl.add_record(ZONE, ZONE_TEXT, name="alias", rtype="CNAME", value="www.example.com")[0]),
            name="alias",
            rtype="A",
            value="1.1.1.1",
        )


def test_invalid_value_rejected() -> None:
    with pytest.raises(rl.RecordError):
        rl.add_record(ZONE, ZONE_TEXT, name="bad", rtype="A", value="999.1.1.1")


def test_update_and_delete() -> None:
    rec = next(r for r in rl.list_records(ZONE, ZONE_TEXT) if r["name"] == "www")
    form, updated = rl.update_record(ZONE, ZONE_TEXT, rec["id"], value="5.6.7.10", ttl=60)
    assert updated["value"] == "5.6.7.10"
    assert updated["id"] != rec["id"]

    form2, removed = rl.delete_record(ZONE, rl.render(ZONE, form), updated["id"])
    assert removed["value"] == "5.6.7.10"
    assert not any(r["name"] == "www" for r in rl.list_records(ZONE, rl.render(ZONE, form2)))


def test_delete_records_bulk_requires_filter() -> None:
    with pytest.raises(rl.RecordError):
        rl.delete_records(ZONE, ZONE_TEXT)


def test_delete_records_bulk() -> None:
    form, removed = rl.delete_records(ZONE, ZONE_TEXT, rtype="A")
    assert len(removed) >= 3
    assert not any(r["rtype"] == "A" for r in rl.list_records(ZONE, rl.render(ZONE, form)))


# ── API ──


@pytest.fixture
def fake_cm(monkeypatch: pytest.MonkeyPatch) -> dict:
    from unittest.mock import MagicMock

    cm = MagicMock()
    cm.data = {f"{ZONE}.zone": ZONE_TEXT, "knot.conf": ""}
    core = MagicMock()
    core.read_namespaced_config_map.return_value = cm
    monkeypatch.setattr("app.main.get_clients", lambda: (core, MagicMock()))
    return cm.data


def test_api_list(client: TestClient, fake_cm: dict) -> None:
    resp = client.get(f"/api/zones/{ZONE}/records", headers=_AUTH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["count"] == len(body["records"])


def test_api_requires_auth(client: TestClient, fake_cm: dict) -> None:
    assert client.get(f"/api/zones/{ZONE}/records").status_code == 401


def test_api_create(client: TestClient, fake_cm: dict, apply_calls: list) -> None:
    resp = client.post(
        f"/api/zones/{ZONE}/records",
        headers=_AUTH,
        json={"name": "api", "rtype": "A", "value": "9.9.9.9", "ttl": 42},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["record"]["fqdn"] == "api.example.com."
    assert len(apply_calls) == 1
    assert "api 42 IN A 9.9.9.9" in apply_calls[0][1]


def test_api_create_dry_run_does_not_apply(
    client: TestClient, fake_cm: dict, apply_calls: list
) -> None:
    resp = client.post(
        f"/api/zones/{ZONE}/records?dry_run=true",
        headers=_AUTH,
        json={"name": "api", "rtype": "A", "value": "9.9.9.9"},
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "dry_run"
    assert apply_calls == []


def test_api_update_and_delete(client: TestClient, fake_cm: dict, apply_calls: list) -> None:
    rec = next(r for r in rl.list_records(ZONE, ZONE_TEXT) if r["name"] == "www")
    resp = client.put(
        f"/api/zones/{ZONE}/records/{rec['id']}",
        headers=_AUTH,
        json={"value": "5.6.7.11"},
    )
    assert resp.status_code == 200, resp.text
    new_id = resp.json()["record"]["id"]
    fake_cm[f"{ZONE}.zone"] = apply_calls[-1][1]  # имитируем применённую зону

    resp = client.delete(f"/api/zones/{ZONE}/records/{new_id}", headers=_AUTH)
    assert resp.status_code == 200
    assert resp.json()["record"]["value"] == "5.6.7.11"


def test_api_delete_unknown(client: TestClient, fake_cm: dict, apply_calls: list) -> None:
    assert (
        client.delete(f"/api/zones/{ZONE}/records/deadbeef", headers=_AUTH).status_code == 404
    )


def test_api_bulk_delete(client: TestClient, fake_cm: dict, apply_calls: list) -> None:
    resp = client.delete(f"/api/zones/{ZONE}/records?rtype=A", headers=_AUTH)
    assert resp.status_code == 200
    assert resp.json()["removed"]
