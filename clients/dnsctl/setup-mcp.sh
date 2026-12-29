#!/usr/bin/env bash
# Подключает MCP-сервер dnsadmin к OpenCode.
#
# Особая логика: если конфиг OpenCode управляется agent-console (есть
# ~/.config/opencode/.agent-console-state.json), сервер добавляется в настройки
# console и публикуется. Иначе — напрямую в opencode.jsonc через `opencode mcp add`.
#
#   ./setup-mcp.sh                    # спросит пароль администратора dnsadmin
#   ADMIN_PASSWORD=... ./setup-mcp.sh
#
# Переменные (необязательные):
#   DNSADMIN_URL         https://dnsadmin.summer-site.ru
#   TOKEN_NAME           opencode
#   TOKEN_SCOPE          write            (read — только чтение)
#   TOKEN_ZONES          *                (через запятую)
#   CONSOLE_URL          https://agent-console.summer-site.ru
#   CONSOLE_ADMIN_TOKEN  токен админа console (иначе берётся из Secret, если есть kubectl)
#   CONSOLE_REPO         /home/pelixm/configs/agent-console
#   OPENCODE_CONFIG      ~/.config/opencode/opencode.jsonc

set -euo pipefail

API="${DNSADMIN_URL:-https://dnsadmin.summer-site.ru}"
CONSOLE_URL="${CONSOLE_URL:-https://agent-console.summer-site.ru}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MCP_SCRIPT="${DNSADMIN_MCP_SCRIPT:-$SCRIPT_DIR/dnsadmin_mcp.py}"
CONFIG="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.jsonc}"
STATE="${CONFIG_DIR:-$HOME/.config/opencode}/.agent-console-state.json"
TOKEN_NAME="${TOKEN_NAME:-opencode}"
TOKEN_SCOPE="${TOKEN_SCOPE:-write}"
TOKEN_ZONES="${TOKEN_ZONES:-*}"
CONSOLE_REPO="${CONSOLE_REPO:-/home/pelixm/configs/agent-console}"

command -v python3 >/dev/null || { echo "Нужен python3" >&2; exit 1; }
[ -f "$MCP_SCRIPT" ] || { echo "Не найден $MCP_SCRIPT" >&2; exit 1; }

if [ -z "${ADMIN_PASSWORD:-}" ]; then
    printf "Пароль администратора dnsadmin (%s): " "$API"
    read -r -s ADMIN_PASSWORD
    echo
fi

echo "== 1/3 логин в $API и создание токена '$TOKEN_NAME'"
TOKEN=$(API="$API" ADMIN_PASSWORD="$ADMIN_PASSWORD" NAME="$TOKEN_NAME" SCOPE="$TOKEN_SCOPE" ZONES="$TOKEN_ZONES" python3 - <<'PY'
import json, os, urllib.request

api = os.environ["API"].rstrip("/")

def post(path, body, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(api + path, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)

try:
    jwt = post("/api/auth/login", {"username": "admin", "password": os.environ["ADMIN_PASSWORD"]})["access_token"]
    zones = [z.strip() for z in os.environ["ZONES"].split(",") if z.strip()] or ["*"]
    print(post("/api/tokens", {"name": os.environ["NAME"], "scope": os.environ["SCOPE"], "zones": zones}, jwt)["token"])
except Exception as e:
    raise SystemExit(f"не удалось создать токен: {e}")
PY
)

MCP_VALUE=$(MCP_SCRIPT="$MCP_SCRIPT" API="$API" TOKEN="$TOKEN" python3 - <<'PY'
import json, os
print(json.dumps({
    "type": "local",
    "command": ["python3", os.environ["MCP_SCRIPT"]],
    "protocol": "legacy",
    "environment": {
        "DNSADMIN_URL": os.environ["API"].rstrip("/"),
        "DNSADMIN_TOKEN": os.environ["TOKEN"],
    },
}))
PY
)

if [ -f "$STATE" ]; then
    echo "== 2/3 конфиг управляется agent-console — добавляю сервер в настройки console"
    if [ -z "${CONSOLE_ADMIN_TOKEN:-}" ] && command -v kubectl >/dev/null; then
        CONSOLE_ADMIN_TOKEN=$(kubectl -n agent-console get secret console-secrets \
            -o jsonpath='{.data.CONSOLE_ADMIN_TOKEN}' 2>/dev/null | base64 -d || true)
    fi
    [ -n "${CONSOLE_ADMIN_TOKEN:-}" ] || {
        echo "Нужен CONSOLE_ADMIN_TOKEN (Settings -> токен админа) или доступ kubectl к Secret console-secrets" >&2
        exit 1
    }
    CONSOLE_URL="$CONSOLE_URL" CONSOLE_ADMIN_TOKEN="$CONSOLE_ADMIN_TOKEN" \
    MCP_VALUE="$MCP_VALUE" STATE="$STATE" python3 - <<'PY'
import json, os, urllib.request

base = os.environ["CONSOLE_URL"].rstrip("/")
admin = os.environ["CONSOLE_ADMIN_TOKEN"]
value = json.loads(os.environ["MCP_VALUE"])
machine = json.load(open(os.environ["STATE"]))["machineId"]

def call(method, path, body=None):
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body if body is not None else {}).encode(),
        method=method,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + admin},
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)

# Машинный профиль: путь к MCP-серверу локальный, в base его класть нельзя —
# его унаследуют другие машины.
profile = call("POST", f"/api/v1/machines/{machine}/profile")["slug"]
call("PUT", f"/api/v1/settings/values/mcp.dnsadmin?profile={profile}", {"value": value})
res = call("POST", "/api/v1/settings/values/publish",
           {"profile": profile, "comment": "add dnsadmin MCP (records API)"})
rev = res["revision"]
print(f"профиль {profile}, опубликована rev {rev['rev']} ({rev['id']})")
PY

    echo "== 3/3 применяю конфиг на машине"
    if [ -x "$CONSOLE_REPO/node_modules/.bin/tsx" ]; then
        ( cd "$CONSOLE_REPO" && PATH="/home/pelixm/.local/node/bin:$PATH" \
          CONSOLE_URL="$CONSOLE_URL" ./node_modules/.bin/tsx packages/plugin/src/cli.ts pull )
    else
        echo "Не найден $CONSOLE_REPO/node_modules/.bin/tsx — конфиг применится при следующем запуске OpenCode"
    fi
else
    echo "== 2/3 конфиг не под управлением console — добавляю сервер в OpenCode"
    if command -v opencode >/dev/null; then
        opencode mcp add dnsadmin --global \
            --env "DNSADMIN_URL=$API" \
            --env "DNSADMIN_TOKEN=$TOKEN" \
            -- python3 "$MCP_SCRIPT"
    else
        echo "opencode не найден: добавьте сервер в $CONFIG вручную" >&2
        exit 1
    fi
    echo "== 3/3 проверка"
    sleep 2
    opencode mcp list || true
fi

chmod 600 "$CONFIG" 2>/dev/null || true
echo
echo "Готово. Проверка: opencode mcp list  (ожидается '✓ dnsadmin connected')"
