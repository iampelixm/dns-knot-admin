# DNS через MCP: подробная справка

Практическое руководство для агентов (и людей): как управлять DNS-записями
через MCP-сервер `dnsadmin` — что вызывать, в каком порядке, что произойдёт и
как не сломать прод.

- [Как агент узнаёт, что нужно использовать MCP](#как-агент-узнаёт-что-нужно-использовать-mcp)
- [Модель данных и термины](#модель-данных-и-термины)
- [Инструменты](#инструменты)
- [Сценарии](#сценарии)
- [Правила безопасности](#правила-безопасности)
- [Ошибки](#ошибки)
- [Диагностика](#диагностика)

---

## Как агент узнаёт, что нужно использовать MCP

Три независимых механизма, они дополняют друг друга:

1. **Инструменты в каталоге.** Когда сервер подключён, OpenCode передаёт модели
   список инструментов `dns_*` с описаниями. Модель видит их и может вызвать.
   В Code Mode они лежат в `tools.dnsadmin.*`, при `codemode: false` — в общем
   списке как `dnsadmin_dns_*`.
2. **Instructions сервера.** На `initialize` сервер `dnsadmin` возвращает блок
   инструкций; OpenCode добавляет его в системный промпт (`<mcp_instructions>`).
   Там написано: DNS — только через `dns_*`, сначала `dry_run`, не использовать
   `nsupdate`/ConfigMap.
3. **Правило в `AGENTS.md`.** Документ `agent-docs/dns.md` (управляется
   agent-console) явно маршрутизирует задачи: «любые DNS-записи — через MCP
   `dnsadmin`». Он синхронизируется на все машины и виден агенту в каждом
   проекте.

Проверить, что сервер подключён:

```bash
opencode mcp list        # ✓ dnsadmin connected
```

В TUI — `/mcps`. Если сервер не подключён, инструкции и инструменты агенту
недоступны, и он не должен трогать DNS вручную.

## Модель данных и термины

| Термин | Значение |
|---|---|
| `zone` | имя зоны, например `summer-site.ru` |
| `name` | имя записи: `@` (apex), относительное (`api`) или FQDN (`api.summer-site.ru.`) |
| `rtype` | тип: `A`, `AAAA`, `CNAME`, `TXT`, `MX`, `SRV`, `CAA`… |
| `value` | значение: IP, имя, текст, `10 mail.example.com.` для MX |
| `ttl` | время жизни, сек; не указано — TTL зоны |
| `id` | устойчивый идентификатор записи: `sha256(owner|type|canonical rdata)[:16]` |

Что важно понимать:

- **Источник истины** — zone-файл в ConfigMap `knot-config`. Изменение
  пересобирает зону, валидирует её, поднимает SOA serial и **перезапускает
  primary Knot (~15–20 с)**.
- **Версии** — каждое применение, авто-бэкап и reconcile создают запись в
  истории; откат — из истории.
- **Follower-зоны** не редактируются напрямую (`409`), правьте master-зону.
- Записи, добавленные мимо dnsadmin (`nsupdate`, DDNS, правка файлов), не
  попадают в источник и **теряются при рестарте**. Их возвращает `dns_reconcile`.

## Инструменты

### `dns_list_zones`

Список зон. Параметров нет.

```json
{}
```

Возвращает `{ "zones": [{ "name": "...", "serial": 2026122902, ... }] }`.

### `dns_list_records`

Основной способ посмотреть DNS. Параметры:

| Параметр | Обязателен | Описание |
|---|---|---|
| `zone` | да | имя зоны |
| `name` | нет | фильтр по имени (relative или FQDN) |
| `rtype` | нет | фильтр по типу |

```json
{ "zone": "summer-site.ru", "rtype": "A" }
```

Ответ: `{ "zone": "...", "count": 87, "records": [{ "id": "...", "name": "@", "fqdn": "summer-site.ru.", "rtype": "A", "ttl": 300, "value": "80.87.198.162" }] }`.

### `dns_get_record`

Одна запись по `id` (из `dns_list_records`).

```json
{ "zone": "summer-site.ru", "id": "c8320c64a3f01dad" }
```

### `dns_add_record`

Добавить запись.

| Параметр | Обязателен | Описание |
|---|---|---|
| `zone` | да | зона |
| `name` | да | имя (`@` — apex) |
| `rtype` | да | тип |
| `value` | да | значение |
| `ttl` | нет | TTL, сек |
| `dry_run` | нет | `true` — только показать результат |

```json
{ "zone": "summer-site.ru", "name": "api", "rtype": "A", "value": "10.0.0.5", "ttl": 300, "dry_run": true }
```

- Точный дубль (name+type+value) → `{"status":"no_changes"}`, рестарта нет.
- Несколько значений одного типа — несколько записей (RRset), это норма.
- CNAME нельзя совмещать с другими типами у одного имени (`409`).

### `dns_update_record`

Изменить запись по `id`: `name`, `rtype`, `value`, `ttl`, `dry_run`.

```json
{ "zone": "summer-site.ru", "id": "bbaf…", "value": "10.0.0.6" }
```

Смена значения меняет `id` — новый придёт в ответе.

### `dns_delete_record`

Удалить запись по `id` (`dry_run` поддерживается).

```json
{ "zone": "summer-site.ru", "id": "bbaf…" }
```

### `dns_delete_records`

Массовое удаление по фильтру. Нужен хотя бы один фильтр: `name`, `rtype`, `value`.

```json
{ "zone": "summer-site.ru", "name": "old", "rtype": "A", "dry_run": true }
```

### `dns_live_zone`

Фактическая зона с primary (AXFR) и расхождения с источником:

- `records` — что реально отдаётся;
- `drift.missing` — есть в DNS, нет в ConfigMap (потеряно);
- `drift.extra` — есть в ConfigMap, нет в DNS.

```json
{ "zone": "summer-site.ru" }
```

### `dns_reconcile`

Вернуть в ConfigMap потерянные записи (`drift.missing`), кроме
`_acme-challenge.*`.

```json
{ "zone": "summer-site.ru", "dry_run": true }
```

### `dns_list_versions`

История версий зоны: `zone`, `limit` (по умолчанию 20).

### `dns_restore_version`

Откат к версии: `zone`, `version_id`. Это применение с рестартом Knot.

```json
{ "zone": "summer-site.ru", "version_id": 42 }
```

## Сценарии

### 1. «Покажи A-записи зоны»

```
dns_list_records({ zone: "summer-site.ru", rtype: "A" })
```

Показать таблицу `name → value → ttl → id`.

### 2. «Добавь api.summer-site.ru → 10.0.0.5»

```
dns_list_records({ zone: "summer-site.ru", name: "api" })      // проверить, что нет
dns_add_record({ ..., dry_run: true })                          // показать diff
dns_add_record({ ..., dry_run: false })                         // после подтверждения
```

Ответ с `status: ok` — запись применена; проверить: `dns_list_records`.

### 3. «Поставь TTL 60 у www»

```
dns_list_records({ zone, name: "www" })       // взять id
dns_update_record({ zone, id, ttl: 60, dry_run: true })
dns_update_record({ zone, id, ttl: 60 })
```

### 4. «Удали старую запись»

```
dns_list_records({ zone, name: "old" }) → id
dns_delete_record({ zone, id, dry_run: true })
dns_delete_record({ zone, id })
```

### 5. «Почисти все A-записи с именем old»

```
dns_delete_records({ zone, name: "old", rtype: "A", dry_run: true })
dns_delete_records({ zone, name: "old", rtype: "A" })
```

### 6. «Запись пропала после рестарта / не отдаётся»

```
dns_live_zone({ zone })                       // missing/extra
dns_reconcile({ zone, dry_run: true })        // что вернётся
dns_reconcile({ zone })                       // вернуть
```

### 7. «Откати зону»

```
dns_list_versions({ zone, limit: 10 })
dns_restore_version({ zone, version_id: 42 })
```

### 8. «Проверь, нет ли расхождений»

```
dns_live_zone({ zone })   // missing=0, extra=0 — всё сходится
```

## Правила безопасности

1. **Сначала смотреть, потом менять.** Перед изменением — `dns_list_records`.
2. **`dry_run` перед каждым изменением** и показать пользователю результат.
   Применять без `dry_run` только после подтверждения (или если пользователь
   прямо попросил применить).
3. **Бастить правки.** Каждое применение — рестарт primary Knot (~15–20 с).
   Несколько изменений — по возможности одной операцией.
4. **Не использовать** `nsupdate`/DDNS, правку ConfigMap `knot-config`,
   zone-файлов, `knot.conf` и `kubectl` для записей: это обходит историю и
   теряется при рестарте.
5. **Follower-зоны** — только через master-зону.
6. **Массовые операции и откат** — всегда `dry_run` + подтверждение.
7. Токен агента — scoped: `read` для просмотра, `write` только там, где нужно.

## Ошибки

| Код | Причина | Что делать |
|---|---|---|
| `401` | токен неверный/отозван/просрочен | проверить `DNSADMIN_TOKEN`, выпустить новый |
| `403` | `scope=read` или зона не входит в `zones` | выдать write-токен на нужные зоны |
| `400` | некорректное имя/значение (например, `A 999.1.1.1`) | исправить значение |
| `404` | нет зоны/записи с таким id | перечитать список |
| `409` | CNAME-конфликт или follower-зона | убрать конфликт / править master |
| `502` | AXFR/живая зона недоступна | проверить primary и Secret `knot-axfr` |

## Диагностика

```bash
opencode mcp list                      # сервер подключён?
opencode mcp list --print-logs         # если pending/ошибка старта
curl -s $API/api/zones/$ZONE/records -H "Authorization: Bearer $DNSADMIN_TOKEN"
```

- Инструменты в Code Mode: `tools.dnsadmin.dns_list_records(...)`.
- Если сервер не подключён — не пытайтесь править DNS вручную: сообщите
  пользователю, что MCP `dnsadmin` недоступен.
- Логи API: `kubectl -n dns-knot logs deploy/dnsadmin --since=1h`.

См. также: [records.md](records.md) — как устроены записи и версии,
[agent-tools.md](agent-tools.md) — токены, установка CLI/MCP.
