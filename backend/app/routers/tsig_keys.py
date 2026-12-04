"""Управление TSIG-ключами и их областью действия.

Источник правды — Secret `knot-axfr` (key/acl). В SQLite хранится только
несекретная карточка (алгоритм, scope, зоны, статус). Этот модуль читает и
пишет Secret атомарно: сначала собирает новый фрагмент, прогоняет
`knotc conf-check` с новым knot.conf, и только потом обновляет Secret + ConfigMap
и перезапускает Knot. Такой порядок не оставляет конфиг невалидным.
"""

from __future__ import annotations

import os
from typing import Any, Dict

import jwt
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from app import db as _db
from app import tsig
from app.axfr_secret import read_axfr_secret
from app.axfr_fragment_model import AxfrFragmentModel
from app.knot_acl import remove_acl_from_zones, set_zone_acls, zones_using_acl

router = APIRouter(prefix="/api/tsig-keys", tags=["TSIG Keys"])

JWT_SECRET = os.environ.get("JWT_SECRET", "")
JWT_ALGORITHM = "HS256"
bearer_scheme = HTTPBearer(auto_error=False)


def _get_current_user(
    cred: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> Dict[str, Any]:
    if cred is None or cred.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Требуется Bearer-токен",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not JWT_SECRET:
        raise HTTPException(status_code=500, detail="JWT_SECRET не задан")
    try:
        payload = jwt.decode(cred.credentials, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный или просроченный токен",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not payload.get("sub"):
        raise HTTPException(status_code=401, detail="Неверный токен")
    return payload


# ── Контекст кластера (Secret + ConfigMap) ──────────────────────────────────


class _Ctx:
    def __init__(self) -> None:
        from app.main import (
            CONFIGMAP_NAME,
            KNOT_AXFR_SECRET_KEY,
            KNOT_AXFR_SECRET_NAME,
            NAMESPACE,
            get_clients,
        )

        self.core, self.apps = get_clients()
        self.namespace = NAMESPACE
        self.cm_name = CONFIGMAP_NAME
        self.secret_name = KNOT_AXFR_SECRET_NAME
        self.secret_key = KNOT_AXFR_SECRET_KEY

    def read_cm(self) -> dict[str, Any]:
        cm = self.core.read_namespaced_config_map(self.cm_name, self.namespace)
        return dict(cm.data or {})

    def read_secret(self) -> AxfrFragmentModel:
        st = read_axfr_secret(
            self.core,
            namespace=self.namespace,
            secret_name=self.secret_name,
            secret_key=self.secret_key,
        )
        # Нет Secret / нет ключа в нём — считаем, что ключей пока нет.
        if st.code in ("not_found", "missing_key", "empty_value") or st.content is None:
            if st.code in ("not_found", "missing_key", "empty_value"):
                return AxfrFragmentModel()
            raise HTTPException(status_code=503, detail=st.message)
        return tsig.read_fragment(st.content)

    def zone_names(self, data: dict[str, Any] | None = None) -> list[str]:
        d = data if data is not None else self.read_cm()
        return sorted(k[:-5] for k in d if k.endswith(".zone"))


def _ctx() -> _Ctx:
    try:
        return _Ctx()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"Нет доступа к кластеру: {e}") from e


# ── Чтение ──────────────────────────────────────────────────────────────────


@router.get("")
def list_keys(_: Dict[str, Any] = Depends(_get_current_user)) -> Dict[str, Any]:
    """Ключи из Secret + карточки (алгоритм, scope, зоны). Секретов нет."""
    ctx = _ctx()
    data = ctx.read_cm()
    knot_conf = data.get("knot.conf") or ""
    zones = ctx.zone_names(data)
    model = ctx.read_secret()
    cards = {c["key_id"]: c for c in tsig.list_cards()}

    ids = sorted(set(cards) | {k.id for k in model.keys})
    keys = []
    for kid in ids:
        view = tsig.build_view(cards.get(kid), kid, model, knot_conf, zones)
        usage = tsig.usage(kid)
        d = view.as_dict()
        d["used_by"] = usage
        keys.append(d)
    return {"keys": keys}


@router.get("/algorithms")
def list_algorithms(_: Dict[str, Any] = Depends(_get_current_user)) -> Dict[str, Any]:
    return {
        "algorithms": list(tsig.SUPPORTED_ALGORITHMS),
        "readonly": list(tsig.READONLY_ALGORITHMS),
        "scopes": list(tsig.SCOPES),
    }


@router.get("/{key_id}/secret")
def reveal_secret(
    key_id: str,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Показать секрет ключа для настройки внешнего сервера (только admin)."""
    ctx = _ctx()
    model = ctx.read_secret()
    entry = tsig.secret_keys(model).get(key_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Ключа нет в Secret")
    return {
        "key_id": key_id,
        "algorithm": entry.algorithm,
        "secret": entry.secret,
    }


# ── Создание ────────────────────────────────────────────────────────────────


class AclBody(BaseModel):
    id: str = Field(..., description="id ACL, например axfr-secondary")
    action: str = Field("transfer", description="transfer | update | notify")
    address: list[str] = Field(default_factory=list, description="IP/CIDR, [] = любой")
    zones: list[str] = Field(
        default_factory=list,
        description="Зоны, к которым применить ACL (ключ действует только на них)",
    )


class CreateKeyBody(BaseModel):
    key_id: str = Field("", description="id ключа; пусто = сгенерировать")
    algorithm: str = "hmac-sha256"
    scope: str = Field("axfr", description="axfr | dns_update | both")
    description: str = ""
    acls: list[AclBody] = Field(default_factory=list)


def _apply_fragment(change, *, restart: bool = True, knot_conf: str | None = None) -> None:
    """Применить изменение: новый фрагмент → conf-check → Secret+ConfigMap → restart.

    `knot_conf` — уже изменённый конфиг (например, из него убрали ACL перед
    удалением ключа). Если None — берётся текущий из ConfigMap.
    """
    from app.main import (
        _trigger_knot_restart,
        _zone_files_from_cm,
    )
    from app.knot_validate import run_knotc_conf_check

    ctx = _ctx()
    data = ctx.read_cm()
    if knot_conf is None:
        knot_conf = data.get("knot.conf") or ""
    old_fragment = ctx.read_secret()
    new_fragment = change(ctx, data, old_fragment)

    import base64

    new_yaml = tsig.render(new_fragment)
    res = run_knotc_conf_check(
        knot_conf,
        _zone_files_from_cm(data),
        axfr_yaml=new_yaml,
    )
    if not res.ok:
        raise HTTPException(
            status_code=400,
            detail={"knotc": {"ran": res.ran, "ok": res.ok, "message": res.message}},
        )

    # 1) убрать ссылки на изменившиеся ACL из зон и записать knot.conf
    data["knot.conf"] = knot_conf
    cm = ctx.core.read_namespaced_config_map(ctx.cm_name, ctx.namespace)
    cm.data = data
    ctx.core.patch_namespaced_config_map(ctx.cm_name, ctx.namespace, cm)

    # 2) обновить Secret
    sec = ctx.core.read_namespaced_secret(ctx.secret_name, ctx.namespace)
    if sec.data is None:
        sec.data = {}
    sec.data[ctx.secret_key] = base64.b64encode(new_yaml.encode("utf-8")).decode("ascii")
    if sec.string_data is not None:
        sec.string_data = None
    ctx.core.replace_namespaced_secret(ctx.secret_name, ctx.namespace, sec)

    for k in new_fragment.keys:
        scope = tsig.infer_scope(tsig.key_acls(new_fragment, k.id))
        tsig.upsert_card(k.id, algorithm=k.algorithm, scope=scope)
    if restart:
        _trigger_knot_restart(ctx.apps)


@router.post("", status_code=201)
def create_key(
    body: CreateKeyBody,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    try:
        kid = (
            tsig.normalize_key_id(body.key_id)
            if body.key_id.strip()
            else f"tsig-{os.urandom(4).hex()}"
        )
        alg = tsig.validate_algorithm(body.algorithm)
        scope = tsig.validate_scope(body.scope)
        allowed_actions = tsig.ACTIONS_BY_SCOPE[scope]
        secret = tsig.generate_secret(alg)

        for a in body.acls:
            if a.action not in allowed_actions:
                raise tsig.TsigError(
                    f"ACL «{a.id}»: action={a.action} несовместим со scope={scope} "
                    f"({', '.join(allowed_actions)})"
                )
    except tsig.TsigError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    acl_specs = [a.model_dump() for a in body.acls]

    def change(ctx, data, old):
        model = tsig.add_key_to_model(
            old, key_id=kid, algorithm=alg, secret=secret, acls=acl_specs
        )
        return model

    try:
        _apply_fragment(change)
    except HTTPException:
        raise
    except tsig.TsigError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e

    tsig.upsert_card(kid, algorithm=alg, scope=scope, description=body.description)

    # Область действия: закрепить ACL за выбранными зонами.
    zone_targets: dict[str, set[str]] = {}
    for a in body.acls:
        for z in a.zones:
            zone_targets.setdefault(z, set()).add(a.id)
    if zone_targets:
        _assign_acls(zone_targets)

    return {
        "key_id": kid,
        "algorithm": alg,
        "scope": scope,
        "secret": secret,
        "status": "active",
        "acls": acl_specs,
        "zones": sorted(zone_targets),
    }


# ── Область действия ────────────────────────────────────────────────────────


class AssignBody(BaseModel):
    zones: list[str] = Field(default_factory=list, description="Зоны, где ключ действует")


def _assign_acls(zone_targets: dict[str, set[str]]) -> None:
    """Закрепить ACL за зонами в knot.conf (ConfigMap primary) + restart."""
    from app.main import _trigger_knot_restart
    from app.knot_acl import set_zone_acls

    ctx = _ctx()
    data = ctx.read_cm()
    knot_conf = data.get("knot.conf") or ""
    for zone, acl_ids in zone_targets.items():
        from app.knot_acl import _zone_acls

        current = _zone_acls(knot_conf, zone)
        merged = sorted(set(current) | acl_ids)
        knot_conf = set_zone_acls(knot_conf, zone, merged)
    data["knot.conf"] = knot_conf
    cm = ctx.core.read_namespaced_config_map(ctx.cm_name, ctx.namespace)
    cm.data = data
    ctx.core.patch_namespaced_config_map(ctx.cm_name, ctx.namespace, cm)
    _trigger_knot_restart(ctx.apps)


@router.put("/{key_id}/zones")
def assign_zones(
    key_id: str,
    body: AssignBody,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Заменить набор зон, на которые действует ключ (через его ACL)."""
    ctx = _ctx()
    model = ctx.read_secret()
    if key_id not in tsig.secret_keys(model):
        raise HTTPException(status_code=404, detail="Ключа нет в Secret")
    acls = tsig.key_acls(model, key_id)
    if not acls:
        raise HTTPException(
            status_code=400,
            detail="У ключа нет ACL — сначала создайте ACL с действием transfer/update",
        )
    data = ctx.read_cm()
    knot_conf = data.get("knot.conf") or ""
    all_zones = ctx.zone_names(data)
    acl_ids = {a["id"] for a in acls}
    target = set(body.zones)
    unknown = target - set(all_zones)
    if unknown:
        raise HTTPException(status_code=400, detail=f"Нет зон: {sorted(unknown)}")

    for z in all_zones:
        current = set(tsig.zone_acl_ids(knot_conf, z))
        if z in target:
            current |= acl_ids
        else:
            current -= acl_ids
        knot_conf = set_zone_acls(knot_conf, z, sorted(current))

    data["knot.conf"] = knot_conf
    cm = ctx.core.read_namespaced_config_map(ctx.cm_name, ctx.namespace)
    cm.data = data
    ctx.core.patch_namespaced_config_map(ctx.cm_name, ctx.namespace, cm)
    from app.main import _trigger_knot_restart

    _trigger_knot_restart(ctx.apps)
    return {"status": "ok", "key_id": key_id, "zones": sorted(target)}


# ── Статус ──────────────────────────────────────────────────────────────────


@router.post("/{key_id}/revoke")
def revoke_key(
    key_id: str,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Отозвать ключ: убрать его ACL из всех зон и удалить ключ из Secret.

    Остальные ключи (включая те, что были в общем ACL) не затрагиваются.
    """
    ctx = _ctx()
    data = ctx.read_cm()
    model = ctx.read_secret()
    if key_id not in tsig.secret_keys(model):
        raise HTTPException(status_code=404, detail="Ключа нет в Secret")

    # Карточка может отсутствовать (ключ завели руками) — заводим, чтобы
    # сохранить статус revoked после удаления из Secret.
    if tsig.get_card(key_id) is None:
        entry = tsig.secret_keys(model)[key_id]
        tsig.upsert_card(
            key_id,
            algorithm=entry.algorithm,
            scope=tsig.infer_scope(tsig.key_acls(model, key_id)),
        )

    knot_conf = data.get("knot.conf") or ""
    acl_ids = {a["id"] for a in tsig.key_acls(model, key_id)}
    for z in ctx.zone_names(data):
        for acl in acl_ids & set(tsig.zone_acl_ids(knot_conf, z)):
            knot_conf = remove_acl_from_zones(knot_conf, [z], acl)
    data["knot.conf"] = knot_conf

    def change(ctx, data2, old):
        return tsig.remove_key_from_model(old, key_id)

    _apply_fragment(change, knot_conf=knot_conf)
    tsig.set_card_status(key_id, "revoked")
    return {
        "status": "revoked",
        "key_id": key_id,
        "secret_removed": True,
        "acls_removed": sorted(acl_ids),
    }


@router.post("/{key_id}/restore")
def restore_key(
    key_id: str,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Снять отметку revoked (если ключ по-прежнему в Secret)."""
    ctx = _ctx()
    model = ctx.read_secret()
    if key_id not in tsig.secret_keys(model):
        raise HTTPException(
            status_code=409,
            detail="Ключа нет в Secret — отозванный ключ нужно создать заново",
        )
    tsig.set_card_status(key_id, "active")
    return {"status": "active", "key_id": key_id}


@router.delete("/{key_id}")
def delete_key(
    key_id: str,
    _: Dict[str, Any] = Depends(_get_current_user),
) -> Dict[str, Any]:
    """Удалить ключ из Secret и карточку из БД (если нигде не используется)."""
    ctx = _ctx()
    model = ctx.read_secret()
    usage = tsig.usage(key_id)
    zones_in_db = tsig.zone_assignments(key_id)
    if usage["servers"] or zones_in_db:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Ключ используется — сначала отвяжите его",
                "servers": usage["servers"],
                "zones": sorted(set(usage["zones"]) | set(zones_in_db)),
            },
        )
    if key_id in tsig.secret_keys(model):
        def change(ctx, data, old):
            return tsig.remove_key_from_model(old, key_id)

        _apply_fragment(change)
    tsig.delete_card(key_id)
    return {"status": "deleted", "key_id": key_id}
