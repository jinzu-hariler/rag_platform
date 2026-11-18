#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
COMPOSE="$ROOT/deploy/screen-compose.yaml"
PROXY=${SCREEN_BUILD_PROXY:-http://127.0.0.1:10808}

docker compose --env-file "$ROOT/.env" -f "$COMPOSE" -p rag-agent-screen \
  build --build-arg "HTTP_PROXY=$PROXY" --build-arg "HTTPS_PROXY=$PROXY" screen-test
docker compose --env-file "$ROOT/.env" -f "$COMPOSE" -p rag-agent-screen \
  up -d --no-build screen-test
printf 'Development Screen image rebuilt; service is available at http://127.0.0.1:8663\n'
