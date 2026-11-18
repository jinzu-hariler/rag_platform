#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
COMPOSE="$ROOT/deploy/screen-compose.yaml"
VERSION=${1:-}

case "$VERSION" in
  v[0-9]*.[0-9]*) ;;
  *) printf 'Usage: %s vMAJOR.MINOR[.PATCH]\n' "$0" >&2; exit 2 ;;
esac
if ! printf '%s\n' "$VERSION" | grep -Eq '^v[0-9]+\.[0-9]+(\.[0-9]+)?$'; then
  printf 'Invalid release version: %s\n' "$VERSION" >&2
  exit 2
fi
if [ "$(git -C "$ROOT" branch --show-current)" != "main" ]; then
  printf 'Release images must be built from the main branch.\n' >&2
  exit 1
fi
if ! git -C "$ROOT" diff --quiet HEAD -- Dockerfile pyproject.toml src; then
  printf 'Commit or merge source changes before building a release image.\n' >&2
  exit 1
fi
if git -C "$ROOT" rev-parse -q --verify "refs/tags/$VERSION" >/dev/null; then
  printf 'Git tag already exists: %s\n' "$VERSION" >&2
  exit 1
fi
if [ ! -d "$ROOT/resources" ]; then
  printf 'The local resources directory is required to build the release image.\n' >&2
  exit 1
fi
if [ ! -f "$ROOT/.env" ]; then
  printf 'The local .env file is required to deploy Screen.\n' >&2
  exit 1
fi

IMAGE="rag-agent-screen:$VERSION"
docker build -t "$IMAGE" "$ROOT"
SCREEN_DEMO_IMAGE="$IMAGE" docker compose --env-file "$ROOT/.env" -f "$COMPOSE" -p rag-agent-screen \
  up -d --no-build --force-recreate screen-demo

healthy=false
for _attempt in $(seq 1 45); do
  if [ "$(docker inspect --format '{{.State.Health.Status}}' rag-agent-screen-demo 2>/dev/null || true)" = healthy ]; then
    healthy=true
    break
  fi
  sleep 2
done
if [ "$healthy" != true ] || ! curl -fsS --max-time 5 http://127.0.0.1:9663/api/health >/dev/null; then
  docker logs --tail 80 rag-agent-screen-demo >&2 || true
  printf 'Release container failed its health check. The previous image remains available for rollback.\n' >&2
  exit 1
fi

if grep -q '^SCREEN_DEMO_IMAGE=' "$ROOT/.env"; then
  sed -i "s|^SCREEN_DEMO_IMAGE=.*|SCREEN_DEMO_IMAGE=$IMAGE|" "$ROOT/.env"
else
  printf '\nSCREEN_DEMO_IMAGE=%s\n' "$IMAGE" >> "$ROOT/.env"
fi
git -C "$ROOT" tag -a "$VERSION" -m "Screen release $VERSION"
printf 'Deployed %s to http://127.0.0.1:9663\n' "$IMAGE"
