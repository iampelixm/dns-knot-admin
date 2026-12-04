"""Парсинг и сериализация knot.conf с сохранением комментариев (ruamel.yaml).

Knot допускает несколько одноимённых верхнеуровневых секций (`remote:`,
`acl:` и т.п.) и объединяет их. Обычный YAML-парсер падает на дубликатах, а
`allow_duplicate_keys=True` молча оставляет только последнее значение. Поэтому
используем свой конструктор: значения одноимённых секций складываются в один
список, порядок и комментарии сохраняются.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ruamel.yaml import YAML


def _yaml() -> YAML:
    y = YAML()
    y.preserve_quotes = True
    y.default_flow_style = False
    y.indent(mapping=2, sequence=4, offset=2)
    return y


def _merge_duplicate_sections(text: str) -> str:
    """Склеить дубли верхнеуровневых секций перед разбором.

    Делает это текстово и осторожно: только для строк без отступа вида
    `name:`, у которых уже встречалось такое же имя на верхнем уровне.
    Вложенные строки переносятся под первое вхождение.
    """
    lines = text.splitlines()
    merged: list[str] = []
    seen: dict[str, int] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        is_top = line and not line.startswith(" ") and not line.startswith("#") \
            and not line.startswith("-") and ":" in line
        if not is_top:
            merged.append(line)
            i += 1
            continue
        name = line.split(":", 1)[0].strip()
        if name not in seen:
            seen[name] = len(merged)
            merged.append(line)
            i += 1
            continue
        # Дубликат: собираем его блок (до следующего top-level) и вставляем
        # элементы под первым вхождением (если это список).
        block: list[str] = []
        i += 1
        while i < len(lines):
            nxt = lines[i]
            top = nxt and not nxt.startswith(" ") and not nxt.startswith("#") \
                and not nxt.startswith("-") and ":" in nxt
            if top:
                break
            block.append(nxt)
            i += 1
        insert_at = seen[name]
        # Найти конец блока первого вхождения.
        end = insert_at + 1
        while end < len(merged):
            nxt = merged[end]
            top = nxt and not nxt.startswith(" ") and not nxt.startswith("#") \
                and not nxt.startswith("-") and ":" in nxt
            if top:
                break
            end += 1
        merged[end:end] = block
    out = "\n".join(merged)
    # Дубли оставляли лишние пустые строки — схлопываем двойные.
    while "\n\n\n" in out:
        out = out.replace("\n\n\n", "\n\n")
    return out + ("\n" if text.endswith("\n") else "")


def parse_knot_conf(text: str) -> Any:
    """Разобрать конфиг Knot, склеив повторяющиеся секции."""
    if not text.strip():
        return {}
    y = _yaml()
    y.allow_duplicate_keys = False
    return y.load(_merge_duplicate_sections(text)) or {}


def serialize_knot_conf(data: Any) -> str:
    y = _yaml()
    from io import StringIO

    buf = StringIO()
    y.dump(data, buf)
    s = buf.getvalue()
    if s and not s.endswith("\n"):
        s += "\n"
    return s


def load_schema() -> dict[str, Any]:
    path = Path(__file__).resolve().parent / "knot_schema" / "schema.json"
    import json

    with path.open(encoding="utf-8") as f:
        return json.load(f)
