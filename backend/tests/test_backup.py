"""Тесты авто-бэкапа: версии зон в db, poller.snapshot_zones, роутер /api/backup."""

from __future__ import annotations

import os
import tempfile
from base64 import urlsafe_b64encode
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import jwt
import pytest
from fastapi.testclient import TestClient

from app import db as _db
from app import poller

JWT_SECRET = "test-jwt-secret-for-testing"
TOKEN = jwt.encode({"sub": "admin"}, JWT_SECRET, algorithm="HS256")
_ENCRYPTION_KEY = urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode()

ZONE_V1 = """\
$ORIGIN example.com.
@ IN SOA ns1.example.com. hostmaster.example.com. (
  2024010101
  7200
  3600
  1209600
  300
)
@ IN NS ns1.example.com.
@ IN A 1.2.3.4
"""

ZONE_V2 = ZONE_V1.replace("2024010101", "2024010102").replace("1.2.3.4", "5.6.7.8")


@pytest.fixture(autouse=True)
def _patch_env(monkeypatch: pytest.MonkeyPatch) -> None:
    tmp = tempfile.mktemp(suffix=".db")
    monkeypatch.setattr(_db, "DB_PATH", tmp)
    monkeypatch.setenv("JWT_SECRET", JWT_SECRET)
    monkeypatch.setenv("MASTER_ENCRYPTION_KEY", _ENCRYPTION_KEY)
    _db.migrate()
    poller._state.update(
        {
            "last_run_at": None,
            "last_duration_ms": None,
            "last_status": "never",
            "last_error": None,
            "last_changed": [],
            "last_unchanged": 0,
            "last_total": 0,
            "soa_drift": {},
            "runs": 0,
        }
    )
    yield
    if os.path.exists(tmp):
        os.unlink(tmp)


@pytest.fixture
def client() -> TestClient:
    from app.main import app

    return TestClient(app)


_AUTH = {"Authorization": f"Bearer {TOKEN}"}


class TestVersionStorage:
    def test_list_get_delete(self) -> None:
        vid = _db.create_version("example.com", ZONE_V1, 2024010101, _db.sha256sum(ZONE_V1), source="poller")
        versions = _db.list_versions("example.com")
        assert len(versions) == 1
        assert versions[0]["id"] == vid
        assert "content" not in versions[0]

        full = _db.get_version(vid)
        assert full is not None
        assert full["content"] == ZONE_V1

        assert _db.delete_version(vid) is True
        assert _db.get_version(vid) is None
        assert _db.delete_version(vid) is False

    def test_limit_enforced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ZONE_VERSIONS_LIMIT", "3")
        for i in range(5):
            _db.create_version("example.com", f"content-{i}", i, f"chk-{i}", source="poller")
        versions = _db.list_versions("example.com", limit=100)
        assert len(versions) == 3
        assert {v["checksum"] for v in versions} == {"chk-2", "chk-3", "chk-4"}

    def test_create_version_updates_zone_serial(self) -> None:
        _db.create_version("example.com", ZONE_V1, 2024010101, "c1", source="poller")
        _db.create_version("example.com", ZONE_V2, 2024010102, "c2", source="poller")
        zone = _db.get_zone("example.com")
        assert zone is not None
        assert zone["serial"] == 2024010102

    def test_stats(self) -> None:
        _db.create_version("a.com", ZONE_V1, 1, "c1", source="poller")
        _db.create_version("b.com", ZONE_V1, 1, "c1", source="poller")
        stats = _db.versions_stats()
        assert stats["zones"] == 2
        assert stats["versions"] == 2
        assert stats["bytes"] == len(ZONE_V1) * 2


class TestSnapshotZones:
    def test_creates_version_on_first_run(self) -> None:
        snap = poller.snapshot_zones({"example.com.zone": ZONE_V1})
        assert snap["total"] == 1
        assert len(snap["changed"]) == 1
        assert snap["changed"][0]["zone"] == "example.com"
        assert _db.get_latest_version("example.com")["source"] == "poller"

    def test_second_run_no_changes(self) -> None:
        poller.snapshot_zones({"example.com.zone": ZONE_V1})
        snap = poller.snapshot_zones({"example.com.zone": ZONE_V1})
        assert snap["changed"] == []
        assert snap["unchanged"] == 1

    def test_detects_content_change(self) -> None:
        poller.snapshot_zones({"example.com.zone": ZONE_V1})
        snap = poller.snapshot_zones({"example.com.zone": ZONE_V2})
        assert len(snap["changed"]) == 1
        assert snap["changed"][0]["serial"] == 2024010102
        assert len(_db.list_versions("example.com")) == 2

    def test_serial_only_change_is_detected(self) -> None:
        poller.snapshot_zones({"example.com.zone": ZONE_V1})
        new_content = ZONE_V1.replace("2024010101", "2024010102")
        snap = poller.snapshot_zones({"example.com.zone": new_content})
        assert len(snap["changed"]) == 1


class TestRunOnce:
    def _patch_k8s(self, zone_files: dict[str, str]):
        core = MagicMock()
        cm = MagicMock()
        cm.data = dict(zone_files)
        core.read_namespaced_config_map.return_value = cm
        return patch("app.main.get_clients", return_value=(core, MagicMock()))

    def test_run_once_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(poller, "_check_soa", lambda zones, serials: {})
        with self._patch_k8s({"example.com.zone": ZONE_V1}):
            result = poller.run_once(source="manual")
        assert result["status"] == "ok"
        assert len(result["changed"]) == 1
        st = poller.status()
        assert st["last_status"] == "ok"
        assert st["runs"] == 1

    def test_run_once_error_sets_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(poller, "_read_zone_files", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        result = poller.run_once()
        assert result["status"] == "error"
        assert poller.status()["last_status"] == "error"
        assert "boom" in poller.status()["last_error"]

    def test_run_once_busy(self) -> None:
        poller._lock.acquire()
        try:
            result = poller.run_once()
        finally:
            poller._lock.release()
        assert result["status"] == "busy"


class TestBackupRouter:
    def test_status_requires_auth(self, client: TestClient) -> None:
        assert client.get("/api/backup/status").status_code == 401

    def test_status(self, client: TestClient) -> None:
        _db.create_version("example.com", ZONE_V1, 1, "c1", source="poller")
        resp = client.get("/api/backup/status", headers=_AUTH)
        assert resp.status_code == 200
        body = resp.json()
        assert body["auto_backup"]["interval"] == 3600
        assert body["versions"]["versions"] == 1

    def test_versions_and_content(self, client: TestClient) -> None:
        vid = _db.create_version("example.com", ZONE_V1, 1, "c1", source="poller")
        resp = client.get("/api/zones/example.com/versions", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["versions"][0]["id"] == vid

        resp = client.get(f"/api/zones/example.com/versions/{vid}", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["version"]["content"] == ZONE_V1

        resp = client.get(f"/api/zones/example.com/versions/{vid}", headers=_AUTH)
        assert resp.status_code == 200

    def test_version_of_other_zone_404(self, client: TestClient) -> None:
        vid = _db.create_version("example.com", ZONE_V1, 1, "c1")
        assert client.get(f"/api/zones/other.com/versions/{vid}", headers=_AUTH).status_code == 404

    def test_delete_version(self, client: TestClient) -> None:
        vid = _db.create_version("example.com", ZONE_V1, 1, "c1")
        resp = client.delete(f"/api/zones/example.com/versions/{vid}", headers=_AUTH)
        assert resp.status_code == 200
        assert _db.get_version(vid) is None

    def test_restore_pushes_to_configmap(self, client: TestClient) -> None:
        vid = _db.create_version("example.com", ZONE_V1, 1, "c1")
        core = MagicMock()
        cm = MagicMock()
        cm.data = {"example.com.zone": ZONE_V1, "knot.conf": ""}
        core.read_namespaced_config_map.return_value = cm
        with patch("app.main.get_clients", return_value=(core, MagicMock())):
            resp = client.post(f"/api/zones/example.com/versions/{vid}/restore", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.json()["restored_version_id"] == str(vid)

    def test_export_all_contains_metadata(self, client: TestClient) -> None:
        _db.create_version("example.com", ZONE_V1, 1, "c1", source="poller")
        resp = client.get("/api/backup/export-all", headers=_AUTH)
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/gzip"

        import io
        import tarfile

        with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
            names = tar.getnames()
        assert "example.com.zone" in names
        assert "metadata.json" in names

    def test_export_zone_version_file(self, client: TestClient) -> None:
        vid = _db.create_version("example.com", ZONE_V1, 1, "c1")
        resp = client.get(f"/api/zones/example.com/versions/{vid}/export", headers=_AUTH)
        assert resp.status_code == 200
        assert ZONE_V1.encode() == resp.content


class TestPollerHelpers:
    def test_enabled_flag(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AUTO_BACKUP_ENABLED", "false")
        assert poller._enabled() is False
        monkeypatch.setenv("AUTO_BACKUP_ENABLED", "true")
        assert poller._enabled() is True

    def test_interval_parsing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("AUTO_BACKUP_INTERVAL", "60")
        assert poller._interval() == 60
        monkeypatch.setenv("AUTO_BACKUP_INTERVAL", "not-a-number")
        assert poller._interval() == 3600


class TestSoaDrift:
    """Knot (serial-policy: increment) сам поднимает serial.

    Значит dns_serial >= cm_serial — норма. Проблема только если DNS ниже.
    """

    def _patch(self, monkeypatch: pytest.MonkeyPatch, dns_serial: int | None, ok: bool = True):
        monkeypatch.setattr("app.main._knot_dns_reachable_host", lambda: "127.0.0.1")
        monkeypatch.setattr(
            poller,
            "query_soa_serial",
            lambda host, zone, port, timeout: (ok, dns_serial, "msg"),
        )

    def test_equal_serial_is_not_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch(monkeypatch, 2024010101)
        res = poller._check_soa(["example.com"], {"example.com": 2024010101})
        assert res["example.com"]["drift"] is False

    def test_greater_dns_serial_is_not_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # increment-политика Knot: после загрузки serial стал на 1 больше.
        self._patch(monkeypatch, 2024010102)
        res = poller._check_soa(["example.com"], {"example.com": 2024010101})
        assert res["example.com"]["drift"] is False

    def test_lower_dns_serial_is_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch(monkeypatch, 2024010100)
        res = poller._check_soa(["example.com"], {"example.com": 2024010101})
        assert res["example.com"]["drift"] is True

    def test_failed_probe_is_not_drift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._patch(monkeypatch, None, ok=False)
        res = poller._check_soa(["example.com"], {"example.com": 2024010101})
        assert res["example.com"]["drift"] is False
