"""Регрессия: поллер не плодит версии из-за live-снапшотов и порядка записей."""

from __future__ import annotations

import os
import tempfile

import pytest

from app import db as _db
from app import poller

ZONE = "example.com"
CM = """\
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
www IN A 5.6.7.8
api IN A 9.9.9.9
"""
# Тот же набор, другой порядок и serial (как отдаёт AXFR).
LIVE = """\
example.com. 300 IN SOA ns1.example.com. hostmaster.example.com. 2026122999 7200 3600 1209600 300
example.com. 300 IN NS ns1.example.com.
api.example.com. 300 IN A 9.9.9.9
www.example.com. 300 IN A 5.6.7.8
"""


@pytest.fixture(autouse=True)
def _patch_db(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(_db, "DB_PATH", str(tmp_path / "t.db"))
    _db.migrate()
    yield


def test_live_version_not_created_when_content_matches() -> None:
    _db.create_version(ZONE, CM, 2026122901, _db.sha256sum(CM), source="poller")
    poller._ensure_live_version(ZONE, LIVE)
    versions = _db.list_versions(ZONE)
    assert [v["source"] for v in versions] == ["poller"]


def test_snapshot_ignores_dns_versions() -> None:
    _db.create_version(ZONE, CM, 2026122901, _db.sha256sum(CM), source="poller")
    _db.create_version(ZONE, LIVE, 2026122999, _db.sha256sum(LIVE), source="dns")
    result = poller.snapshot_zones({f"{ZONE}.zone": CM}, source="poller")
    assert result["changed"] == []
    assert result["unchanged"] == 1


def test_delete_zone_removes_key_via_null_patch(monkeypatch) -> None:
    """merge-patch не удаляет ключи: зона должна уходить через null."""
    from unittest.mock import MagicMock

    from app import main as m

    cm = MagicMock()
    cm.data = {
        "example.com.zone": "$ORIGIN example.com.\n",
        "knot.conf": "zone:\n  - domain: other.ru\n",
    }
    core = MagicMock()
    core.read_namespaced_config_map.return_value = cm
    monkeypatch.setattr(m, "_trigger_knot_restart", lambda apps: "ts")
    monkeypatch.setattr(m, "_remove_zone_from_peers", lambda *a, **k: [])

    m._delete_zone_from_knot("example.com", core, MagicMock())

    _namespace, _name, body = core.patch_namespaced_config_map.call_args[0]
    assert body["data"]["example.com.zone"] is None
