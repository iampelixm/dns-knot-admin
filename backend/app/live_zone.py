"""Чтение реальной (живой) зоны с primary через AXFR и сверка с ConfigMap.

Зачем: ConfigMap — это «желаемое» состояние, а Knot может содержать записи,
добавленные мимо dnsadmin (nsupdate/DDNS, правки на сервере). Такие записи
не попадают в историю/бэкап и теряются при рестарте (сервис пересоздаёт
`/zones` из ConfigMap). Здесь мы читаем фактическую зону и умеем:
  - снимать версию реального состояния;
  - находить записи «есть в DNS, нет в ConfigMap»;
  - вливать их в ConfigMap, чтобы они стали durable.
"""

from __future__ import annotations

import logging
from typing import Any

import dns.query
import dns.rdatatype
import dns.tsigkeyring
import dns.zone

from app.axfr_fragment_model import parse_axfr_fragment
from app.zone_editor import form_to_zone_text, zone_text_to_form

logger = logging.getLogger(__name__)

DEFAULT_KEY_ID = "secondary-01"
# Генерируемые/служебные типы, которые не хранятся в исходном zone-файле.
_SKIP_TYPES = {
    dns.rdatatype.RRSIG,
    dns.rdatatype.NSEC,
    dns.rdatatype.NSEC3,
    dns.rdatatype.NSEC3PARAM,
    dns.rdatatype.DNSKEY,
    dns.rdatatype.CDNSKEY,
    dns.rdatatype.CDS,
}

# Префиксы имён, которые не тянем из живой зоны в ConfigMap (эфемерные).
DEFAULT_SKIP_PREFIXES = ("_acme-challenge",)


class LiveZoneError(Exception):
    """Не удалось получить живую зону."""


def primary_host() -> str:
    from app.main import KNOT_INSTANCES_LIST

    for inst in KNOT_INSTANCES_LIST:
        if inst.get("role") == "primary" and inst.get("ip"):
            return str(inst["ip"])
    return "knot"


def _load_tsig_key() -> tuple[dns.tsigkeyring.Keyring, str]:
    from app.main import (
        KNOT_AXFR_SECRET_KEY,
        KNOT_AXFR_SECRET_NAME,
        NAMESPACE,
        get_clients,
    )
    from app.axfr_secret import read_axfr_secret

    core, _ = get_clients()
    st = read_axfr_secret(
        core,
        namespace=NAMESPACE,
        secret_name=KNOT_AXFR_SECRET_NAME,
        secret_key=KNOT_AXFR_SECRET_KEY,
    )
    if not st.content:
        raise LiveZoneError(st.message or "AXFR-секрет не прочитан")
    model, warn = parse_axfr_fragment(st.content)
    if model is None:
        raise LiveZoneError(f"AXFR-фрагмент не разобран: {warn}")
    keys = [k for k in model.keys if k.secret]
    if not keys:
        raise LiveZoneError("В AXFR-секрете нет ключей с secret")
    key = next((k for k in keys if k.id == DEFAULT_KEY_ID), keys[0])
    keyring = dns.tsigkeyring.from_text({key.id: key.secret})
    return keyring, key.id


def fetch_live_zone(zone_name: str, timeout: float = 8.0) -> str:
    """AXFR с primary → текст зоны без DNSSEC-артефактов."""
    host = primary_host()
    keyring, keyname = _load_tsig_key()
    try:
        xfr = dns.query.xfr(
            host,
            zone_name,
            keyring=keyring,
            keyname=keyname,
            keyalgorithm="hmac-sha256",
            timeout=timeout,
            lifetime=timeout * 2,
        )
        # ВАЖНО: relativize=False у xfr ломает dns.zone.from_xfr (NoSOA).
        # Разбираем относительные имена и делаем их абсолютными при рендере.
        zone = dns.zone.from_xfr(xfr)
    except Exception as e:  # noqa: BLE001 — сеть/TSIG/формат
        raise LiveZoneError(f"AXFR {zone_name} с {host} не удался: {e}") from e
    return zone_to_text(zone)


def zone_to_text(zone: dns.zone.Zone) -> str:
    origin = zone.origin
    lines: list[str] = []
    for name, node in zone.nodes.items():
        abs_name = name if name.is_absolute() else name.derelativize(origin)
        for rds in node.rdatasets:
            if rds.rdtype in _SKIP_TYPES:
                continue
            rtype = dns.rdatatype.to_text(rds.rdtype)
            for rr in rds:
                lines.append(
                    f"{abs_name.to_text()} {rds.ttl} IN {rtype} "
                    f"{rr.to_text(origin=origin, relativize=False)}"
                )
    return "\n".join(sorted(lines)) + "\n"


def _record_key(zone_name: str, rec: dict) -> tuple[str, str, str]:
    from app.records import canonical_value

    return (
        str(rec.get("name") or "@").lower(),
        str(rec.get("rtype") or "").upper(),
        canonical_value(zone_name, rec.get("rtype") or "A", rec.get("value") or ""),
    )


def diff_records(
    zone_name: str,
    cm_text: str,
    live_text: str,
    *,
    skip_prefixes: tuple[str, ...] = DEFAULT_SKIP_PREFIXES,
) -> dict[str, Any]:
    """Вернуть {missing: [...], extra: [...]} относительно ConfigMap."""
    cm_form = zone_text_to_form(zone_name, cm_text)
    live_form = zone_text_to_form(zone_name, live_text)

    cm_keys = {_record_key(zone_name, r) for r in cm_form.get("records", [])}
    missing: list[dict] = []
    live_keys: set[tuple[str, str, str]] = set()
    for rec in live_form.get("records", []):
        key = _record_key(zone_name, rec)
        live_keys.add(key)
        if key in cm_keys:
            continue
        owner = key[0]
        if any(owner.startswith(p) for p in skip_prefixes):
            continue
        missing.append(
            {
                "name": rec.get("name", "@"),
                "rtype": rec.get("rtype", "A"),
                "value": rec.get("value", ""),
                "ttl": rec.get("ttl"),
            }
        )

    extra = [
        {
            "name": r.get("name", "@"),
            "rtype": r.get("rtype", "A"),
            "value": r.get("value", ""),
            "ttl": r.get("ttl"),
        }
        for r in cm_form.get("records", [])
        if _record_key(zone_name, r) not in live_keys
        and not any(str(r.get("name", "@")).startswith(p) for p in skip_prefixes)
    ]
    return {"missing": missing, "extra": extra}


def merge_records(zone_name: str, cm_text: str, records: list[dict]) -> str:
    form = zone_text_to_form(zone_name, cm_text)
    form.setdefault("records", []).extend(
        {
            "name": r.get("name", "@"),
            "rtype": r.get("rtype", "A"),
            "value": r.get("value", ""),
            **({"ttl": r["ttl"]} if r.get("ttl") not in (None, "", 0) else {}),
        }
        for r in records
    )
    return form_to_zone_text(zone_name, form)


def normalized_checksum(zone_name: str, text: str) -> str:
    """sha256 содержимого без учёта serial и порядка строк (для детекта изменений)."""
    import hashlib

    try:
        form = zone_text_to_form(zone_name, text)
        form["soa"] = dict(form.get("soa") or {})
        form["soa"]["serial"] = 0
        # Порядок записей в исходном тексте произвольный — сортируем, иначе
        # одинаковые зоны дают разные checksum-ы (и поллер плодит версии).
        form["records"] = sorted(
            form.get("records", []),
            key=lambda r: (
                str(r.get("name", "@")).lower(),
                str(r.get("rtype", "")).upper(),
                str(r.get("value", "")),
                int(r.get("ttl") or 0),
            ),
        )
        form["ns"] = sorted(form.get("ns", []), key=lambda n: str(n.get("host", "")))
        canonical = form_to_zone_text(zone_name, form)
    except Exception:
        canonical = text
    return hashlib.sha256(canonical.encode()).hexdigest()
