#!/bin/sh
# Готовит docker config.json (authfile) из токена реестра Gitea.
#
#   sh scripts/ci/docker-config.sh [путь]
#
# Токен берётся из переменной окружения шага REGISTRY_PUSH_TOKEN — это секрет
# Woodpecker `registry-push-key` (Gitea-токен write:package). В Gitea
# write:package включает чтение, поэтому отдельный read-токен не нужен.
#
# В токене может лежать:
#   * готовый docker config.json (начинается с '{') — используется как есть;
#   * токен Gitea — тогда собирается auth для обоих адресов реестра:
#     ${REGISTRY} (публичный, через Traefik) и ${PUSH_REGISTRY} (внутренний
#     сервис Gitea, куда пушит CI — см. registry.sh). Пользователь —
#     ${REGISTRY_USER:-admin}.
#
# Путь по умолчанию — /kaniko/.docker/config.json (kaniko); для skopeo
# передают свой путь (--authfile).
set -eu

out=${1:-/kaniko/.docker/config.json}
key=${REGISTRY_PUSH_TOKEN:-}

if [ -z "$key" ]; then
    echo "нет токена: задайте секрет registry-push-key (write:package)" >&2
    exit 1
fi

eval "$(sh "$(dirname "$0")/registry.sh")"
mkdir -p "$(dirname "$out")"
chmod 700 "$(dirname "$out")" 2>/dev/null || true

case $key in
    \{*)
        printf '%s' "$key" > "$out"
        ;;
    *)
        user=${REGISTRY_USER:-admin}
        auth=$(printf '%s:%s' "$user" "$key" | base64 | tr -d '\n')
        entry="{\"auth\":\"$auth\",\"username\":\"$user\"}"
        if [ "$PUSH_REGISTRY" = "$REGISTRY" ]; then
            hosts="\"$REGISTRY\":$entry"
        else
            hosts="\"$REGISTRY\":$entry,\"$PUSH_REGISTRY\":$entry"
        fi
        printf '{"auths":{%s}}' "$hosts" > "$out"
        ;;
esac

chmod 600 "$out"
echo "authfile: $out (registry ${REGISTRY}, push ${PUSH_REGISTRY}, user ${REGISTRY_USER:-admin})"
