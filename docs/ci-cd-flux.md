# CI/CD и GitOps для dns-knot-admin

## Схема

```
git push (main) ──▶ Woodpecker (ci.summer-site.ru)
                      ├─ build.yml   : kaniko собирает dnsadmin + dns-agent,
                      │                пушит в git.summer-site.ru/pelixm/*
                      └─ deploy.yml  : копирует deploy/k8s/* в pelixm/fluxcd
                                       (apps/dns-knot-admin) и ставит тег sha-XXXXXXX
                                              │
                                              ▼
                                     Flux (ns flux-system)
                                       Kustomization dns-knot-admin
                                       path: apps/dns-knot-admin/overlays/home
                                              │
                                              ▼
                                     ns dns-knot: Deployment dnsadmin
```

Flux управляет **только dnsadmin**: Deployment, Service, Ingress, Certificate,
ServiceAccount и RBAC. Knot (primary/secondary), `dns-agent`, ConfigMap'ы зон и
Secret'ы остаются вне Flux — их меняет сам dnsadmin через Kubernetes API.

## Пайплайны (`.woodpecker/`)

| Файл | Когда | Что делает |
|------|-------|-----------|
| `build.yml` | push в `main` | kaniko: `dnsadmin` и `dns-agent`, теги `sha-<7>` + `latest` |
| `deploy.yml` | push в `main`, после build | публикует манифесты и тег в `pelixm/fluxcd` |
| `mirror.yml` | вручную | заносит базовые образы в свой реестр (docker.io не нужен) |
| `lint.yml` | push / PR | pytest (кроме известных падающих файлов), guard'ы |

Сборка не требует docker.sock и privileged: kaniko. Пуш идёт во внутренний
сервис Gitea (`PUSH_PREFIX`), кластер тянет по публичному адресу
(`IMAGE_PREFIX`) — у Traefik readTimeout 60 s, крупные слои через него рвутся.

### Секреты репозитория в Woodpecker

| Секрет | Scope | Назначение |
|--------|-------|------------|
| `registry-push-key` | `write:package` | пуш образов и pull шаговых (write включает read) |
| `cd-push-key` | `write:repository` | пуш манифестов в `pelixm/fluxcd` |

Создать: Gitea → Settings → Applications → Generate New Token.

> Woodpecker проверяет секреты **до** запуска шага. Если удалить
> `cd-push-key`, пайплайн `deploy` перестанет запускаться — его нужно отключить
> целиком, а не полагаться на graceful-skip.

Шаговые образы (`kaniko-executor`, `skopeo`, `ci-tools`, `python`,
`alpine`) должны быть в `git.summer-site.ru/pelixm/*`: подтяните их
`mirror.yml`.

## Flux (репозиторий `pelixm/fluxcd`)

Добавлено:

```
apps/dns-knot-admin/
├── base/                 # kustomize: Deployment, Service, Ingress, RBAC
├── overlays/home/        # домен/TLS, нода master, тег образа (# ci-tag)
├── flux-kustomization.yaml
└── kustomization.yaml
apps/kustomization.yaml   # + dns-knot-admin
```

Применить:

```bash
git -C ~/configs/fluxcd add apps && git -C ~/configs/fluxcd commit -m "add dns-knot-admin" && git -C ~/configs/fluxcd push
flux reconcile kustomization apps --with-source
flux get kustomizations
```

### Prerequisites (создать вручную, в git не хранятся)

```bash
# JWT/пароль админки + ключ шифрования TSIG в SQLite
kubectl -n dns-knot create secret generic dnsadmin-auth \
  --from-literal=JWT_SECRET="$(openssl rand -hex 32)" \
  --from-literal=ADMIN_USERNAME=admin \
  --from-literal=ADMIN_PASSWORD='<пароль>' \
  --from-literal=MASTER_ENCRYPTION_KEY="$(openssl rand -base64 32)" \
  --dry-run=client -o yaml | kubectl apply -f -

# pull-секрет к git.summer-site.ru/pelixm
kubectl -n dns-knot create secret docker-registry registry-summersite \
  --docker-server=git.summer-site.ru \
  --docker-username=<user> --docker-password=<token>

# TLS для webhook на 8443 (cert-manager или свой)
kubectl -n dns-knot create secret tls dnsadmin-webhook-tls \
  --cert=tls.crt --key=tls.key
```

`namespace dns-knot` создаётся вне Flux (в нём живут Knot и зоны) — Flux не
должен владеть им и не сможет удалить его prune'ом.

### Переезд с ручного деплоя

Манифесты в `deploy/k8s` повторяют живой Deployment dnsadmin: тот же
`hostPath /var/lib/rancher/k3s/storage/dnsadmin` (SQLite), тот же `nodeName`
master, те же env и Secret'ы. При первом reconcile Flux обновит Deployment
(появится `MASTER_ENCRYPTION_KEY` и `AUTO_BACKUP_*`, смонтируется `/data`).
Существующая `dnsadmin.db` сохранится: путь hostPath не менялся.

`startup_backup()` идемпотентен по `sha256`: если БД уже содержит версии
(например, с ручного деплоя), дубликаты не создаются.

## Локальная сборка

```bash
# dnsadmin (нужен Docker)
docker build -t dnsadmin:test .

# dns-agent
docker build -t dns-agent:test -f agent/Dockerfile agent

# образы баз из своего реестра
docker build \
  --build-arg NODE_IMAGE=git.summer-site.ru/pelixm/node:22-alpine \
  --build-arg KNOT_IMAGE=git.summer-site.ru/pelixm/knot:3.4 \
  -t dnsadmin:test .
```

Старые интерактивные скрипты `scripts/build.sh` / `scripts/push.sh` остаются
для сборки без CI.
