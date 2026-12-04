"""TSIG-ключи и ACL: единственный источник правды — Secret `knot-axfr`.

Секреты TSIG **никогда** не хранятся в SQLite. В БД (`tsig_keys`) лежит только
несекретная карточка ключа: алгоритм, назначение (scope), область действия
(зоны), статус. Секрет читается из Secret в момент показа/экспорта/проверки и
в API-ответы по умолчанию не попадает.

Область действия ключа задаётся двумя вещами в knot.conf:

* `acl` (в Secret) — какие адреса и с каким `action` (`transfer`/`update`)
  могут пользоваться ключом. Именно ACL ограничивает, *что можно делать*;
* `zone[].acl` (в ConfigMap) — какие ACL применимы к конкретной зоне, то есть
  для каких зон ключ вообще активен.

`scope`:
  * `axfr`       — только `transfer` (вторички забирают зону);
  * `dns_update` — `update` (RFC2136, cert-manager, DDNS);
  * `both`       — и transfer, и update (редко, требует явного подтверждения).

Модуль работает поверх уже существующих `axfr_fragment_model` (разбор/сборка
YAML фрагмента) и `axfr_secret` (чтение/запись Secret).
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Any, Iterable

from app import db as _db
from app.axfr_fragment_model import (
    AxfrAclItem,
    AxfrFragmentModel,
    AxfrKeyItem,
    parse_axfr_fragment,
    render_axfr_fragment,
)
from app.axfr_secret import validate_tsig_key_id
from app.knot_acl import (
    all_used_acls,
    remove_acl_from_zones,
    set_zone_acls,
    zones_using_acl,
)
from app.knot_conf import list_zone_field

# Алгоритмы, которые понимает Knot 3.4. hmac-md5 оставлен только для чтения
# старых конфигов, создавать его нельзя.
SUPPORTED_ALGORITHMS: tuple[str, ...] = (
    "hmac-sha256",
    "hmac-sha384",
    "hmac-sha512",
    "hmac-sha224",
    "hmac-sha1",
)
READONLY_ALGORITHMS: tuple[str, ...] = ("hmac-md5",)
SCOPES: tuple[str, ...] = ("axfr", "dns_update", "both")

ACTIONS_BY_SCOPE: dict[str, tuple[str, ...]] = {
    "axfr": ("transfer",),
    "dns_update": ("update",),
    "both": ("transfer", "update"),
}


class TsigError(ValueError):
    """Ошибка валидации/операции с TSIG-ключом (для 400 в API)."""


@dataclass
class TsigKeyView:
    """Карточка ключа для UI. Секрет сюда не попадает."""

    key_id: str
    algorithm: str
    scope: str
    status: str
    description: str = ""
    created_at: str | None = None
    revoked_at: str | None = None
    # Вычисляется по Secret + knot.conf:
    acls: list[dict[str, Any]] = field(default_factory=list)
    zones: list[str] = field(default_factory=list)
    in_secret: bool = False
    # Нет карточки в БД (ключ заведён руками) либо нет секрета в Secret.
    drift: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "algorithm": self.algorithm,
            "scope": self.scope,
            "status": self.status,
            "description": self.description,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
            "acls": self.acls,
            "zones": self.zones,
            "in_secret": self.in_secret,
            "drift": self.drift,
        }


def normalize_key_id(raw: str) -> str:
    try:
        return validate_tsig_key_id(raw)
    except ValueError as e:
        raise TsigError(str(e)) from e


def validate_algorithm(algorithm: str) -> str:
    alg = (algorithm or "").strip().lower()
    if alg in READONLY_ALGORITHMS:
        raise TsigError(
            f"{alg} поддерживается только для чтения: создайте ключ с hmac-sha256 "
            "или новее"
        )
    if alg not in SUPPORTED_ALGORITHMS:
        raise TsigError(f"algorithm: {', '.join(SUPPORTED_ALGORITHMS)}")
    return alg


def validate_scope(scope: str) -> str:
    s = (scope or "").strip()
    if s not in SCOPES:
        raise TsigError(f"scope: {', '.join(SCOPES)}")
    return s


def generate_secret(algorithm: str) -> str:
    """Base64-секрет нужной длины (RFC: длина ключа = размер выхода HMAC)."""
    bits = {
        "hmac-sha1": 160,
        "hmac-sha224": 224,
        "hmac-sha256": 256,
        "hmac-sha384": 384,
        "hmac-sha512": 512,
        "hmac-md5": 128,
    }.get(algorithm, 256)
    import base64

    return base64.b64encode(secrets.token_bytes(bits // 8)).decode("ascii")


# ── Чтение Secret ───────────────────────────────────────────────────────────


def read_fragment(content: str | None) -> AxfrFragmentModel:
    """Разобрать YAML фрагмента Secret в модель (пустой → пустая модель)."""
    if not content or not content.strip():
        return AxfrFragmentModel()
    model, warn = parse_axfr_fragment(content)
    if model is None:
        raise TsigError(f"Фрагмент Secret не разобран: {warn}")
    return model


def secret_keys(model: AxfrFragmentModel) -> dict[str, AxfrKeyItem]:
    return {k.id: k for k in model.keys}


def key_acls(model: AxfrFragmentModel, key_id: str) -> list[dict[str, Any]]:
    """ACL из Secret, которые ссылаются на данный ключ."""
    out: list[dict[str, Any]] = []
    for a in model.acls:
        if key_id in a.key:
            out.append({"id": a.id, "action": a.action, "address": list(a.address)})
    return out


def infer_scope(acls: Iterable[dict[str, Any]]) -> str:
    actions = {a.get("action") for a in acls}
    if "transfer" in actions and "update" in actions:
        return "both"
    if "update" in actions:
        return "dns_update"
    return "axfr"


# ── Область действия: ACL ↔ зоны ────────────────────────────────────────────


def zone_acl_ids(knot_conf: str, zone_name: str) -> list[str]:
    val = list_zone_field(knot_conf, zone_name, "acl")
    if val is None:
        return []
    if isinstance(val, list):
        return val
    return [val]


def zones_for_acl(knot_conf: str, zone_names: Iterable[str], acl_id: str) -> list[str]:
    return zones_using_acl(knot_conf, zone_names, acl_id)


def assigned_acls(knot_conf: str, zone_names: Iterable[str]) -> set[str]:
    """Все ACL, реально используемые зонами в knot.conf."""
    return all_used_acls(knot_conf, zone_names)


def add_acl_to_zone(knot_conf: str, zone_name: str, acl_id: str) -> str:
    """Добавить ACL к зоне (идемпотентно, порядок сохраняется)."""
    current = zone_acl_ids(knot_conf, zone_name)
    if acl_id in current:
        return knot_conf
    return set_zone_acls(knot_conf, zone_name, [*current, acl_id])


def remove_acl_from_zone(knot_conf: str, zone_name: str, acl_id: str) -> str:
    current = zone_acl_ids(knot_conf, zone_name)
    if acl_id not in current:
        return knot_conf
    return set_zone_acls(knot_conf, zone_name, [a for a in current if a != acl_id])


# ── Карточки ключей в БД (без секретов) ─────────────────────────────────────


def sync_cards_from_secret(model: AxfrFragmentModel) -> int:
    """Завести/обновить карточки ключей из Secret (без секретов).

    Используется при старте, чтобы UI сразу видел существующие ключи.
    Не удаляет карточки: этим занимается явная операция delete.
    """
    created = 0
    conn = _db.get_db()
    try:
        for k in model.keys:
            scope = infer_scope(key_acls(model, k.id))
            row = conn.execute(
                "SELECT key_id FROM tsig_keys WHERE key_id = ?", (k.id,)
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE tsig_keys SET algorithm = ?, scope = ? WHERE key_id = ?",
                    (k.algorithm or "hmac-sha256", scope, k.id),
                )
                continue
            conn.execute(
                "INSERT OR IGNORE INTO tsig_keys "
                "(key_id, algorithm, secret_encrypted, scope, status) "
                "VALUES (?, ?, '', ?, 'active')",
                (k.id, k.algorithm or "hmac-sha256", scope),
            )
            created += 1
        conn.commit()
    finally:
        conn.close()
    return created


def get_card(key_id: str) -> dict | None:
    conn = _db.get_db()
    row = conn.execute(
        "SELECT key_id, algorithm, scope, status, description, created_at, revoked_at "
        "FROM tsig_keys WHERE key_id = ?",
        (key_id,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def list_cards() -> list[dict]:
    conn = _db.get_db()
    rows = conn.execute(
        "SELECT key_id, algorithm, scope, status, description, created_at, revoked_at "
        "FROM tsig_keys ORDER BY key_id"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def upsert_card(
    key_id: str,
    *,
    algorithm: str,
    scope: str,
    description: str = "",
    status: str = "active",
) -> None:
    conn = _db.get_db()
    try:
        conn.execute(
            "INSERT INTO tsig_keys (key_id, algorithm, secret_encrypted, scope, status, description) "
            "VALUES (?, ?, '', ?, ?, ?) "
            "ON CONFLICT(key_id) DO UPDATE SET "
            "algorithm = excluded.algorithm, scope = excluded.scope, "
            "status = excluded.status, description = excluded.description",
            (key_id, algorithm, scope, status, description),
        )
        conn.commit()
    finally:
        conn.close()


def set_card_status(key_id: str, status: str) -> bool:
    conn = _db.get_db()
    conn.execute(
        "UPDATE tsig_keys SET status = ?, "
        "revoked_at = CASE WHEN ? = 'revoked' THEN datetime('now') ELSE NULL END "
        "WHERE key_id = ?",
        (status, status, key_id),
    )
    n = conn.execute("SELECT changes()").fetchone()[0]
    conn.commit()
    conn.close()
    return n > 0


def delete_card(key_id: str) -> bool:
    conn = _db.get_db()
    conn.execute("DELETE FROM tsig_keys WHERE key_id = ?", (key_id,))
    n = conn.execute("SELECT changes()").fetchone()[0]
    conn.commit()
    conn.close()
    return n > 0


def zone_assignments(key_id: str) -> list[str]:
    """Зоны, у которых в БД закреплён этот ключ (zone_servers.tsig_key_id)."""
    conn = _db.get_db()
    rows = conn.execute(
        "SELECT DISTINCT zone_name FROM zone_servers WHERE tsig_key_id = ?",
        (key_id,),
    ).fetchall()
    conn.close()
    return [r["zone_name"] for r in rows]


def usage(key_id: str) -> dict[str, list[str]]:
    """Где ключ используется: DNS-серверы и зоны (из БД)."""
    conn = _db.get_db()
    servers = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM dns_servers WHERE tsig_key_id = ?", (key_id,)
        ).fetchall()
    ]
    zones = [
        r["zone_name"]
        for r in conn.execute(
            "SELECT DISTINCT zone_name FROM zone_servers WHERE tsig_key_id = ?",
            (key_id,),
        ).fetchall()
    ]
    conn.close()
    return {"servers": servers, "zones": zones}


# ── Сборка модели фрагмента ─────────────────────────────────────────────────


def build_view(
    card: dict | None,
    key_id: str,
    model: AxfrFragmentModel,
    knot_conf: str,
    zone_names: Iterable[str],
) -> TsigKeyView:
    secret_key = secret_keys(model).get(key_id)
    acls = key_acls(model, key_id) if secret_key else []
    view = TsigKeyView(
        key_id=key_id,
        algorithm=(card or {}).get("algorithm")
        or (secret_key.algorithm if secret_key else "hmac-sha256"),
        scope=(card or {}).get("scope") or infer_scope(acls),
        status=(card or {}).get("status", "active"),
        description=(card or {}).get("description", "") or "",
        created_at=(card or {}).get("created_at"),
        revoked_at=(card or {}).get("revoked_at"),
        acls=acls,
        in_secret=bool(secret_key),
    )
    zns = list(zone_names)
    view.zones = sorted(
        {z for a in acls for z in zones_for_acl(knot_conf, zns, a["id"])}
    )
    if card is None and secret_key:
        view.drift = "в Secret, но без карточки в БД"
    elif card is not None and not secret_key:
        view.drift = "карточка есть, но ключа нет в Secret"
    return view


# ── Изменение фрагмента ─────────────────────────────────────────────────────


def add_key_to_model(
    model: AxfrFragmentModel,
    *,
    key_id: str,
    algorithm: str,
    secret: str,
    acls: list[dict[str, Any]],
) -> AxfrFragmentModel:
    """Добавить key и его acl в модель. Возвращает новую модель."""
    if any(k.id == key_id for k in model.keys):
        raise TsigError(f"Ключ '{key_id}' уже есть в Secret")
    keys = [*model.keys, AxfrKeyItem(id=key_id, algorithm=algorithm, secret=secret)]

    existing_acl_ids = {a.id for a in model.acls}
    new_acls = list(model.acls)
    for a in acls:
        aid = str(a.get("id") or "").strip()
        if not aid:
            raise TsigError("У ACL должен быть id")
        if aid in existing_acl_ids:
            raise TsigError(f"ACL '{aid}' уже существует")
        new_acls.append(
            AxfrAclItem(
                id=aid,
                action=str(a.get("action") or "transfer"),
                address=[str(x) for x in (a.get("address") or [])],
                key=[key_id],
            )
        )
        existing_acl_ids.add(aid)
    return model.model_copy(update={"keys": keys, "acls": new_acls})


def remove_key_from_model(model: AxfrFragmentModel, key_id: str) -> AxfrFragmentModel:
    keys = [k for k in model.keys if k.id != key_id]
    acls = []
    for a in model.acls:
        rest = [k for k in a.key if k != key_id]
        if rest:
            acls.append(a.model_copy(update={"key": rest}))
    return model.model_copy(update={"keys": keys, "acls": acls})


def render(model: AxfrFragmentModel) -> str:
    return render_axfr_fragment(model)
