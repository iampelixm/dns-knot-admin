"""CRUD отдельных записей зоны + сверка/восстановление из живой зоны.

Записи живут в zone-файле ConfigMap; операции атомарны на уровне зоны:
валидация → serial bump → патч ConfigMap → рестарт Knot → версия.
`?dry_run=1` возвращает итоговый zone-файл без применения.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import db as _db
from app import records as rl
from app.auth import require_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/zones", tags=["Records"])


class RecordCreateBody(BaseModel):
    name: str = "@"
    rtype: str = "A"
    value: str
    ttl: int | None = Field(default=None, ge=1, le=2147483647)


class RecordUpdateBody(BaseModel):
    name: str | None = None
    rtype: str | None = None
    value: str | None = None
    ttl: int | None = Field(default=None, ge=1, le=2147483647)


def _zone_content(zone_name: str) -> str:
    from app.main import CONFIGMAP_NAME, NAMESPACE, get_clients, validate_zone_name

    validate_zone_name(zone_name)
    core, _ = get_clients()
    cm = core.read_namespaced_config_map(CONFIGMAP_NAME, NAMESPACE)
    content = (cm.data or {}).get(f"{zone_name}.zone")
    if content is None:
        raise HTTPException(status_code=404, detail=f"Зона {zone_name} не найдена в ConfigMap")
    return content


def _ensure_editable(zone_name: str) -> None:
    master = _db.is_follower(zone_name)
    if master:
        raise HTTPException(
            status_code=409,
            detail=f"Зона {zone_name} — follower зоны {master}; меняйте записи в master-зоне",
        )


def _apply(zone_name: str, text: str, *, source: str, form: dict | None = None) -> dict:
    from app.main import _apply_zone_update

    result = _apply_zone_update(zone_name, text, version_source=source)
    if result.get("status") == "ok" and form is not None:
        # DB — зеркало/индекс для UI; ConfigMap остаётся каноническим.
        try:
            _db.replace_records_from_form(zone_name, form.get("records", []), source="local")
        except Exception:  # noqa: BLE001
            logger.warning("не удалось обновить зеркало записей %s", zone_name, exc_info=True)
    return result


def _record_error(exc: rl.RecordError) -> HTTPException:
    status = 404 if exc.code == "not_found" else 400
    if exc.code == "conflict":
        status = 409
    return HTTPException(status_code=status, detail=str(exc))


@router.get("/{zone_name}/records")
def list_records(
    zone_name: str,
    name: str | None = Query(None, description="Фильтр по имени (relative или FQDN)"),
    rtype: str | None = Query(None, description="Фильтр по типу (A, TXT, MX…)"),
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Список записей зоны с устойчивыми id."""
    content = _zone_content(zone_name)
    try:
        items = rl.list_records(zone_name, content, name=name, rtype=rtype)
    except rl.RecordError as e:
        raise _record_error(e) from e
    return {"zone": zone_name, "count": len(items), "records": items}


@router.get("/{zone_name}/records/{record_id}")
def get_record(
    zone_name: str,
    record_id: str,
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    try:
        rec = rl.get_record(zone_name, _zone_content(zone_name), record_id)
    except rl.RecordError as e:
        raise _record_error(e) from e
    return {"zone": zone_name, "record": rec}


@router.post("/{zone_name}/records", status_code=201)
def create_record(
    zone_name: str,
    body: RecordCreateBody,
    dry_run: bool = Query(False),
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Добавить запись. Точный дубль — no-op (idempotent)."""
    _ensure_editable(zone_name)
    content = _zone_content(zone_name)
    try:
        form, public, created = rl.add_record(
            zone_name,
            content,
            name=body.name,
            rtype=body.rtype,
            value=body.value,
            ttl=body.ttl,
        )
    except rl.RecordError as e:
        raise _record_error(e) from e
    text = rl.render(zone_name, form)
    if not created:
        return {"status": "no_changes", "zone": zone_name, "record": public}
    if dry_run:
        return {"status": "dry_run", "zone": zone_name, "record": public, "content": text}
    result = _apply(zone_name, text, source="api", form=form)
    return {**result, "zone": zone_name, "record": public}


@router.put("/{zone_name}/records/{record_id}")
def update_record(
    zone_name: str,
    record_id: str,
    body: RecordUpdateBody,
    dry_run: bool = Query(False),
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Изменить запись по id (значение, TTL, имя, тип)."""
    _ensure_editable(zone_name)
    if not body.model_dump(exclude_none=True):
        raise HTTPException(status_code=400, detail="Нужно хотя бы одно поле для изменения")
    content = _zone_content(zone_name)
    try:
        form, public = rl.update_record(
            zone_name,
            content,
            record_id,
            name=body.name,
            rtype=body.rtype,
            value=body.value,
            ttl=body.ttl,
        )
    except rl.RecordError as e:
        raise _record_error(e) from e
    text = rl.render(zone_name, form)
    if dry_run:
        return {"status": "dry_run", "zone": zone_name, "record": public, "content": text}
    result = _apply(zone_name, text, source="api", form=form)
    return {**result, "zone": zone_name, "record": public}


@router.delete("/{zone_name}/records/{record_id}")
def delete_record(
    zone_name: str,
    record_id: str,
    dry_run: bool = Query(False),
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    _ensure_editable(zone_name)
    content = _zone_content(zone_name)
    try:
        form, public = rl.delete_record(zone_name, content, record_id)
    except rl.RecordError as e:
        raise _record_error(e) from e
    text = rl.render(zone_name, form)
    if dry_run:
        return {"status": "dry_run", "zone": zone_name, "record": public, "content": text}
    result = _apply(zone_name, text, source="api", form=form)
    return {**result, "zone": zone_name, "record": public}


@router.delete("/{zone_name}/records")
def delete_records_bulk(
    zone_name: str,
    name: str | None = Query(None),
    rtype: str | None = Query(None),
    value: str | None = Query(None),
    dry_run: bool = Query(False),
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Удалить все записи по фильтру (name/rtype/value). Без фильтров — 400."""
    _ensure_editable(zone_name)
    content = _zone_content(zone_name)
    try:
        form, removed = rl.delete_records(
            zone_name, content, name=name, rtype=rtype, value=value
        )
    except rl.RecordError as e:
        raise _record_error(e) from e
    text = rl.render(zone_name, form)
    if dry_run:
        return {"status": "dry_run", "zone": zone_name, "removed": removed, "content": text}
    result = _apply(zone_name, text, source="api", form=form)
    return {**result, "zone": zone_name, "removed": removed}


# ── Живая зона и сверка ──


@router.get("/{zone_name}/live")
def get_live_zone(
    zone_name: str,
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Фактическая зона с primary (AXFR) + расхождения с ConfigMap."""
    from app.live_zone import LiveZoneError, diff_records, fetch_live_zone

    content = _zone_content(zone_name)
    try:
        live = fetch_live_zone(zone_name)
    except LiveZoneError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    drift = diff_records(zone_name, content, live)
    return {"zone": zone_name, "records": rl.list_records(zone_name, live), "drift": drift}


@router.post("/{zone_name}/reconcile")
def reconcile_zone(
    zone_name: str,
    dry_run: bool = Query(False),
    _: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Влить в ConfigMap записи, которые есть в живой зоне, но потерялись."""
    from app.live_zone import LiveZoneError, diff_records, fetch_live_zone, merge_records

    _ensure_editable(zone_name)
    content = _zone_content(zone_name)
    try:
        live = fetch_live_zone(zone_name)
    except LiveZoneError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
    drift = diff_records(zone_name, content, live)
    missing = drift["missing"]
    if not missing:
        return {"status": "no_changes", "zone": zone_name, "drift": drift}
    merged = merge_records(zone_name, content, missing)
    if dry_run:
        return {
            "status": "dry_run",
            "zone": zone_name,
            "missing": missing,
            "extra": drift["extra"],
            "content": merged,
        }
    result = _apply(zone_name, merged, source="reconcile")
    return {**result, "zone": zone_name, "restored": missing, "extra": drift["extra"]}
