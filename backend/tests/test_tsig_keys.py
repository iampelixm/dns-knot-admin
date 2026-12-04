"""Тесты routers/tsig_keys.py: TSIG-ключи поверх Secret (без секретов в БД)."""

from __future__ import annotations

import base64
import os
import tempfile
from base64 import urlsafe_b64encode
from typing import Any

import jwt
import pytest
from fastapi.testclient import TestClient

from app import db as _db
from app import tsig as _tsig

JWT_SECRET = "test-jwt-secret-for-testing"
TOKEN = jwt.encode({"sub": "admin"}, JWT_SECRET, algorithm="HS256")
_ENCRYPTION_KEY = urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode()

_AUTH = {"Authorization": f"Bearer {TOKEN}"}

_ZONE = """\
$ORIGIN example.com.
$TTL 300
@ IN SOA ns1.example.com. hostmaster.example.com. (
  2024010101
  3600
  900
  1209600
  300
)
@ IN NS ns1.example.com.
"""

_SECRET_YAML = """\
key:
  - id: secondary-01
    algorithm: hmac-sha256
    secret: c2VjcmV0LTE=
  - id: certmanager-key
    algorithm: hmac-sha256
    secret: c2VjcmV0LTI=

acl:
  - id: axfr-allowed
    action: transfer
    address: [77.106.252.16]
    key: secondary-01
  - id: update-allowed
    action: update
    key: [certmanager-key]
"""

_KNOT_CONF = """\
server:
  listen: 0.0.0.0@53

include: /etc/knot/conf.d/axfr.conf

zone:
  - domain: example.com
    file: /zones/example.com.zone
    acl: [axfr-allowed]
"""


class FakeCore:
    """Минимальный CoreV1Api: ConfigMap + Secret в памяти."""

    def __init__(self, secret_yaml: str | None = _SECRET_YAML) -> None:
        self.cm = type("CM", (), {})()
        self.cm.data = {"knot.conf": _KNOT_CONF, "example.com.zone": _ZONE}
        self.secret_yaml = secret_yaml

    def read_namespaced_config_map(self, name: str, namespace: str) -> Any:
        return self.cm

    def patch_namespaced_config_map(self, name: str, namespace: str, body: Any) -> None:
        self.cm.data = body.data

    def read_namespaced_secret(self, name: str, namespace: str) -> Any:
        sec = type("Sec", (), {})()
        sec.data = (
            {"axfr.conf": base64.b64encode(self.secret_yaml.encode()).decode()}
            if self.secret_yaml is not None
            else {}
        )
        sec.string_data = None
        return sec

    def replace_namespaced_secret(self, name: str, namespace: str, body: Any) -> None:
        raw = (body.data or {}).get("axfr.conf")
        self.secret_yaml = base64.b64decode(raw).decode() if raw else None


class FakeApps:
    def patch_namespaced_deployment(self, *a: Any, **kw: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = tempfile.mktemp(suffix=".db")
    monkeypatch.setattr(_db, "DB_PATH", tmp)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    _db.migrate()
    yield
    os.unlink(tmp)


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch) -> FakeCore:
    core = FakeCore()
    monkeypatch.setattr("app.main.get_clients", lambda: (core, FakeApps()))
    return core


@pytest.fixture
def client(cluster: FakeCore) -> TestClient:
    from app.main import app

    return TestClient(app)


class TestListKeys:
    def test_empty_secret(self, client: TestClient, cluster: FakeCore) -> None:
        cluster.secret_yaml = None
        resp = client.get("/api/tsig-keys", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json() == {"keys": []}

    def test_lists_keys_from_secret(self, client: TestClient) -> None:
        resp = client.get("/api/tsig-keys", headers=_AUTH)
        assert resp.status_code == 200
        keys = {k["key_id"]: k for k in resp.json()["keys"]}
        assert set(keys) == {"secondary-01", "certmanager-key"}
        assert keys["secondary-01"]["in_secret"] is True
        assert keys["secondary-01"]["scope"] == "axfr"
        assert keys["certmanager-key"]["scope"] == "dns_update"

    def test_scope_by_zone(self, client: TestClient) -> None:
        keys = {k["key_id"]: k for k in client.get("/api/tsig-keys", headers=_AUTH).json()["keys"]}
        # axfr-allowed закреплён за example.com, update-allowed — ни за одной зоной.
        assert keys["secondary-01"]["zones"] == ["example.com"]
        assert keys["certmanager-key"]["zones"] == []

    def test_secret_never_in_list(self, client: TestClient) -> None:
        body = client.get("/api/tsig-keys", headers=_AUTH).text
        assert "c2VjcmV0LTE=" not in body


class TestRevealSecret:
    def test_returns_secret(self, client: TestClient) -> None:
        resp = client.get("/api/tsig-keys/secondary-01/secret", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["secret"] == "c2VjcmV0LTE="

    def test_missing(self, client: TestClient) -> None:
        assert client.get("/api/tsig-keys/nope/secret", headers=_AUTH).status_code == 404


class TestCreateKey:
    def test_creates_in_secret(self, client: TestClient, cluster: FakeCore) -> None:
        resp = client.post(
            "/api/tsig-keys",
            headers=_AUTH,
            json={
                "key_id": "gitlab-deploy",
                "scope": "dns_update",
                "acls": [{"id": "gitlab-update", "action": "update", "address": ["10.0.0.0/8"]}],
            },
        )
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["key_id"] == "gitlab-deploy"
        assert len(body["secret"]) > 0

        # Секрет попал в Secret и НЕ попал в БД.
        model, _ = __import__("app.axfr_fragment_model", fromlist=["x"]).parse_axfr_fragment(cluster.secret_yaml)
        entry = {k.id: k for k in model.keys}["gitlab-deploy"]
        assert entry.secret == body["secret"]
        conn = _db.get_db()
        row = conn.execute("SELECT secret_encrypted FROM tsig_keys WHERE key_id='gitlab-deploy'").fetchone()
        conn.close()
        assert row["secret_encrypted"] == ""

    def test_scope_blocks_wrong_action(self, client: TestClient) -> None:
        resp = client.post(
            "/api/tsig-keys",
            headers=_AUTH,
            json={"key_id": "bad", "scope": "axfr", "acls": [{"id": "u", "action": "update"}]},
        )
        assert resp.status_code == 400

    def test_invalid_scope(self, client: TestClient) -> None:
        resp = client.post("/api/tsig-keys", headers=_AUTH, json={"key_id": "x", "scope": "root"})
        assert resp.status_code == 400

    def test_duplicate(self, client: TestClient) -> None:
        resp = client.post("/api/tsig-keys", headers=_AUTH, json={"key_id": "secondary-01"})
        assert resp.status_code == 409

    def test_invalid_key_id(self, client: TestClient) -> None:
        resp = client.post("/api/tsig-keys", headers=_AUTH, json={"key_id": "-bad-"})
        assert resp.status_code == 400


class TestAssignZones:
    def test_assign_and_remove(self, client: TestClient, cluster: FakeCore) -> None:
        # certmanager-key (update-allowed) назначим на example.com
        resp = client.put(
            "/api/tsig-keys/certmanager-key/zones",
            headers=_AUTH,
            json={"zones": ["example.com"]},
        )
        assert resp.status_code == 200, resp.text
        acl = _knot_acl(cluster.cm.data["knot.conf"], "example.com")
        assert "update-allowed" in acl and "axfr-allowed" in acl

        resp = client.put(
            "/api/tsig-keys/certmanager-key/zones",
            headers=_AUTH,
            json={"zones": []},
        )
        assert resp.status_code == 200
        acl = _knot_acl(cluster.cm.data["knot.conf"], "example.com")
        assert "update-allowed" not in acl and "axfr-allowed" in acl

    def test_unknown_zone(self, client: TestClient) -> None:
        resp = client.put(
            "/api/tsig-keys/certmanager-key/zones",
            headers=_AUTH,
            json={"zones": ["nope.example"]},
        )
        assert resp.status_code == 400


class TestRevokeAndDelete:
    def test_revoke_removes_from_secret(self, client: TestClient, cluster: FakeCore) -> None:
        resp = client.post("/api/tsig-keys/certmanager-key/revoke", headers=_AUTH)
        assert resp.status_code == 200
        assert "certmanager-key" not in (cluster.secret_yaml or "")
        assert _tsig.get_card("certmanager-key")["status"] == "revoked"

    def test_revoke_missing(self, client: TestClient) -> None:
        assert client.post("/api/tsig-keys/nope/revoke", headers=_AUTH).status_code == 404

    def test_delete_removes_key_and_card(self, client: TestClient, cluster: FakeCore) -> None:
        # Без привязок к серверам/зонам в БД.
        resp = client.delete("/api/tsig-keys/certmanager-key", headers=_AUTH)
        assert resp.status_code == 200
        assert "certmanager-key" not in (cluster.secret_yaml or "")
        assert _tsig.get_card("certmanager-key") is None

    def test_delete_blocked_when_used(self, client: TestClient) -> None:
        _tsig.upsert_card("secondary-01", algorithm="hmac-sha256", scope="axfr")
        _db.create_dns_server(
            server_id="s1", name="s1", server_type="knot", address="10.0.0.1",
            tsig_key_id="secondary-01",
        )
        resp = client.delete("/api/tsig-keys/secondary-01", headers=_AUTH)
        assert resp.status_code == 409


class TestAuth:
    def test_no_token(self, client: TestClient) -> None:
        assert client.get("/api/tsig-keys").status_code == 401

    def test_bad_token(self, client: TestClient) -> None:
        resp = client.get("/api/tsig-keys", headers={"Authorization": "Bearer bad"})
        assert resp.status_code == 401


def _knot_acl(knot_conf: str, zone: str) -> list[str]:
    from app.knot_conf import list_zone_field

    val = list_zone_field(knot_conf, zone, "acl")
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


class TestFragmentPreservesExtras:
    """Фрагмент Secret содержит remote: — его нельзя терять при пересборке."""

    _YAML = """\
remote:
  - id: master-remote
    address: 77.106.252.16@53
    key: secondary-01

key:
  - id: secondary-01
    algorithm: hmac-sha256
    secret: abc
acl:
  - id: axfr-allowed
    action: transfer
    key: secondary-01
"""

    def test_remote_kept(self) -> None:
        model = _tsig.read_fragment(self._YAML)
        assert "remote" in model.extra_sections
        out = _tsig.render(model)
        assert "master-remote" in out
        assert "77.106.252.16@53" in out

    def test_section_order_kept(self) -> None:
        model = _tsig.read_fragment(self._YAML)
        out = _tsig.render(model)
        tops = [ln.rstrip(":") for ln in out.splitlines() if ln and not ln.startswith(" ")]
        assert tops == ["remote", "key", "acl"]

    def test_multi_key_acl_kept(self) -> None:
        model = _tsig.read_fragment(self._YAML)
        acl = {a.id: a for a in model.acls}["axfr-allowed"]
        assert acl.key == ["secondary-01"]


class TestSharedAcl:
    """ACL может ссылаться на несколько ключей — отзыв одного не ломает других."""

    _YAML = """\
key:
  - id: k1
    algorithm: hmac-sha256
    secret: YWFh
  - id: k2
    algorithm: hmac-sha256
    secret: YmJi
acl:
  - id: update-allowed
    action: update
    key: [k1, k2]
"""

    def test_remove_one_key_keeps_other(self) -> None:
        model = _tsig.read_fragment(self._YAML)
        out = _tsig.render(_tsig.remove_key_from_model(model, "k1"))
        assert "k1" not in out
        assert "k2" in out
        assert "update-allowed" in out

    def test_render_uses_flow_list(self) -> None:
        model = _tsig.read_fragment(self._YAML)
        out = _tsig.render(model)
        # Knot не принимает block-список в acl.key — только flow `[k1, k2]`.
        assert "key: [k1, k2]" in out

    def test_revoke_removes_acl_from_zones(self) -> None:
        from app import knot_acl

        conf = """\
zone:
  - domain: a.example
    file: /zones/a.example.zone
    acl: [axfr-allowed, update-allowed]
  - domain: b.example
    file: /zones/b.example.zone
    acl: [axfr-allowed]
"""
        out = knot_acl.remove_acl_from_zones(conf, ["a.example"], "update-allowed")
        from app.knot_conf import list_zone_field

        assert list_zone_field(out, "a.example", "acl") == ["axfr-allowed"]
        assert list_zone_field(out, "b.example", "acl") == ["axfr-allowed"]
