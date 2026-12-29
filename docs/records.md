# Записи DNS: создание, изменение, удаление

Документ описывает, как в dnsadmin устроены записи зон, как их менять через
UI/API/CLI, что происходит под капотом (serial, рестарт Knot, версии) и как
восстановить запись, если она пропала.

- [Модель данных](#модель-данных)
- [Создать запись](#создать-запись)
- [Изменить запись](#изменить-запись)
- [Удалить запись](#удалить-запись)
- [Что происходит при применении](#что-происходит-при-применении)
- [Версии и откат](#версии-и-откат)
- [Живая зона, drift и авто-восстановление](#живая-зона-drift-и-авто-восстановление)
- [Ограничения и правила](#ограничения-и-правила)
- [Диагностика](#диагностика)

---

## Модель данных

```
ConfigMap knot-config (zone-файл)  ← единственное каноническое представление
        │  рендер/валидация
        ▼
   SQLite zone_records  ← индекс для UI (можно пересобрать из zone-файла)
        │
        ▼
   Pod Knot (/zones, подписанная зона)  → отвечает по DNS
```

Важно:

- **Источник истины — zone-файл в ConfigMap**. Любая правка пересобирает
  zone-файл целиком, валидирует его (dnspython) и применяет.
- **SQLite (`zone_records`) — зеркало** для вкладок UI и follower-зон; при
  расхождении его можно пересобрать (`POST /api/zones/{zone}/parse-form`).
- **Записи, добавленные мимо dnsadmin** (`nsupdate`, DDNS, `knotc zone-set`),
  попадают только в рантайм Knot: при следующем рестарте `/zones`
  пересоздаётся из ConfigMap, и такие записи **теряются**. Для этого есть
  авто-reconcile, см. ниже. Статические записи добавляйте только через
  dnsadmin.

## Создать запись

### UI

1. Открыть dnsadmin → **Зоны** → выбрать зону → вкладка редактора.
2. Добавить строку в таблицу записей: `name`, `type`, `value`, при
   необходимости `ttl` (пусто = TTL зоны).
3. Сохранить. UI делает один `PUT /api/zones/{zone}/form` со всеми записями.

### API

```bash
TOKEN=... # JWT из /api/auth/login или scoped API-токен агента
API=https://dnsadmin.summer-site.ru

curl -s -X POST "$API/api/zones/example.com/records" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"api","rtype":"A","value":"10.0.0.5","ttl":300}'
```

Ответ:

```json
{"status":"ok","version_id":"42","record":{
  "id":"0b1d…","name":"api","fqdn":"api.example.com.",
  "rtype":"A","ttl":300,"value":"10.0.0.5"}}
```

- `name` — относительное имя (`api`) или FQDN (`api.example.com.`), `@` — apex.
- Точный дубль (имя+тип+значение) → `{"status":"no_changes"}`, рестарта нет.
- Несколько значений одного типа — несколько записей (RRset), это нормально.
- Предпросмотр без применения: `?dry_run=true` → вернёт `content` (zone-файл).

### CLI / MCP

```bash
dnsctl add example.com api A 10.0.0.5 --ttl 300
dnsctl add example.com api A 10.0.0.5 --dry-run
```

MCP-инструмент — `dns_add_record` (см. [agent-tools](agent-tools.md)).

## Изменить запись

У записи есть устойчивый `id` = `sha256(owner|type|canonical rdata)[:16]`;
он не зависит от TTL и порядка строк, но меняется при смене значения.
Список с id: `GET /api/zones/{zone}/records`.

```bash
# значение
curl -X PUT "$API/api/zones/example.com/records/$ID" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"value":"10.0.0.6"}'

# TTL
curl -X PUT "$API/api/zones/example.com/records/$ID" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"ttl":60}'
```

Менять можно `name`, `rtype`, `value`, `ttl`. Смена значения меняет `id` —
это нормально, берите новый из ответа.

## Удалить запись

```bash
# по id
curl -X DELETE "$API/api/zones/example.com/records/$ID" \
  -H "Authorization: Bearer $TOKEN"

# по фильтру (нужен хотя бы один)
curl -X DELETE "$API/api/zones/example.com/records?rtype=AAAA&name=api" \
  -H "Authorization: Bearer $TOKEN"

# предпросмотр
curl -X DELETE "$API/api/zones/example.com/records/$ID?dry_run=true" \
  -H "Authorization: Bearer $TOKEN"
```

В UI — удалить строку в таблице и сохранить зону.

## Что происходит при применении

1. Текущий zone-файл парсится, RRset меняется.
2. Текст валидируется как зона (`dns.zone.from_text`).
3. SOA serial инкрементируется по политике `YYYYMMDDnn`.
4. ConfigMap `knot-config` патчится.
5. Deployment **primary Knot** (`knot`) перезапускается — DNS-ответы на
   несколько секунд могут не отдаваться (второй NS продолжает отвечать).
6. Secondary получают зону по AXFR/notify.
7. Создаётся версия в истории (`source='api'`), зеркало записей обновляется.

Рестарт — единственный минус такого подхода; для редких правок это
приемлемо, для массовых — одна операция на зону (bulk/form), а не N рестартов.

## Версии и откат

- Версия создаётся при каждом применении, поллером (раз в
  `AUTO_BACKUP_INTERVAL`, по умолчанию 3600 с) и reconcile-ом.
- История: `GET /api/zones/{zone}/versions?limit=100`,
  содержимое: `GET /api/zones/{zone}/versions/{id}`.
- Откат: `POST /api/zones/{zone}/versions/{id}/restore` — содержимое версии
  проливается в ConfigMap с рестартом Knot и новой версией `source='restore'`.
- CLI: `dnsctl versions example.com`, `dnsctl restore example.com 42`.
- Лимит хранения — 100 последних версий на зону (`ZONE_VERSIONS_LIMIT`).

## Живая зона, drift и авто-восстановление

`GET /api/zones/{zone}/live` делает AXFR с primary (TSIG-ключ из Secret
`knot-axfr`) и возвращает:

- `records` — что реально отдаётся;
- `drift.missing` — записи, которые есть в DNS, но отсутствуют в ConfigMap
  (классический случай «потерялось при рестарте»);
- `drift.extra` — записи из ConfigMap, которых нет в DNS.

**Авто-reconcile** (включён по умолчанию, `RECONCILE_FROM_DNS=true`):
поллер раз в час (тот же интервал) сверяет каждую зону и **вливает
`missing` обратно в ConfigMap** с bump serial. Так записи, добавленные мимо
dnsadmin, становятся durable в течение интервала поллера. Записи
`_acme-challenge.*` (эфемерные DNS-01) не вливаются.

- Защита от гонок: если зону меняли через API менее
  `RECONCILE_GUARD_SECONDS` (300 с) назад, reconcile её пропускает.
- Ручной запуск: `POST /api/zones/{zone}/reconcile` (`?dry_run=true`).
- Период — `RECONCILE_INTERVAL` (по умолчанию 600 с; цикл поллера идёт с
  минимальным из `RECONCILE_INTERVAL` и `AUTO_BACKUP_INTERVAL` периодом).
- Статус: `GET /api/backup/status` (`last_reconciled`, `last_reconcile_skipped`,
  `reconcile_interval`).
- Если AXFR недоступен, поллер пишет warning и не трогает зону; версии из
  ConfigMap продолжают сниматься.

## Ограничения и правила

- **Follower-зона** (`is_follower=true`) не редактируется напрямую: API
  вернёт `409`, меняйте master-зону.
- **CNAME** нельзя совмещать с другими типами у одного имени — `409`.
- Тип и значение проверяются dnspython: `A 999.1.1.1` → `400`.
- `NS`/`SOA` записи через record-API не меняются (это настройки зоны,
  вкладки SOA/NS и `knot.conf`).
- Удаление зоны — отдельный эндпоинт `DELETE /api/zones/{zone}` (soft/hard),
  не путать с удалением записи.
- TTL по умолчанию — TTL зоны (из SOA); `ttl` в записи переопределяет его.

## Диагностика

| Симптом | Что проверить |
|---|---|
| Запись пропала после рестарта | `GET /api/zones/{zone}/live` → `drift.missing`; `POST …/reconcile` |
| `502` на live/reconcile | Secret `knot-axfr`, доступность primary (37.230.115.233:53), ACL transfer |
| `409` про CNAME | у имени уже есть другой тип, удалите его |
| `409` про follower | правьте master-зону |
| `status: no_changes` | такая запись уже есть (точный дубль) |
| Запись не видна в DNS | дождитесь рестарта pod Knot, проверьте `dig @ns1…`, `kubectl -n dns-knot get pods` |
| Массовые правки | делайте через форму зоны/`dry_run`, чтобы был один рестарт |

Журнал: `kubectl -n dns-knot logs deploy/dnsadmin --since=1h`,
`kubectl -n dns-knot logs deploy/knot --since=1h`.
