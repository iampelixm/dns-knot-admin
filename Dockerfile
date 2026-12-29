# syntax=docker/dockerfile:1
# База cznic/knot — тот же knotc, что в кластере (conf-check).
#
# Образы баз берутся из аргументов, чтобы CI мог тянуть их из своего реестра
# (см. .woodpecker/mirror.yml) и не зависеть от docker.io. По умолчанию —
# публичные адреса, так что локальная сборка работает без изменений.
ARG NODE_IMAGE=node:22-alpine
ARG KNOT_IMAGE=cznic/knot:3.4

FROM ${NODE_IMAGE} AS frontend
WORKDIR /frontend

COPY package.json package-lock.json* ./
RUN if [ -f package-lock.json ]; then npm ci --no-audit; else npm install --no-audit; fi

COPY . .
RUN npm run build

FROM ${KNOT_IMAGE}
WORKDIR /app/backend

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    STATIC_DIR=/app/static \
    DNSADMIN_DB_PATH=/data/dnsadmin.db

RUN mkdir -p /data

COPY backend/requirements.txt .
RUN pip3 install --break-system-packages --no-cache-dir -r requirements.txt

COPY backend/run.py .
COPY backend/app ./app
# MCP-сервер отдаётся авторизованным через /api/mcp/server.py
COPY clients/dnsctl/dnsadmin_mcp.py /app/mcp/dnsadmin_mcp.py
COPY --from=frontend /frontend/dist /app/static

EXPOSE 8080 8443

WORKDIR /app/backend
CMD ["python3", "run.py"]
