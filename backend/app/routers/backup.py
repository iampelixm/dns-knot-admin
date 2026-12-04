"""История версий зон и авто-бэкап (poller)."""

from __future__ import annotations

import io
import os
import tarfile
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app import db as _db

router = APIRouter(prefix="/api", tags=["Backup"])

JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"
bearer_scheme = HTTPBearer(auto_error=False)


def _get_current_user(
    cred: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> Dict[str, Any]:
    if cred is None or cred.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Требуется Bearer-токен")
    if not JWT_SECRET:
        raise HTTPException(status_code=500, detail="JWT_SECRET не задан")
    import jwt
    try:
        payload = jwt.decode(cred.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Неверный или просроченный токен")
    return payload


# ── История версий зоны ──


@router.get("/zones/{zone_name}/versions")
def list_zone_versions(
    zone_name: str,
    limit: int = Query(100, ge=1, le=1000),
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Список версий зоны (без содержимого), свежие первыми."""
    return {"zone": zone_name, "versions": _db.list_versions(zone_name, limit=limit)}


@router.get("/zones/{zone_name}/versions/{version_id}")
def get_zone_version(
    zone_name: str,
    version_id: int,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Содержимое конкретной версии зоны."""
    v = _db.get_version(version_id)
    if not v or v["zone_name"] != zone_name:
        raise HTTPException(status_code=404, detail="Версия не найдена")
    return {"version": v}


@router.get("/zones/{zone_name}/versions/{version_id}/export")
def export_zone_version(
    zone_name: str,
    version_id: int,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Response:
    """Скачать version как zone-файл."""
    v = _db.get_version(version_id)
    if not v or v["zone_name"] != zone_name:
        raise HTTPException(status_code=404, detail="Версия не найдена")
    return Response(
        content=v["content"],
        media_type="text/plain",
        headers={
            "Content-Disposition": f'attachment; filename="{zone_name}-{version_id}.zone"'
        },
    )


@router.delete("/zones/{zone_name}/versions/{version_id}")
def delete_zone_version(
    zone_name: str,
    version_id: int,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Удалить версию."""
    v = _db.get_version(version_id)
    if not v or v["zone_name"] != zone_name:
        raise HTTPException(status_code=404, detail="Версия не найдена")
    _db.delete_version(version_id)
    return {"status": "deleted", "id": version_id}


class RestoreBody(BaseModel):
    content: str | None = None


@router.post("/zones/{zone_name}/versions/{version_id}/restore")
def restore_zone_version(
    zone_name: str,
    version_id: int,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, str]:
    """Восстановить версию: пролить её содержимое в ConfigMap с рестартом Knot."""
    v = _db.get_version(version_id)
    if not v or v["zone_name"] != zone_name:
        raise HTTPException(status_code=404, detail="Версия не найдена")

    from app.main import _apply_zone_update

    result = _apply_zone_update(zone_name, v["content"], version_source="restore")
    return {**result, "restored_version_id": str(version_id)}


# ── Авто-бэкап ──


@router.get("/backup/status")
def backup_status(_: Dict[str, Any] = Depends(_get_current_user)) -> Dict[str, Any]:
    """Статус поллера, история последнего прогона, статистика версий и drift SOA."""
    from app import poller

    return {"auto_backup": poller.status(), "versions": _db.versions_stats()}


@router.post("/backup/run")
def backup_run(_: Dict[str, Any] = Depends(_get_current_user)) -> Dict[str, Any]:
    """Ручной запуск проверки изменений и создания версий всех зон."""
    from app import poller

    return poller.run_once(source="manual")


@router.get("/backup/export-all")
def backup_export_all(
    zone: str | None = Query(None),
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Response:
    """Экспорт последних версий всех зон (или одной) в tar.gz с metadata.json."""
    import json

    zones = [zone] if zone else [z["zone_name"] for z in _db.list_zones()]
    buf = io.BytesIO()
    metadata: list[dict[str, Any]] = []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in zones:
            last = _db.get_latest_version(name)
            if not last:
                continue
            data = last["content"].encode()
            info = tarfile.TarInfo(name=f"{name}.zone")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            metadata.append(
                {
                    "zone": name,
                    "version_id": last["id"],
                    "serial": last["serial"],
                    "checksum": last["checksum"],
                    "source": last["source"],
                    "created_at": last["created_at"],
                }
            )
        meta_bytes = json.dumps(metadata, ensure_ascii=False, indent=2).encode()
        info = tarfile.TarInfo(name="metadata.json")
        info.size = len(meta_bytes)
        tar.addfile(info, io.BytesIO(meta_bytes))
    buf.seek(0)
    return Response(
        content=buf.getvalue(),
        media_type="application/gzip",
        headers={"Content-Disposition": "attachment; filename=zones-backup.tgz"},
    )
