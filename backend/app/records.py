"""Операции над отдельными записями зоны поверх её текста (ConfigMap).

Зона остаётся единственным каноническим представлением: операции парсят
текущий zone-файл, меняют один RRset и отдают текст обратно. Стабильный
`id` записи — sha256 от (owner, type, canonical rdata), поэтому он не зависит
от TTL и порядка строк, но меняется при изменении значения.
"""

from __future__ import annotations

import hashlib

import dns.name
import dns.rdataclass
import dns.rdatatype
import dns.rdata

from app.zone_editor import form_to_zone_text, zone_text_to_form

CNAME = "CNAME"


class RecordError(Exception):
    """Ошибка операции с записью. code: invalid | not_found | conflict."""

    def __init__(self, message: str, code: str = "invalid") -> None:
        super().__init__(message)
        self.code = code


def _origin(zone_name: str) -> dns.name.Name:
    return dns.name.from_text(zone_name.strip().rstrip("."))


def normalize_owner(zone_name: str, name: str) -> str:
    """Привести имя к виду формы: '@' для apex, иначе относительное имя."""
    origin = _origin(zone_name)
    raw = (name or "@").strip()
    if raw in ("@", "", "."):
        return "@"
    try:
        fqdn = dns.name.from_text(raw, origin=origin)
    except (dns.name.EmptyLabel, dns.name.LabelTooLong, dns.name.BadEscape, ValueError):
        raise RecordError(f"Некорректное имя записи: {name!r}")
    if not fqdn.is_subdomain(origin):
        raise RecordError(f"Имя {name!r} не принадлежит зоне {zone_name}")
    if fqdn == origin:
        return "@"
    return fqdn.relativize(origin).to_text().rstrip(".")


def fqdn(zone_name: str, name: str) -> str:
    return dns.name.from_text(normalize_owner(zone_name, name), origin=_origin(zone_name)).to_text()


def _value_for_from_text(rtype: str, value: str) -> str:
    """Подготовить значение из API к парсингу dnspython."""
    if rtype == "TXT":
        chunks = [value[i : i + 255] for i in range(0, len(value), 255)] or [""]
        return " ".join(
            '"' + c.replace("\\", "\\\\").replace('"', '\\"') + '"' for c in chunks
        )
    return value.strip()


def canonical_value(zone_name: str, rtype: str, value: str) -> str:
    """Канонический rdata-текст (для сравнения и id)."""
    rt = (rtype or "A").strip().upper()
    try:
        rdtype = dns.rdatatype.from_text(rt)
    except dns.rdatatype.UnknownRdatatype:
        raise RecordError(f"Неизвестный тип записи: {rtype!r}")
    try:
        rdata = dns.rdata.from_text(
            dns.rdataclass.IN,
            rdtype,
            _value_for_from_text(rt, value),
            origin=_origin(zone_name),
        )
    except Exception as e:  # noqa: BLE001 — dnspython кидает разные типы
        raise RecordError(f"Некорректное значение {rt} {value!r}: {e}")
    return rdata.to_text()


def record_id(zone_name: str, name: str, rtype: str, value: str) -> str:
    key = "|".join(
        (
            normalize_owner(zone_name, name),
            (rtype or "").upper(),
            canonical_value(zone_name, rtype, value),
        )
    )
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _public_record(zone_name: str, form: dict, rec: dict) -> dict:
    rtype = (rec.get("rtype") or "").upper()
    value = rec.get("value") or ""
    default_ttl = int((form.get("soa") or {}).get("ttl") or 300)
    return {
        "id": record_id(zone_name, rec.get("name", "@"), rtype, value),
        "name": normalize_owner(zone_name, rec.get("name", "@")),
        "fqdn": fqdn(zone_name, rec.get("name", "@")),
        "rtype": rtype,
        "ttl": rec.get("ttl") if rec.get("ttl") not in (None, "", 0) else default_ttl,
        "value": value,
    }


def list_records(
    zone_name: str,
    content: str,
    *,
    name: str | None = None,
    rtype: str | None = None,
) -> list[dict]:
    form = zone_text_to_form(zone_name, content)
    out = [_public_record(zone_name, form, r) for r in form.get("records", [])]
    if name is not None:
        owner = normalize_owner(zone_name, name)
        out = [r for r in out if r["name"] == owner]
    if rtype is not None:
        want = rtype.strip().upper()
        out = [r for r in out if r["rtype"] == want]
    return out


def get_record(zone_name: str, content: str, rec_id: str) -> dict:
    for rec in list_records(zone_name, content):
        if rec["id"] == rec_id:
            return rec
    raise RecordError("Запись не найдена", code="not_found")


def _types_at_owner(zone_name: str, records: list[dict], owner: str) -> set[str]:
    return {
        (r.get("rtype") or "").upper()
        for r in records
        if normalize_owner(zone_name, r.get("name", "@")) == owner
    }


def _check_cname_conflict(
    zone_name: str, records: list[dict], owner: str, rtype: str, *, skip_index: int | None = None
) -> None:
    types = set()
    for i, r in enumerate(records):
        if i == skip_index:
            continue
        if normalize_owner(zone_name, r.get("name", "@")) != owner:
            continue
        types.add((r.get("rtype") or "").upper())
    if rtype == CNAME and types:
        raise RecordError(
            f"У имени {owner} уже есть записи ({', '.join(sorted(types))}); CNAME нельзя совмещать",
            code="conflict",
        )
    if rtype != CNAME and CNAME in types:
        raise RecordError(
            f"У имени {owner} уже есть CNAME; другие записи недопустимы",
            code="conflict",
        )


def add_record(
    zone_name: str,
    content: str,
    *,
    name: str,
    rtype: str,
    value: str,
    ttl: int | None = None,
) -> tuple[dict, dict, bool]:
    """Добавить запись. Возвращает (form, public_record, created)."""
    form = zone_text_to_form(zone_name, content)
    rt = rtype.strip().upper()
    owner = normalize_owner(zone_name, name)
    new_id = record_id(zone_name, owner, rt, value)
    for rec in form.get("records", []):
        public = _public_record(zone_name, form, rec)
        if public["id"] == new_id:
            return form, public, False
    _check_cname_conflict(zone_name, form.get("records", []), owner, rt)
    rec = {"name": owner, "rtype": rt, "value": value.strip()}
    if ttl is not None:
        rec["ttl"] = ttl
    form.setdefault("records", []).append(rec)
    public = _public_record(zone_name, form, rec)
    return form, public, True


def update_record(
    zone_name: str,
    content: str,
    rec_id: str,
    *,
    name: str | None = None,
    rtype: str | None = None,
    value: str | None = None,
    ttl: int | None = None,
) -> tuple[dict, dict]:
    form = zone_text_to_form(zone_name, content)
    records = form.get("records", [])
    for i, rec in enumerate(records):
        if _public_record(zone_name, form, rec)["id"] != rec_id:
            continue
        new_name = normalize_owner(zone_name, name) if name is not None else normalize_owner(
            zone_name, rec.get("name", "@")
        )
        new_type = (rtype or rec.get("rtype") or "A").strip().upper()
        new_value = value.strip() if value is not None else str(rec.get("value") or "")
        canonical_value(zone_name, new_type, new_value)  # валидация
        _check_cname_conflict(zone_name, records, new_name, new_type, skip_index=i)
        rec.update({"name": new_name, "rtype": new_type, "value": new_value})
        if ttl is not None:
            rec["ttl"] = ttl
        return form, _public_record(zone_name, form, rec)
    raise RecordError("Запись не найдена", code="not_found")


def delete_record(zone_name: str, content: str, rec_id: str) -> tuple[dict, dict]:
    form = zone_text_to_form(zone_name, content)
    records = form.get("records", [])
    for i, rec in enumerate(records):
        public = _public_record(zone_name, form, rec)
        if public["id"] == rec_id:
            records.pop(i)
            return form, public
    raise RecordError("Запись не найдена", code="not_found")


def delete_records(
    zone_name: str,
    content: str,
    *,
    name: str | None = None,
    rtype: str | None = None,
    value: str | None = None,
) -> tuple[dict, list[dict]]:
    """Удалить все записи, подходящие под фильтр (без фильтров — ошибка)."""
    if not (name or rtype or value):
        raise RecordError("Нужен хотя бы один фильтр: name, rtype или value")
    form = zone_text_to_form(zone_name, content)
    owner = normalize_owner(zone_name, name) if name else None
    want_type = rtype.strip().upper() if rtype else None
    want_canon = canonical_value(zone_name, want_type, value) if (want_type and value) else None

    removed: list[dict] = []
    keep: list[dict] = []
    for rec in form.get("records", []):
        public = _public_record(zone_name, form, rec)
        match = True
        if owner is not None and public["name"] != owner:
            match = False
        if want_type is not None and public["rtype"] != want_type:
            match = False
        if want_canon is not None and canonical_value(
            zone_name, public["rtype"], public["value"]
        ) != want_canon:
            match = False
        if match:
            removed.append(public)
        else:
            keep.append(rec)
    if not removed:
        raise RecordError("Записи не найдены", code="not_found")
    form["records"] = keep
    return form, removed


def render(zone_name: str, form: dict) -> str:
    return form_to_zone_text(zone_name, form)
