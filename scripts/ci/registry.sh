#!/bin/sh
# Единая точка определения реестра, владельца образов и тега для CI.
#
# Печатает shell-присваивания, использовать так:
#
#   eval "$(sh scripts/ci/registry.sh)"
#   echo "$IMAGE_PREFIX/dnsadmin:$TAG"      # откуда тянуть/что деплоить
#   echo "$PUSH_PREFIX/dnsadmin:$TAG"       # куда пушить сборкой
#
# Приоритет источников:
#   1. окружение (REGISTRY, IMAGE_OWNER, PUSH_REGISTRY, PUSH_INSECURE) — если
#      заданы на уровне сервера Woodpecker (WOODPECKER_ENVIRONMENT) или в шаге;
#   2. автоопределение по хосту CI:
#        ci.summer-site.ru  (дом)  -> git.summer-site.ru / pelixm
#        всё остальное      (работа, ci.dtel.ru) -> git.dtel.ru / dtel
#
# На доме образы живут во встроенном реестре Gitea (git.summer-site.ru/v2/),
# логин admin. Пуш идёт в PUSH_PREFIX — внутренний сервис Gitea по HTTP:
# у Traefik readTimeout 60s, и заливка слоёв крупнее ~100 МБ обрывается
# `504 Gateway Timeout`. Теги попадают в тот же пакет, кластер тянет по
# публичному IMAGE_PREFIX.
#
# В токене Gitea write:package включает чтение, поэтому тот же
# registry-push-key годится для pull шаговых образов (Settings -> Registries).
set -eu

registry=${REGISTRY:-}
owner=${IMAGE_OWNER:-}
push_registry=${PUSH_REGISTRY:-}
push_insecure=${PUSH_INSECURE:-}

case "${CI_PIPELINE_URL:-}${CI_REPO_REMOTE:-}" in
    *summer-site.ru*) home=1 ;;
    *) home= ;;
esac

if [ -z "$registry" ] || [ -z "$owner" ]; then
    if [ -n "$home" ]; then
        [ -n "$registry" ] || registry=git.summer-site.ru
        [ -n "$owner" ] || owner=pelixm
    else
        [ -n "$registry" ] || registry=git.dtel.ru
        [ -n "$owner" ] || owner=dtel
    fi
fi

if [ -z "$push_registry" ]; then
    if [ -n "$home" ]; then
        push_registry=gitea-http.gitea.svc.cluster.local:3000
    else
        push_registry=$registry
    fi
fi

if [ -z "$push_insecure" ]; then
    if [ "$push_registry" = "$registry" ]; then
        push_insecure=0
    else
        push_insecure=1
    fi
fi

if [ -n "${CI_COMMIT_TAG:-}" ]; then
    tag=$CI_COMMIT_TAG
else
    sha=${CI_COMMIT_SHA:-local}
    tag=sha-$(printf '%s' "$sha" | cut -c1-7)
fi

printf 'REGISTRY=%s\nIMAGE_OWNER=%s\nIMAGE_PREFIX=%s/%s\nPUSH_REGISTRY=%s\nPUSH_PREFIX=%s/%s\nPUSH_INSECURE=%s\nTAG=%s\n' \
    "$registry" "$owner" "$registry" "$owner" \
    "$push_registry" "$push_registry" "$owner" \
    "$push_insecure" "$tag"
