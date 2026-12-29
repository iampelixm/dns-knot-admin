# dnsadmin (источники UI + backend)

Один контейнер: статика Vue + FastAPI (uvicorn).

- **Фронт:** Vue 3 + Vite + Element Plus (`src/`), в образе — `/app/static`.
- **Бэкенд:** FastAPI (`backend/app/`), Kubernetes API (ConfigMap `knot-config`, перезапуск Deployment Knot).
- **Авторизация:** `POST /api/auth/login` → JWT (Bearer), секрет **`JWT_SECRET`** в Secret `dnsadmin-auth`.

В контейнере один процесс **uvicorn** отдаёт SPA, `/api/*` и `/health`.

## Документация

| Тема | Документ |
|---|---|
| Записи DNS: создание, изменение, удаление, версии, reconcile | **[docs/records.md](docs/records.md)** |
| MCP для агентов: как пользоваться, когда вызывать, ошибки | **[docs/mcp-usage.md](docs/mcp-usage.md)** |
| Агенты: API-токены, CLI `dnsctl`, MCP-сервер | **[docs/agent-tools.md](docs/agent-tools.md)** |
| REST API | **[docs/api.md](docs/api.md)** (Swagger: `/docs`) |
| TSIG-ключи и область действия | **[docs/tsig.md](docs/tsig.md)** |
| CI/CD и GitOps | **[docs/ci-cd-flux.md](docs/ci-cd-flux.md)** |
| Архитектура и этапы | [PLAN.md](PLAN.md) |

Коротко про записи:

```bash
# JWT админа или scoped-токен агента
curl -s $API/api/zones/example.com/records -H "Authorization: Bearer $TOKEN"
curl -s -X POST $API/api/zones/example.com/records \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"name":"api","rtype":"A","value":"10.0.0.5","ttl":300}'
```

## Разработка (только фронт, hot reload)

```bash
docker compose up
```

Откройте в браузере порт, который выдал Vite (часто `5173`). Прокси к API настраивается в `vite.config` под ваш локальный бэкенд.

Параллельно API локально:

```bash
cd dnsadmin-ui && npm run build && cd backend && pip install -r requirements.txt
export JWT_SECRET="$(openssl rand -hex 32)" ADMIN_USERNAME=admin ADMIN_PASSWORD=<пароль>
export STATIC_DIR="$(cd .. && pwd)/dist"
uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

Без собранного `dist` и без `STATIC_DIR` поднимется только REST.

## Сборка и публикация образа

Управляется CI (Woodpecker) → Flux, подробности в **[docs/ci-cd-flux.md](docs/ci-cd-flux.md)**.
Коротко: push в `main` собирает `dnsadmin` и `dns-agent` (kaniko) и публикует
тег в GitOps-репозиторий `pelixm/fluxcd`; Flux применяет `apps/dns-knot-admin`.

Ручная сборка (без CI):

```bash
docker build -t "${REGISTRY}/dnsadmin:$(node -p "require('./package.json').version")" .
docker build -t "${REGISTRY}/dns-agent:$(node -p "require('./package.json').version")" -f agent/Dockerfile agent
docker push ...
```

Интерактивный вариант — `scripts/build.sh` + `scripts/push.sh` (создают
`build.local.conf`, в git не попадает).

`imagePullSecrets` задаётся в манифесте Deployment (см. `k8s/80-dnsadmin-deployment.example.yaml` и `k8s/registry-pull-secret.howto.yaml`).

## Миграция со схемы «отдельно API и UI»

```bash
kubectl delete deploy dnsadmin-api dnsadmin-ui svc dnsadmin-api svc dnsadmin-ui -n dns-knot --ignore-not-found
kubectl delete cm dnsadmin-app -n dns-knot --ignore-not-found
kubectl apply -f dnsadmin-secret.yaml
kubectl apply -k ..
```

Далее соберите и запушьте образ dnsadmin и примените манифесты.
