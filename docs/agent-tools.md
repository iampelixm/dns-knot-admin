# Инструменты для агентов: API-токены, dnsctl, MCP

Агенту не нужен пароль админа: выдайте **scoped API-токен** и работайте через
REST, CLI `dnsctl` или MCP-сервер. Все операции — те же, что в UI, и так же
сохраняются в ConfigMap/истории.

> Подробный справочник по инструментам, сценариям и ошибкам —
> **[mcp-usage.md](mcp-usage.md)**.

- [Токены](#токены)
- [CLI dnsctl](#cli-dnsctl)
- [MCP-сервер](#mcp-сервер)
- [Что умеют инструменты](#что-умеют-инструменты)
- [Безопасность](#безопасность)

---

## Токены

Токен — непрозрачная строка `dnsa_…`, в БД хранится только `sha256`.
Плейнтекст показывается **один раз** при создании.

Создание (только администратор, JWT из UI):

```bash
JWT=... # POST /api/auth/login
curl -s -X POST "$API/api/tokens" -H "Authorization: Bearer $JWT" \
  -H 'Content-Type: application/json' \
  -d '{"name":"opencode","scope":"write","zones":["summer-site.ru"]}'
```

Ответ содержит `token`, `id`, `scope`, `zones`. Дальше:

```bash
curl -s "$API/api/zones/summer-site.ru/records" \
  -H "Authorization: Bearer dnsa_..."
```

Права:

| scope | GET/HEAD | POST/PUT/DELETE |
|---|---|---|
| `read` | да | **403** |
| `write` | да | да (только `zones`) |

`zones: ["*"]` — все зоны. Иначе мутации разрешены только для перечисленных
зон; мутации вне зон (`knot.conf`, серверы, токены) запрещены.

Управление: `GET /api/tokens`, `POST /api/tokens/{id}/revoke`,
`DELETE /api/tokens/{id}`. Просмотр и выдача — только администратор.
Отозванный/просроченный токен → `401`.

## CLI dnsctl

`clients/dnsctl/dnsctl.py`, только стандартная библиотека Python 3.9+.

```bash
install -m 755 clients/dnsctl/dnsctl.py ~/.local/bin/dnsctl
export DNSADMIN_URL=https://dnsadmin.summer-site.ru
export DNSADMIN_TOKEN=dnsa_...
```

Дальше — обычный shell:

```bash
dnsctl zones
dnsctl records summer-site.ru --type A
dnsctl add summer-site.ru api A 10.0.0.5 --ttl 300 --dry-run
dnsctl add summer-site.ru api A 10.0.0.5 --ttl 300
dnsctl update summer-site.ru <id> --value 10.0.0.6
dnsctl delete summer-site.ru <id>
dnsctl delete-where summer-site.ru --name api --type A
dnsctl live summer-site.ru
dnsctl reconcile summer-site.ru --dry-run
dnsctl versions summer-site.ru
dnsctl restore summer-site.ru 42
dnsctl drift
```

`--json` — машинный вывод. Ненулевой код возврата при ошибке API.

## MCP-сервер

`clients/dnsctl/dnsadmin_mcp.py` — stdio JSON-RPC (MCP), без внешних
зависимостей. Конфигурация через окружение: `DNSADMIN_URL`,
`DNSADMIN_TOKEN`.

### Одна команда: `setup-mcp.sh` (рекомендуется)

```bash
clients/dnsctl/setup-mcp.sh        # спросит пароль администратора dnsadmin
```

Скрипт создаёт токен, подключает сервер и проверяет результат. Он учитывает
важную особенность: если конфиг OpenCode на машине управляется
**agent-console** (есть `~/.config/opencode/.agent-console-state.json`), тот
перезаписывает `opencode.jsonc` из своих настроек — правка файла руками
пропадёт. В этом случае скрипт публикует `mcp.dnsadmin` в настройках console
(профиль `base`) и применяет ревизию через `packages/plugin` — сервер
остаётся после следующих синхронизаций. Без console — обычный
`opencode mcp add`.

### Через CLI OpenCode (если нет agent-console)

```bash
export DNSADMIN_TOKEN=dnsa_...   # токен из /api/tokens
opencode mcp add dnsadmin --global \
  --env DNSADMIN_URL=https://dnsadmin.summer-site.ru \
  --env DNSADMIN_TOKEN=$DNSADMIN_TOKEN \
  -- python3 /home/pelixm/configs/dns-knot-admin/clients/dnsctl/dnsadmin_mcp.py
```

`--env` принимает только `key=value` (голый `--env NAME` — ошибка), и CLI
пишет значение **буквально в конфиг**. Файл конфига может быть читаем группой,
поэтому после добавления замените секрет на подстановку из окружения:

```jsonc
"environment": {
  "DNSADMIN_URL": "https://dnsadmin.summer-site.ru",
  "DNSADMIN_TOKEN": "{env:DNSADMIN_TOKEN}"
}
```

Проверка:

```bash
opencode mcp list
# ✓ agent-console  connected
# ✓ dnsadmin       connected
```

В TUI — `/mcps` (там же connect/disconnect). Конфиг применяется на лету,
перезапускать OpenCode не нужно.

### Вручную (V2: `mcp.servers`)

`~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "dnsadmin": {
        "type": "local",
        "command": ["python3", "/home/pelixm/configs/dns-knot-admin/clients/dnsctl/dnsadmin_mcp.py"],
        "protocol": "legacy",
        "environment": {
          "DNSADMIN_URL": "https://dnsadmin.summer-site.ru",
          "DNSADMIN_TOKEN": "{env:DNSADMIN_TOKEN}"
        }
      }
    }
  }
}
```

Важно для V2:

- серверы живут в `mcp.servers`, имя сервера — ключ внутри `servers`;
- `"enabled": true` больше нет: чтобы не подключать, ставьте `"disabled": true`;
- `"protocol": "legacy"` — наш сервер говорит классический `initialize`;
  без этого OpenCode сначала пробует ревизию 2026-07-28 (лишний процесс и
  задержка на старте);
- секрет — только через `{env:NAME}`, не инлайном;
- конфиг применяется на лету, перезапуск не нужен; проверить — `/mcps`
  (должно быть `✓ dnsadmin connected`) или `opencode mcp list`.

Инструменты в Code Mode: `tools.dnsadmin.dns_list_records(...)`,
`tools.dnsadmin.dns_add_record(...)` и т.д. (имена `<server>_<tool>` при
`codemode: false`).

### Проверка без OpenCode

```bash
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | DNSADMIN_TOKEN=dnsa_... python3 clients/dnsctl/dnsadmin_mcp.py
```

Должен вернуть `protocolVersion` и список из 11 инструментов.

Для Claude Desktop — тот же блок в `mcpServers` (поля `command`/`args`/`env`).

## Что умеют инструменты

| MCP tool | CLI | Назначение |
|---|---|---|
| `dns_list_zones` | `zones` | список зон |
| `dns_list_records` | `records` | записи с id |
| `dns_get_record` | `record` | одна запись |
| `dns_add_record` | `add` | добавить (идемпотентно) |
| `dns_update_record` | `update` | изменить по id |
| `dns_delete_record` | `delete` | удалить по id |
| `dns_delete_records` | `delete-where` | удалить по фильтру |
| `dns_live_zone` | `live` | фактическая зона + drift |
| `dns_reconcile` | `reconcile` | вернуть потерянные записи |
| `dns_list_versions` | `versions` | история |
| `dns_restore_version` | `restore` | откат |

## Безопасность

- Не давайте агенту пароль админа и JWT: JWT живёт 24 ч и даёт полный доступ,
  токен можно ограничить зоной и отозвать.
- Для чтения выдавайте `read`; `write` — только если агент действительно
  правит DNS.
- Токен — в менеджер секретов/переменную окружения, не в git и не в конфиг
  репозитория.
- Каждое применение зоны перезапускает primary Knot (~15–20 с) — для агента
  это дорогая операция, лучше батчить (`dry_run` → один apply).
- Все изменения видны в истории версий (`source` + `created_at`) и в логах
  dnsadmin.
