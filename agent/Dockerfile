# syntax=docker/dockerfile:1
#
# Образы баз берутся из аргументов, чтобы CI мог тянуть их из своего реестра
# (см. .woodpecker/mirror.yml) и не зависеть от docker.io.
ARG GO_IMAGE=golang:1.22-alpine
ARG ALPINE_IMAGE=alpine:3.20

FROM ${GO_IMAGE} AS builder
WORKDIR /build
COPY go.mod main.go ./
RUN CGO_ENABLED=0 go build -ldflags "-s -w" -o dns-agent .

FROM ${ALPINE_IMAGE}
RUN apk add --no-cache \
    knot \
    pdns-tools \
    bind-tools \
    ca-certificates

COPY --from=builder /build/dns-agent /usr/local/bin/dns-agent
EXPOSE 8080
CMD ["dns-agent"]
