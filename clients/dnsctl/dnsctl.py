#!/usr/bin/env python3
"""dnsctl — CLI для dnsadmin (записи зон, версии, сверка с живой зоной).

Только стандартная библиотека. Авторизация — scoped API-токен:
  export DNSADMIN_URL=https://dnsadmin.summer-site.ru
  export DNSADMIN_TOKEN=dnsa_...

Примеры:
  dnsctl zones
  dnsctl records example.com --type A
  dnsctl add example.com api A 10.0.0.5 --ttl 300 --dry-run
  dnsctl delete example.com <record_id>
  dnsctl live example.com
  dnsctl reconcile example.com --dry-run
  dnsctl versions example.com
  dnsctl restore example.com 42
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_URL = os.environ.get("DNSADMIN_URL", "http://dnsadmin.dns-knot.svc")
DEFAULT_TOKEN = os.environ.get("DNSADMIN_TOKEN", "")


class ApiError(Exception):
    def __init__(self, status: int, body: str) -> None:
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class Client:
    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout

    def request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None):
        query = ""
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                query = "?" + urllib.parse.urlencode(clean)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.url + path + query,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode()
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, e.read().decode(errors="replace")) from e
        except urllib.error.URLError as e:
            raise SystemExit(f"dnsctl: {self.url} недоступен: {e.reason}") from e
        return json.loads(raw) if raw else {}


def _print(obj, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
        return
    if isinstance(obj, dict) and "records" in obj:
        for r in obj["records"]:
            ttl = r.get("ttl")
            print(f"{r['id']}\t{r['name']}\t{r['rtype']}\t{r['value']}\t{ttl}")
        return
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dnsctl", description="Управление DNS-зонами dnsadmin")
    p.add_argument("--url", default=DEFAULT_URL, help="URL dnsadmin (env DNSADMIN_URL)")
    p.add_argument("--token", default=DEFAULT_TOKEN, help="API-токен (env DNSADMIN_TOKEN)")
    p.add_argument("--json", action="store_true", help="Печать JSON как есть")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("zones", help="Список зон")

    s = sub.add_parser("records", help="Записи зоны")
    s.add_argument("zone")
    s.add_argument("--name")
    s.add_argument("--type", dest="rtype")

    s = sub.add_parser("record", help="Одна запись по id")
    s.add_argument("zone")
    s.add_argument("rid")

    s = sub.add_parser("add", help="Добавить запись")
    s.add_argument("zone")
    s.add_argument("name")
    s.add_argument("rtype")
    s.add_argument("value")
    s.add_argument("--ttl", type=int)
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("update", help="Изменить запись по id")
    s.add_argument("zone")
    s.add_argument("rid")
    s.add_argument("--name")
    s.add_argument("--type", dest="rtype")
    s.add_argument("--value")
    s.add_argument("--ttl", type=int)
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("delete", help="Удалить запись по id")
    s.add_argument("zone")
    s.add_argument("rid")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("delete-where", help="Удалить записи по фильтру")
    s.add_argument("zone")
    s.add_argument("--name")
    s.add_argument("--type", dest="rtype")
    s.add_argument("--value")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("live", help="Живая зона с primary (AXFR) + drift")
    s.add_argument("zone")

    s = sub.add_parser("reconcile", help="Вернуть в ConfigMap записи, потерянные при рестарте")
    s.add_argument("zone")
    s.add_argument("--dry-run", action="store_true")

    s = sub.add_parser("versions", help="История версий зоны")
    s.add_argument("zone")
    s.add_argument("--limit", type=int, default=20)

    s = sub.add_parser("restore", help="Откатить зону к версии")
    s.add_argument("zone")
    s.add_argument("version_id", type=int)

    s = sub.add_parser("drift", help="Статус авто-бэкапа и версий")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.token:
        print("dnsctl: не задан токен (--token или DNSADMIN_TOKEN)", file=sys.stderr)
        return 2
    cli = Client(args.url, args.token)
    z = urllib.parse.quote(args.zone, safe="") if hasattr(args, "zone") else ""

    def call():
        if args.cmd == "zones":
            return cli.request("GET", "/api/zones")
        if args.cmd == "records":
            return cli.request(
                "GET", f"/api/zones/{z}/records", params={"name": args.name, "rtype": args.rtype}
            )
        if args.cmd == "record":
            return cli.request("GET", f"/api/zones/{z}/records/{args.rid}")
        if args.cmd == "add":
            return cli.request(
                "POST",
                f"/api/zones/{z}/records",
                params={"dry_run": "true"} if args.dry_run else None,
                body={"name": args.name, "rtype": args.rtype, "value": args.value, "ttl": args.ttl},
            )
        if args.cmd == "update":
            return cli.request(
                "PUT",
                f"/api/zones/{z}/records/{args.rid}",
                params={"dry_run": "true"} if args.dry_run else None,
                body={"name": args.name, "rtype": args.rtype, "value": args.value, "ttl": args.ttl},
            )
        if args.cmd == "delete":
            return cli.request(
                "DELETE",
                f"/api/zones/{z}/records/{args.rid}",
                params={"dry_run": "true"} if args.dry_run else None,
            )
        if args.cmd == "delete-where":
            return cli.request(
                "DELETE",
                f"/api/zones/{z}/records",
                params={
                    "name": args.name,
                    "rtype": args.rtype,
                    "value": args.value,
                    "dry_run": "true" if args.dry_run else None,
                },
            )
        if args.cmd == "live":
            return cli.request("GET", f"/api/zones/{z}/live")
        if args.cmd == "reconcile":
            return cli.request(
                "POST",
                f"/api/zones/{z}/reconcile",
                params={"dry_run": "true"} if args.dry_run else None,
            )
        if args.cmd == "versions":
            return cli.request("GET", f"/api/zones/{z}/versions", params={"limit": args.limit})
        if args.cmd == "restore":
            return cli.request("POST", f"/api/zones/{z}/versions/{args.version_id}/restore")
        if args.cmd == "drift":
            return cli.request("GET", "/api/backup/status")
        raise SystemExit(f"неизвестная команда {args.cmd}")

    try:
        _print(call(), args.json)
    except ApiError as e:
        print(f"dnsctl: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
