#!/usr/bin/env python3
"""MCP-сервер (stdio) для управления DNS-записями через dnsadmin.

Транспорт — JSON-RPC 2.0, по одному сообщению в строке (stdio).
Конфигурация через окружение:
  DNSADMIN_URL=https://dnsadmin.summer-site.ru
  DNSADMIN_TOKEN=dnsa_...
"""

from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dnsctl import ApiError, Client  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"

INSTRUCTIONS = """\
Сервер dnsadmin управляет DNS-зонами Knot DNS. Используй инструменты dns_*
для ЛЮБЫХ операций с DNS-записями (посмотреть, добавить, изменить, удалить,
история, сверка). НЕ используй для этого nsupdate/DDNS, не правь ConfigMap
knot-config, zone-файлы и knot.conf руками и не трогай поды Knot через kubectl:
записи, добавленные мимо dnsadmin, теряются при рестарте.

Порядок работы:
1. Сначала dns_list_records (с фильтром по name/rtype) или dns_get_record —
   увидеть текущее состояние и устойчивый id записи.
2. Перед любым изменением вызови его с dry_run=true и покажи пользователю,
   что именно изменится. Применяй без dry_run после подтверждения; если
   пользователь явно просит применить — можно сразу.
3. Одна операция = одно применение: оно перезапускает primary Knot (~15-20 с).
   Не делай несколько подряд, батчи изменения в одну операцию.
4. Запись пропала/не отдаётся: dns_live_zone покажет missing/extra,
   dns_reconcile вернёт потерянные записи в источник.
5. Откат: dns_list_versions -> dns_restore_version.
6. Ошибки: 403 — у токена нет прав/зоны; 409 — CNAME-конфликт или follower;
   400 — некорректное имя/значение; 502 — AXFR/живая зона недоступны.
"""


SERVER_INFO = {"name": "dnsadmin", "version": "1.0.0"}

_TOOLS = [
    {
        "name": "dns_list_zones",
        "description": "Список DNS-зон, которыми управляет dnsadmin. Начни с него, если неизвестно точное имя зоны.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "dns_list_records",
        "description": "Записи зоны с устойчивыми id (основной способ посмотреть DNS). Фильтры name/rtype необязательны. Вызывай перед любым изменением.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string", "description": "Имя зоны, напр. example.com"},
                "name": {"type": "string", "description": "Имя записи (relative или FQDN)"},
                "rtype": {"type": "string", "description": "Тип: A, AAAA, CNAME, TXT, MX…"},
            },
            "required": ["zone"],
        },
    },
    {
        "name": "dns_get_record",
        "description": "Получить одну запись по id из dns_list_records.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "id": {"type": "string", "description": "id записи из dns_list_records"},
            },
            "required": ["zone", "id"],
        },
    },
    {
        "name": "dns_add_record",
        "description": (
            "Добавить DNS-запись. Точный дубль — no-op. Сначала вызывай с dry_run=true "
            "и покажи пользователю; без dry_run применяет зону (serial bump + рестарт Knot "
            "~15-20 с). Не используй nsupdate вместо этого инструмента."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "name": {"type": "string", "description": "@ для apex"},
                "rtype": {"type": "string"},
                "value": {"type": "string"},
                "ttl": {"type": "integer", "minimum": 1},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["zone", "name", "rtype", "value"],
        },
    },
    {
        "name": "dns_update_record",
        "description": "Изменить значение/TTL/имя/тип записи по id. Сначала dry_run=true, затем применение.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "id": {"type": "string"},
                "name": {"type": "string"},
                "rtype": {"type": "string"},
                "value": {"type": "string"},
                "ttl": {"type": "integer", "minimum": 1},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["zone", "id"],
        },
    },
    {
        "name": "dns_delete_record",
        "description": "Удалить запись по id (получить id через dns_list_records). dry_run=true — показать без применения.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "id": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["zone", "id"],
        },
    },
    {
        "name": "dns_delete_records",
        "description": "Удалить все записи по фильтру (нужен хотя бы один: name/rtype/value). Сначала dry_run=true — операция массовая.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "name": {"type": "string"},
                "rtype": {"type": "string"},
                "value": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["zone"],
        },
    },
    {
        "name": "dns_live_zone",
        "description": (
            "Фактическая зона с primary (AXFR) и расхождения с источником: missing "
            "(есть в DNS, нет в ConfigMap) / extra. Используй, если запись пропала или "
            "не отдаётся."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"zone": {"type": "string"}},
            "required": ["zone"],
        },
    },
    {
        "name": "dns_reconcile",
        "description": "Вернуть в источник записи, которые есть в DNS, но потерялись (удаляются рестартом Knot). Сначала dry_run=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["zone"],
        },
    },
    {
        "name": "dns_list_versions",
        "description": "История версий зоны (бэкапы/изменения) — для отката и аудита.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["zone"],
        },
    },
    {
        "name": "dns_restore_version",
        "description": "Откатить зону к версии из истории (id — из dns_list_versions). Это применение с рестартом Knot.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "zone": {"type": "string"},
                "version_id": {"type": "integer"},
            },
            "required": ["zone", "version_id"],
        },
    },
]


def _client() -> Client:
    url = os.environ.get("DNSADMIN_URL", "http://dnsadmin.dns-knot.svc")
    token = os.environ.get("DNSADMIN_TOKEN", "")
    if not token:
        raise RuntimeError("DNSADMIN_TOKEN не задан")
    return Client(url, token)


def _q(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def call_tool(name: str, args: dict) -> dict:
    cli = _client()
    zone = _q(args.get("zone", ""))
    dry = {"dry_run": "true"} if args.get("dry_run") else None

    if name == "dns_list_zones":
        return cli.request("GET", "/api/zones")
    if name == "dns_list_records":
        return cli.request(
            "GET",
            f"/api/zones/{zone}/records",
            params={"name": args.get("name"), "rtype": args.get("rtype")},
        )
    if name == "dns_get_record":
        return cli.request("GET", f"/api/zones/{zone}/records/{_q(args['id'])}")
    if name == "dns_add_record":
        return cli.request(
            "POST",
            f"/api/zones/{zone}/records",
            params=dry,
            body={
                "name": args["name"],
                "rtype": args["rtype"],
                "value": args["value"],
                "ttl": args.get("ttl"),
            },
        )
    if name == "dns_update_record":
        return cli.request(
            "PUT",
            f"/api/zones/{zone}/records/{_q(args['id'])}",
            params=dry,
            body={
                "name": args.get("name"),
                "rtype": args.get("rtype"),
                "value": args.get("value"),
                "ttl": args.get("ttl"),
            },
        )
    if name == "dns_delete_record":
        return cli.request(
            "DELETE", f"/api/zones/{zone}/records/{_q(args['id'])}", params=dry
        )
    if name == "dns_delete_records":
        return cli.request(
            "DELETE",
            f"/api/zones/{zone}/records",
            params={
                "name": args.get("name"),
                "rtype": args.get("rtype"),
                "value": args.get("value"),
                "dry_run": "true" if args.get("dry_run") else None,
            },
        )
    if name == "dns_live_zone":
        return cli.request("GET", f"/api/zones/{zone}/live")
    if name == "dns_reconcile":
        return cli.request("POST", f"/api/zones/{zone}/reconcile", params=dry)
    if name == "dns_list_versions":
        return cli.request(
            "GET", f"/api/zones/{zone}/versions", params={"limit": args.get("limit", 20)}
        )
    if name == "dns_restore_version":
        return cli.request(
            "POST", f"/api/zones/{zone}/versions/{int(args['version_id'])}/restore"
        )
    raise ValueError(f"неизвестный инструмент: {name}")


def _reply(msg_id, result=None, error=None) -> None:
    payload = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(msg: dict) -> None:
    method = msg.get("method")
    msg_id = msg.get("id")
    if method == "initialize":
        _reply(
            msg_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            },
        )
        return
    if method in ("notifications/initialized", "notifications/cancelled"):
        return
    if method == "ping":
        _reply(msg_id, {})
        return
    if method == "tools/list":
        _reply(msg_id, {"tools": _TOOLS})
        return
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            result = call_tool(name, args)
            _reply(
                msg_id,
                {
                    "content": [
                        {"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}
                    ],
                    "isError": False,
                },
            )
        except (ApiError, RuntimeError, ValueError, KeyError) as e:
            _reply(
                msg_id,
                {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True},
            )
        return
    if msg_id is not None:
        _reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            handle(msg)
        except Exception as e:  # noqa: BLE001 — сервер не должен падать
            if isinstance(msg, dict) and msg.get("id") is not None:
                _reply(msg["id"], error={"code": -32603, "message": f"{type(e).__name__}: {e}"})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
