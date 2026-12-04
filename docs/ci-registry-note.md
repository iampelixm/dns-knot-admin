# k3s + Traefik: почему крупные образы не заливаются через внешний хост

Короткая заметка по CI этого репозитория.

## Проблема

На домашнем Woodpecker (`ci.summer-site.ru`) пуш образа в
`git.summer-site.ru/pelixm/...` через публичный хост рвётся на слоях крупнее
~100 МБ:

```
504 Gateway Timeout
```

Причина — `readTimeout: 60s` у Traefik, через который идёт заливка.

## Решение

CI пушит во внутренний сервис Gitea по HTTP, минуя Traefik:

```
PUSH_REGISTRY=gitea-http.gitea.svc.cluster.local:3000
```

Теги при этом попадают в тот же пакет, и кластер тянет образ по публичному
хосту:

```
IMAGE_PREFIX=git.summer-site.ru/pelixm
```

Разделение задаётся `scripts/ci/registry.sh`; канонический вариант — в
репозитории `dtel-teledom` (`scripts/ci/registry.sh`, `docs/specials/ci.md`).

## Сборка

Kaniko, без docker.sock и privileged:

```yaml
image: git.summer-site.ru/pelixm/kaniko-executor:v1.23.2-debug
```

Слои кешируются в `PUSH_PREFIX/cache-*`, чтобы пересборка была быстрой.

## Секреты

| Секрет | Scope | Назначение |
|--------|-------|------------|
| `registry-push-key` | `write:package` | пуш образов и pull шаговых |
| `cd-push-key` | `write:repository` | пуш манифестов в `pelixm/fluxcd` |

В Gitea `write:package` включает чтение — отдельный read-токен не нужен.
