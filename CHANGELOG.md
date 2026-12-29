# Changelog

Формат: [семвер] — дата, затем список изменений. Новые записи добавляйте **вверх** файла.

## [0.6.0] — 2026-12-29

### Записи зон: CRUD API, авто-восстановление, инструменты для агентов

- **Record-level API** (`routers/records.py`): список/получение/добавление/
  изменение/удаление записей по устойчивому id
  (`sha256(owner|type|canonical rdata)[:16]`). Есть `dry_run` (рендер без
  применения) и массовое удаление по фильтру. `upsert-record` сохранён и
  реализован поверх нового слоя.
- **Логика записей** (`app/records.py`): парсинг zone-файла, валидация через
  dnspython, проверка CNAME-конфликтов, канонизация значений, TTL.
- **Сверка с живой зоной** (`app/live_zone.py`): AXFR с primary по TSIG из
  Secret `knot-axfr`, diff ConfigMap ↔ DNS, merge. `GET /api/zones/{zone}/live`,
  `POST /api/zones/{zone}/reconcile`.
- **Исправлен авто-бэкап**: поллер теперь читает не только ConfigMap, но и
  реальную зону; записывает версии `source='dns'` и автоматически вливает в
  ConfigMap записи, потерянные при рестарте Knot (`source='reconcile'`).
  Эфемерные `_acme-challenge.*` не вливаются; свежие правки через API
  защищены `RECONCILE_GUARD_SECONDS`. Reconcile идёт чаще бэкапа:
  `RECONCILE_INTERVAL` (600 с), цикл поллера — минимум из интервалов.
- **Scoped API-токены** (`app/auth.py`, `routers/tokens.py`): `read`/`write`,
  ограничение списком зон, отзыв/срок действия; в БД только `sha256`.
  Работают на всех `/api/*` эндпоинтах вместе с JWT.
- **Инструменты для агентов** (`clients/dnsctl/`): CLI `dnsctl` и MCP-сервер
  (stdio, 11 tools) без внешних зависимостей.
- **Документация**: `docs/records.md` (как создавать/удалять записи),
  `docs/agent-tools.md`, дополнения в `docs/api.md` и README.
- **Тесты**: +29 (записи, reconcile/live-зона, токены).

## [0.5.0] — 2026-12-04

### TSIG-ключи: управление из UI и область действия

- **Secret `knot-axfr` — единственный источник секретов.** В SQLite (`tsig_keys`)
  хранится только несекретная карточка: алгоритм, scope, описание, статус.
  `MASTER_ENCRYPTION_KEY` больше не нужен, секреты в БД не пишутся.
- **Страница «TSIG-ключи»** (`/tsig-keys`): список с назначением и зонами,
  создание с ACL, показ секрета по запросу, выбор зон, отзыв, удаление.
- **Область действия** = `zone[].acl` в knot.conf. `PUT /api/tsig-keys/{id}/zones`
  заменяет набор зон; отзыв сначала убирает ACL из зон.
- **Логика scope**: `axfr` → `transfer`, `dns_update` → `update`, `both` — оба.
  Несовместимая пара scope/action отклоняется (400). UI предупреждает про
  `update` без адресов.
- **Порядок применения**: новый фрагмент → `knotc conf-check` → ConfigMap +
  Secret → рестарт. Невалидный конфиг в кластер не попадает.
- **Совместимость**: `remote:` и прочие секции фрагмента теперь сохраняются
  (раньше терялись при пересборке), порядок секций сохраняется. Повторяющиеся
  верхнеуровневые секции knot.conf (`remote:`, `acl:`) склеиваются, а не падают.
- **Многоключевые ACL** (`key: [k1, k2]`) читаются и пишутся flow-стилем;
  отзыв одного ключа не ломает остальные.
- **DNS-серверы**: «Создать новый ключ» заменено выбором существующего из
  списка; автосоздание в БД отключено. Инструкции и конфиги берут секрет из
  Secret.
- **Docs**: `docs/tsig.md` — модель, ограничения, API.
- **Тесты**: 174 (новые — TSIG поверх Secret, область действия, сохранение
  `remote:`/порядка, общий ACL).

## [0.4.18] — 2026-12-04

### CI/CD (Woodpecker) и GitOps (Flux)

- **`.woodpecker/build.yml`** — kaniko-сборка `dnsadmin` и `dns-agent` при push
  в `main`; теги `sha-<7>` и `latest`, пуш через внутренний сервис Gitea.
- **`.woodpecker/deploy.yml`** — публикация `deploy/k8s/*` в GitOps-репозиторий
  `pelixm/fluxcd` (`apps/dns-knot-admin`) с подстановкой тега образа.
- **`.woodpecker/mirror.yml`** — ручное зеркалирование базовых образов
  (`node`, `knot`, `alpine`, `golang`, `python`, CI-инструменты) в свой реестр.
- **`.woodpecker/lint.yml`** — pytest и guard'ы на структуру манифестов/пайплайнов.
- **`scripts/ci/registry.sh`**, **`scripts/ci/docker-config.sh`** — определение
  реестра/тега и authfile для Kaniko.
- **`deploy/`** (новый каталог, больше не в .gitignore): `k8s/base` +
  `k8s/overlays/home` (Kustomize) и `flux/` (Flux Kustomization).
- **Dockerfile / agent/Dockerfile** — базовые образы через `ARG`
  (`NODE_IMAGE`, `KNOT_IMAGE`, `GO_IMAGE`, `ALPINE_IMAGE`), чтобы сборка могла
  не зависеть от docker.io.
- **`docs/ci-cd-flux.md`** — схема CI/CD, секреты Woodpecker, prerequisites
  Flux и переезд с ручного деплоя.
- **`db.startup_backup()`** — идемпотентен по `sha256` (не дублирует версии,
  оставшиеся с ручного деплоя) и не падает без `MASTER_ENCRYPTION_KEY`:
  зоны импортируются, TSIG пропускается до появления ключа.

### Исправления

- **`routers/tsig_keys.py`** — восстановлена схема `CreateBody` (была потеряна
  при выделении роутеров, из-за чего `POST /api/tsig-keys` отдавал 422) и
  сериализация `sqlite3.Row` в `GET /api/tsig-keys`.
- **`routers/zones.py`** — `DELETE` больше не маскирует `status` полем
  `status: ok` из ответа ConfigMap (было видно `ok` вместо `soft_deleted`).
- **`_apply_zone_update` / `PUT /api/zones/{zone}` / `upsert-record`** — ответ
  объявлен как `Dict[str, Any]`: `synced_secondaries` — список, и прежняя
  аннотация `Dict[str, str]` давала 500 (ResponseValidationError).
- **`tests/conftest.py`** — JWT_SECRET/MASTER_ENCRYPTION_KEY до импорта
  приложения; `test_zones` не требует kubeconfig (в CI падал).
- Тесты снова полностью зелёные (162).

### Авто-бэкап зон по таймеру (`dnsadmin`)

- **`backend/app/poller.py`** — фоновый поллер: читает `*.zone` из ConfigMap primary,
  сравнивает `sha256` с последней версией в `zone_versions` и при отличии создаёт
  снапшот (`source='poller'`). Дополнительно опрашивает SOA serial по UDP:
  «отставанием» считается только `dns_serial < cm_serial` (Knot с
  `serial-policy: increment` сам увеличивает serial — это норма).
- **Интервал**: `AUTO_BACKUP_INTERVAL` (сек, по умолчанию `3600`),
  вкл/выкл — `AUTO_BACKUP_ENABLED`, лимит версий — `ZONE_VERSIONS_LIMIT` (по умолчанию `100`).
- **`db.py`** — `list_versions()`, `get_version()`, `delete_version()`,
  `enforce_version_limit()`, `versions_stats()`; `create_version()` теперь
  применяет лимит и обновляет `zones.serial`.
- **API** (`backend/app/routers/backup.py`):
  `GET/POST /api/backup/status|run`, `GET /api/backup/export-all`,
  `GET /api/zones/{zone}/versions`, `GET .../versions/{id}`,
  `GET .../versions/{id}/export`, `DELETE .../versions/{id}`,
  `POST .../versions/{id}/restore`.
- **UI**: вкладка «История» в редакторе зоны (список версий, просмотр, восстановление,
  удаление) и карточка «Авто-бэкап зон» на главной странице (статус, ручной запуск,
  счётчики, SOA drift).
- **Манифесты**: `AUTO_BACKUP_*` и `ZONE_VERSIONS_LIMIT` в `k8s/80-dnsadmin-deployment.example.yaml`,
  шаблоне `80-dnsadmin-deployment.yaml`, `k8s_templates/answers/example.env`,
  `init-answers.sh` и `build.sh`.
- **Тесты**: `backend/tests/test_backup.py` (21 тест).

## [0.2.0] — 2026-04-19

### Редактор `knot.conf` (dnsadmin)

- **Новый экран «knot.conf»** (`/knot-conf`): три вкладки — **Форма** (поля по схеме), **YAML** (полный текст), **AXFR (Secret)** (фрагмент `key:` / `acl:` из Kubernetes Secret).
- **Навигация** между экранами «Зоны» и «knot.conf» в шапке обоих представлений.

### API (FastAPI)

- `GET /api/knot-conf` — текущий `knot.conf` из ConfigMap и версия JSON-схемы редактора.
- `GET /api/knot-conf/schema` — описание полей для UI: типы, `enum`, тексты подсказок (без внешних URL; тексты хранятся в `backend/app/knot_schema/schema.json`).
- `GET /api/knot-conf/model` — структурированная модель (секции `server`, `include`, список `zone`) для формы.
- `POST /api/knot-conf/render-model` — сборка YAML из JSON-модели **без** записи в кластер (предпросмотр и цепочка «форма → проверка»).
- `POST /api/knot-conf/validate` — разбор YAML и **`knotc conf-check`** во временном каталоге с подстановкой файлов зон из ConfigMap и фрагмента AXFR; опциональное тело **`axfr_override`** — проверка с переданным текстом Secret без сохранения.
- `PUT /api/knot-conf` — сохранение сырого `knot.conf`: валидация → запись в ConfigMap `knot-config` → перезапуск Deployment Knot (как для зон).
- `PUT /api/knot-conf/model` — применение модели формы к текущему конфигу (через `ruamel.yaml`, сохраняются прочие верхнеуровневые секции), затем та же валидация и запись.
- `GET /api/knot-conf/axfr` — чтение Secret (по умолчанию `knot-axfr`, ключ `axfr.conf`).
- `PUT /api/knot-conf/axfr` — запись Secret после YAML-парса фрагмента и успешного `knotc conf-check` с этим содержимым, затем перезапуск Knot.

### Бэкенд (модули и зависимости)

- **`ruamel.yaml`** — парсинг/сериализация `knot.conf` с меньшей потерей структуры, чем у грубого текстового редактирования.
- **`app/knot_schema/schema.json`** — схема MVP для полей формы (`server.listen`, `identity`, `nsid`, `automatic-acl`, `include`, поля зоны: `domain`, `file`, `master`, `notify`, `acl`, `dnssec-signing`).
- **`app/knot_editor_model.py`** — извлечение модели из дерева YAML и обратное наложение; пустые строки `domain` в форме не попадают в итоговый список зон.
- **`app/knot_validate.py`** — подготовка песочницы для `knotc`: переписывание путей `file:` и `include` на временные файлы, подстановка `*.zone` из ConfigMap.

### Контейнер (Docker)

- **Базовый образ** финальной стадии заменён на **`cznic/knot:3.4`** с установкой Python 3 и pip: в образе доступен **`knotc`** той же ветки, что и у сервера Knot в кластере, для согласованной проверки `conf-check`.

### Kubernetes / документация

- **RBAC** (`dnsadmin-rbac.yaml`): для ServiceAccount `dnsadmin` добавлены права на Secret **`knot-axfr`** (`get`, `patch`, `update`) — чтение и обновление AXFR-фрагмента из админки.
- **Документация в репозитории:** каталог **`k8s/`** в корне dnsadmin-ui (`k8s/README.md`) — ConfigMap / Secret / монтирование в pod, NOTIFY/AXFR между провайдерами, переменные `KNOT_AXFR_SECRET_NAME` / `KNOT_AXFR_SECRET_KEY`; вне репозитория короткая отсылка в `CONFIG_RUNBOOK.md` у стека `configs/dns-knot`.
- **Комментарий** в `knot-deployment.yaml` у volume Secret `knot-axfr` — отсылка на `k8s/README.md` в репозитории.

### Тесты

- **`tests/test_knot_editor.py`** — разбор модели, применение к YAML, `master`/`notify`/ACL, сохранение сторонних секций (например `log:`).

### Версионирование приложения

- Версия HTTP API (метаданные FastAPI) поднята до **2.1.0** (минор относительно 2.0.0).

---

## [0.1.1] — 2026-04-19

- **dnsadmin (UI + API):** вкладка редактора зоны «Форма» (SOA, NS, таблица записей) и вкладка «Текст»; синтаксис zone-файла проверяется через API (dnspython) перед сохранением и по кнопке «Проверить синтаксис».
- **dnsadmin:** эндпоинты `POST .../validate`, `.../parse-form`, `.../render-form`, `PUT .../form`; сохранение сырого текста зоны тоже валидируется перед записью в ConfigMap.
- **dnsadmin:** индикатор доступности Knot (`GET /api/dns-health`, UDP SOA); в Deployment добавлены переменные `KNOT_DNS_HOST`, `DNS_HEALTH_PROBE_ZONE`.
- **dnsadmin-ui backend:** исправлены отступы при добавлении зоны в `knot.conf` (`ensure_zone_in_knot_conf` — выравнивание блока `zone:`).
- **dnsadmin-ui backend:** `zone_editor.py` — разбор/сборка зоны, длинные TXT режутся на строки ≤255 символов для валидного BIND-текста.
- **Knot Deployment:** монтирование всех ключей зон из ConfigMap в `/zones` (убран ограниченный список `items`), чтобы зоны, добавленные через API, попадали в pod.
