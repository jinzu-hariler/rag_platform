#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
COMPOSE="$ROOT/deploy/screen-compose.yaml"

docker compose --env-file "$ROOT/.env" -f "$COMPOSE" -p rag-agent-screen up -d screen-test
printf 'Development Screen is available at http://127.0.0.1:8663\n'
