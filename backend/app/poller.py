"""Периодическая проверка изменений зон и авто-бэкап версий в SQLite.

Каждый цикл:
1. читает `*.zone` из ConfigMap primary (актуальный source of truth кластера);
2. сравнивает `sha256(content)` с последней версией в `zone_versions`;
3. при отличии создаёт новую версию (`source='poller'`) и применяет лимит версий;
4. дополнительно опрашивает SOA serial по UDP, чтобы отметить расхождение
   ConfigMap ↔ отвечающий DNS-сервер (drift), не создавая версий.

Версии попадают в историю, которую видно через `/api/zones/{zone}/versions`
и вкладку «История» в UI. Периодичность — `AUTO_BACKUP_INTERVAL` (сек).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from typing import Any

from app import db as _db
from app.dns_probe import query_soa_serial

logger = logging.getLogger(__name__)

STATUS_KEY = "auto_backup_status"

_lock = threading.Lock()
_task: asyncio.Task | None = None

# Состояние последнего прогона (для /api/backup/status).
_state: dict[str, Any] = {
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


def _interval() -> int:
    try:
        return int(os.environ.get("AUTO_BACKUP_INTERVAL", "3600"))
    except ValueError:
        return 3600


def _reconcile_interval() -> int:
    try:
        return int(os.environ.get("RECONCILE_INTERVAL", "600"))
    except ValueError:
        return 600


def _loop_interval() -> int:
    """Период цикла: не реже, чем нужно для reconcile."""
    return max(30, min(_interval(), _reconcile_interval()))


def _enabled() -> bool:
    return os.environ.get("AUTO_BACKUP_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _read_zone_files() -> tuple[dict[str, str], dict[str, Any]]:
    """Прочитать *.zone из primary ConfigMap. Возвращает (zone_files, data)."""
    from app.main import CONFIGMAP_NAME, NAMESPACE, get_clients

    core, _ = get_clients()
    cm = core.read_namespaced_config_map(CONFIGMAP_NAME, NAMESPACE)
    data = dict(cm.data or {})
    zone_files = {k: v for k, v in data.items() if k.endswith(".zone")}
    return zone_files, data


def snapshot_zones(
    zone_files: dict[str, str],
    *,
    source: str = "poller",
) -> dict[str, Any]:
    """Создать версии для зон, содержимое которых отличается от последней в БД."""
    changed: list[dict[str, Any]] = []
    unchanged = 0
    for key, content in sorted(zone_files.items()):
        zone_name = key[:-5]
        checksum = _db.sha256sum(content)
        # Сравниваем с последней версией ConfigMap (source != dns): live-версии
        # (AXFR) не должны провоцировать новый снапшот на каждом цикле.
        last = _db.get_latest_version(zone_name, exclude_sources=["dns"])
        if last is not None and last["checksum"] == checksum:
            unchanged += 1
            continue
        serial = _db._extract_serial(content)
        vid = _db.create_version(zone_name, content, serial, checksum, source=source)
        changed.append(
            {
                "zone": zone_name,
                "version_id": vid,
                "serial": serial,
                "size": len(content),
            }
        )
        logger.info(
            "auto-backup: новая версия %s для %s (serial=%s, source=%s)",
            vid,
            zone_name,
            serial,
            source,
        )
    return {"changed": changed, "unchanged": unchanged, "total": len(zone_files)}


def _zone_declared(knot_conf: str, zone_name: str) -> bool:
    try:
        from app.knot_conf import zone_declared_in_knot_conf

        return zone_declared_in_knot_conf(knot_conf, zone_name)
    except Exception:  # noqa: BLE001
        return True


def _reconcile_enabled() -> bool:
    return os.environ.get("RECONCILE_FROM_DNS", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _guard_seconds() -> int:
    try:
        return int(os.environ.get("RECONCILE_GUARD_SECONDS", "300"))
    except ValueError:
        return 300


def reconcile_live_zones() -> dict[str, Any]:
    """Сверить живую зону с ConfigMap и вернуть потерянные записи.

    Живая зона читается с primary по AXFR. Записи, которые есть в DNS, но
    отсутствуют в ConfigMap (добавлены мимо dnsadmin), вливаются обратно,
    чтобы пережить рестарт Knot. Если reconcile выключен — живая зона всё
    равно сохраняется версией (`source='dns'`), когда отличается от истории.
    """
    import datetime as _dt

    from app.live_zone import (
        LiveZoneError,
        diff_records,
        fetch_live_zone,
        merge_records,
    )

    if not _enabled():
        return {"enabled": False, "reconciled": [], "skipped": []}
    zone_files, data = _read_zone_files()
    knot_conf = data.get("knot.conf", "")
    guard = _guard_seconds()
    now = _dt.datetime.utcnow()
    reconciled: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for key, content in sorted(zone_files.items()):
        zone_name = key[:-5]
        if _db.is_follower(zone_name):
            continue
        if knot_conf and not _zone_declared(knot_conf, zone_name):
            # Файл лежит в ConfigMap, но зона не объявлена в knot.conf — AXFR не будет.
            continue
        last_apply = _db.setting_get(f"last_apply:{zone_name}")
        if last_apply:
            try:
                if (now - _dt.datetime.fromisoformat(last_apply)).total_seconds() < guard:
                    continue
            except ValueError:
                pass
        try:
            live = fetch_live_zone(zone_name)
        except LiveZoneError as e:
            logger.warning("reconcile: %s — не удалось прочитать живую зону: %s", zone_name, e)
            skipped.append({"zone": zone_name, "reason": str(e)})
            continue
        except Exception as e:  # noqa: BLE001 — не роняем бэкап из-за одного сбоя
            logger.exception("reconcile: %s — ошибка чтения живой зоны", zone_name)
            skipped.append({"zone": zone_name, "reason": f"{type(e).__name__}: {e}"})
            continue

        drift = diff_records(zone_name, content, live)
        if drift["missing"]:
            if not _reconcile_enabled():
                _ensure_live_version(zone_name, live)
                skipped.append(
                    {"zone": zone_name, "reason": "reconcile выключен", "missing": len(drift["missing"])}
                )
                continue
            merged = merge_records(zone_name, content, drift["missing"])
            from app.main import _apply_zone_update

            result = _apply_zone_update(zone_name, merged, version_source="reconcile")
            logger.info(
                "reconcile: %s — восстановлено записей: %d (status=%s)",
                zone_name,
                len(drift["missing"]),
                result.get("status"),
            )
            reconciled.append(
                {
                    "zone": zone_name,
                    "records": drift["missing"],
                    "status": result.get("status"),
                    "version_id": result.get("version_id"),
                }
            )
            continue

        if drift["extra"]:
            logger.info(
                "reconcile: %s — в ConfigMap %d записей нет в живой зоне (не трогаем)",
                zone_name,
                len(drift["extra"]),
            )
        _ensure_live_version(zone_name, live)

    return {"enabled": _reconcile_enabled(), "reconciled": reconciled, "skipped": skipped}


def _ensure_live_version(zone_name: str, live_text: str) -> None:
    """Сохранить версию живой зоны, если она отличается от последней в истории."""
    from app.live_zone import normalized_checksum

    latest = _db.get_latest_version(zone_name)
    if latest is not None and normalized_checksum(zone_name, latest["content"]) == normalized_checksum(
        zone_name, live_text
    ):
        return
    serial = _db._extract_serial(live_text)
    checksum = _db.sha256sum(live_text)
    _db.create_version(zone_name, live_text, serial, checksum, source="dns")


def _check_soa(
    zone_names: list[str],
    serials: dict[str, int],
) -> dict[str, Any]:
    """SOA-проба по UDP для каждой зоны.

    Важно про serial. Knot по умолчанию использует `serial-policy: increment`:
    при загрузке зоны он сам увеличивает serial, если он не больше текущего.
    Поэтому нормальная картина — `dns_serial >= cm_serial` (обычно на 1 больше),
    и это НЕ drift.

    Проблема — обратное: DNS отдаёт serial МЕНЬШЕ, чем в ConfigMap. Значит,
    изменённая зона ещё не доехала до отвечающего сервера (не перезапущен,
    не подхватил файл, отдаёт старую копию). Только это и помечаем.
    """
    result: dict[str, Any] = {}
    try:
        from app.main import _knot_dns_reachable_host

        host = _knot_dns_reachable_host()
    except Exception as e:  # noqa: BLE001
        logger.debug("auto-backup: SOA-проба недоступна: %s", e)
        return result

    port = int(os.environ.get("KNOT_DNS_PORT", "53"))
    timeout = float(os.environ.get("AUTO_BACKUP_SOA_TIMEOUT", "2"))
    for zone in zone_names:
        ok, dns_serial, msg = query_soa_serial(host, zone, port=port, timeout=timeout)
        cm_serial = serials.get(zone)
        drift = bool(ok and dns_serial is not None and cm_serial is not None and dns_serial < cm_serial)
        result[zone] = {
            "ok": ok,
            "message": msg,
            "dns_serial": dns_serial,
            "cm_serial": cm_serial,
            "drift": drift,
        }
        if drift:
            logger.warning(
                "auto-backup: зона %s отстаёт — ConfigMap serial=%s, DNS serial=%s",
                zone,
                cm_serial,
                dns_serial,
            )
    return result


def _save_state() -> None:
    try:
        _db.setting_set(STATUS_KEY, json.dumps(_state, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        logger.debug("auto-backup: не удалось сохранить статус", exc_info=True)


def run_once(*, source: str = "poller", probe_soa: bool = True) -> dict[str, Any]:
    """Один цикл проверки. Возвращает отчёт; при параллельном вызове — {'status': 'busy'}."""
    if not _lock.acquire(blocking=False):
        return {"status": "busy", "message": "Проверка уже выполняется"}
    started = time.time()
    try:
        zone_files, _ = _read_zone_files()
        snap = snapshot_zones(zone_files, source=source)
        live = reconcile_live_zones()

        serials: dict[str, int] = {}
        if probe_soa:
            for key, content in zone_files.items():
                serials[key[:-5]] = _db._extract_serial(content)
        soa = _check_soa(sorted(serials), serials) if serials else {}

        _state.update(
            {
                "last_run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "last_duration_ms": round((time.time() - started) * 1000),
                "last_status": "ok",
                "last_error": None,
                "last_changed": snap["changed"],
                "last_unchanged": snap["unchanged"],
                "last_total": snap["total"],
                "soa_drift": {z: v for z, v in soa.items() if v.get("drift")},
                "last_reconciled": live.get("reconciled", []),
                "last_reconcile_skipped": live.get("skipped", []),
                "runs": _state["runs"] + 1,
            }
        )
        _save_state()
        logger.info(
            "auto-backup: проверено зон=%d, изменений=%d, без изменений=%d",
            snap["total"],
            len(snap["changed"]),
            snap["unchanged"],
        )
        return {"status": "ok", **snap, "soa": soa, "reconcile": live}
    except Exception as e:  # noqa: BLE001
        _state.update(
            {
                "last_run_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "last_duration_ms": round((time.time() - started) * 1000),
                "last_status": "error",
                "last_error": str(e),
                "runs": _state["runs"] + 1,
            }
        )
        _save_state()
        logger.exception("auto-backup: ошибка проверки")
        return {"status": "error", "error": str(e)}
    finally:
        _lock.release()


def status() -> dict[str, Any]:
    """Текущее состояние поллера: настройки, последний прогон, drift."""
    persisted: dict[str, Any] = {}
    try:
        raw = _db.setting_get(STATUS_KEY)
        if raw:
            persisted = json.loads(raw)
    except Exception:  # noqa: BLE001
        persisted = {}
    merged = {**persisted, **_state}
    return {
        "enabled": _enabled(),
        "interval": _interval(),
        "loop_interval": _loop_interval(),
        "reconcile_interval": _reconcile_interval(),
        "running": _task is not None and not _task.done(),
        **merged,
    }


async def _loop() -> None:
    interval = _loop_interval()
    if interval <= 0:
        logger.info("auto-backup: интервал <= 0 — поллер выключен")
        return
    logger.info("auto-backup: поллер запущен, интервал %d сек", interval)
    while True:
        try:
            # K8s API и DNS-запросы блокирующие — выполняем в отдельном потоке.
            await asyncio.to_thread(run_once)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("auto-backup: необработанная ошибка цикла")
        await asyncio.sleep(interval)


def start() -> asyncio.Task | None:
    """Запустить фоновый поллер (идемпотентно)."""
    global _task
    if not _enabled():
        logger.info("auto-backup: выключен через AUTO_BACKUP_ENABLED")
        return None
    if _task is not None and not _task.done():
        return _task
    _task = asyncio.create_task(_loop(), name="auto-backup-poller")
    return _task


async def stop() -> None:
    global _task
    if _task is None:
        return
    _task.cancel()
    try:
        await _task
    except (asyncio.CancelledError, Exception):  # noqa: BLE001
        pass
    _task = None
