"""Установочный скрипт MCP-сервера dnsadmin (только для авторизованных)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse

from app import db as _db
from app.auth import require_user

router = APIRouter(prefix="/api/mcp", tags=["MCP"])

TOKEN_NAME = "mcp-install"


def _server_file() -> Path:
    candidates = [
        os.environ.get("DNSADMIN_MCP_SERVER_PATH", ""),
        "/app/mcp/dnsadmin_mcp.py",
        str(Path(__file__).resolve().parent.parent.parent / "clients/dnsctl/dnsadmin_mcp.py"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise HTTPException(status_code=500, detail="Файл MCP-сервера не найден в образе")


def _public_url(request: Request) -> str:
    url = os.environ.get("DNSADMIN_PUBLIC_URL", "").strip().rstrip("/")
    if url:
        return url
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if host:
        return f"{proto}://{host}"
    return str(request.base_url).rstrip("/")


def _token_for(principal: dict[str, Any]) -> str:
    raw = principal.get("raw_token")
    if principal.get("kind") == "token" and raw:
        return str(raw)
    # JWT: старые install-токены отзываем, чтобы не копились.
    _db.revoke_api_tokens_by_name(TOKEN_NAME)
    return _db.create_api_token(TOKEN_NAME, scope="write", zones=["*"])["token"]


@router.get("/server.py")
def mcp_server_file(
    _: dict[str, Any] = Depends(require_user),
) -> FileResponse:
    path = _server_file()
    return FileResponse(
        path,
        media_type="text/x-python",
        filename="dnsadmin_mcp.py",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/install.sh")
def mcp_install_script(
    request: Request,
    principal: dict[str, Any] = Depends(require_user),
) -> PlainTextResponse:
    """Скрипт установки MCP с токеном текущего пользователя.

    Без авторизации эндпоинт недоступен (401) — скрипт не отдаётся.
    """
    api = _public_url(request)
    token = _token_for(principal)
    script = f"""#!/usr/bin/env bash
# Установка MCP-сервера dnsadmin для OpenCode.
# Сгенерировано dnsadmin для авторизованного пользователя; токен персональный.
set -euo pipefail

API="{api}"
TOKEN="{token}"
DIR="${{XDG_DATA_HOME:-$HOME/.local/share}}/dnsadmin-mcp"
CONFIG="${{OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.jsonc}}"

command -v python3 >/dev/null || {{ echo "Нужен python3" >&2; exit 1; }}
mkdir -p "$DIR"
curl -fsSL "$API/api/mcp/server.py" -H "Authorization: Bearer $TOKEN" -o "$DIR/dnsadmin_mcp.py"
chmod 700 "$DIR/dnsadmin_mcp.py"

echo "MCP-сервер: $DIR/dnsadmin_mcp.py"

if [ -f "$HOME/.config/opencode/.agent-console-state.json" ]; then
  echo "OpenCode-конфиг управляется agent-console."
  echo "Добавьте сервер в настройках console (ключ mcp.dnsadmin):"
  echo "  command: [\\"python3\\", \\"$DIR/dnsadmin_mcp.py\\"]"
  echo "  environment: DNSADMIN_URL=$API, DNSADMIN_TOKEN=<токен из этого скрипта>"
  echo "Скрипт и токен готовы, но mcp add здесь не применяется."
  exit 0
fi

opencode mcp add dnsadmin --global \\
  --env "DNSADMIN_URL=$API" \\
  --env "DNSADMIN_TOKEN=$TOKEN" \\
  -- python3 "$DIR/dnsadmin_mcp.py"

chmod 600 "$CONFIG" 2>/dev/null || true
opencode mcp list || true
echo "Готово. Проверка: opencode mcp list  (ожидается '✓ dnsadmin connected')"
"""
    return PlainTextResponse(
        script,
        media_type="text/x-shellscript",
        headers={
            "Content-Disposition": 'attachment; filename="install-dnsadmin-mcp.sh"',
            "Cache-Control": "no-store",
        },
    )
