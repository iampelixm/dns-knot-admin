"""Массовая правка `acl:` у зон в knot.conf (для управления областью действия TSIG)."""

from __future__ import annotations

from typing import Iterable

from app.knot_conf import _zone_block_span, list_zone_field


def _acl_indent(lines: list[str], start: int, end: int) -> str | None:
    for i in range(start, end):
        if lines[i].lstrip().startswith("acl:"):
            return lines[i][: len(lines[i]) - len(lines[i].lstrip())]
    return None


def set_zone_acls(knot_conf: str, zone_name: str, acl_ids: list[str]) -> str:
    """Заменить `acl:` блока зоны. Пустой список — удалить строку."""
    lines = knot_conf.splitlines()
    start, end = _zone_block_span(lines, zone_name)
    indent = _acl_indent(lines, start, end)
    if indent is None:
        # Нет строки acl — вставляем после file: (или после domain).
        indent = "    "
        insert_at = start + 1
        for i in range(start, end):
            if lines[i].lstrip().startswith("file:"):
                insert_at = i + 1
                indent = lines[i][: len(lines[i]) - len(lines[i].lstrip())]
                break
        if acl_ids:
            lines.insert(insert_at, f"{indent}acl: [{', '.join(acl_ids)}]")
    else:
        idx = next(i for i in range(start, end) if lines[i].lstrip().startswith("acl:"))
        if acl_ids:
            lines[idx] = f"{indent}acl: [{', '.join(acl_ids)}]"
        else:
            del lines[idx]
    out = "\n".join(lines)
    return out + "\n" if knot_conf.endswith("\n") else out


def add_acl_to_zones(knot_conf: str, zone_names: Iterable[str], acl_id: str) -> str:
    out = knot_conf
    for z in zone_names:
        current = _zone_acls(out, z)
        if acl_id not in current:
            out = set_zone_acls(out, z, [*current, acl_id])
    return out


def remove_acl_from_zones(knot_conf: str, zone_names: Iterable[str], acl_id: str) -> str:
    out = knot_conf
    for z in zone_names:
        current = _zone_acls(out, z)
        if acl_id in current:
            out = set_zone_acls(out, z, [a for a in current if a != acl_id])
    return out


def _zone_acls(knot_conf: str, zone_name: str) -> list[str]:
    val = list_zone_field(knot_conf, zone_name, "acl")
    if val is None:
        return []
    if isinstance(val, list):
        return val
    return [val]


def zones_using_acl(knot_conf: str, zone_names: Iterable[str], acl_id: str) -> list[str]:
    return [z for z in zone_names if acl_id in _zone_acls(knot_conf, z)]


def all_used_acls(knot_conf: str, zone_names: Iterable[str]) -> set[str]:
    used: set[str] = set()
    for z in zone_names:
        used.update(_zone_acls(knot_conf, z))
    return used
