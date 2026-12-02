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
if [ -n "$(git -C "$ROOT" status --porcelain --untracked-files=all -- .dockerignore Dockerfile pyproject.toml src resources)" ]; then
  printf 'Commit all Docker build inputs before building a release image.\n' >&2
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
RELEASE_COMMIT=$(git -C "$ROOT" rev-parse HEAD)
PREVIOUS_IMAGE=$(docker inspect --format '{{.Config.Image}}' rag-agent-screen-demo 2>/dev/null || true)
PROXY=${SCREEN_BUILD_PROXY:-http://127.0.0.1:10808}

docker build --network host \
  --build-arg "HTTP_PROXY=$PROXY" --build-arg "HTTPS_PROXY=$PROXY" \
  --label "org.opencontainers.image.version=$VERSION" \
  --label "org.opencontainers.image.revision=$RELEASE_COMMIT" \
  -t "$IMAGE" "$ROOT"

wait_for_health() {
  _attempt=0
  while [ "$_attempt" -lt 45 ]; do
    if [ "$(docker inspect --format '{{.State.Health.Status}}' rag-agent-screen-demo 2>/dev/null || true)" = healthy \
      && curl -fsS --max-time 5 http://127.0.0.1:9663/api/health >/dev/null; then
      return 0
    fi
    _attempt=$((_attempt + 1))
    sleep 2
  done
  return 1
}

rollback() {
  if [ -z "$PREVIOUS_IMAGE" ]; then
    printf 'No previous container image was found; the failed release remains for inspection.\n' >&2
    return
  fi
  printf 'Restoring previous release %s.\n' "$PREVIOUS_IMAGE" >&2
  if SCREEN_DEMO_IMAGE="$PREVIOUS_IMAGE" docker compose --env-file "$ROOT/.env" -f "$COMPOSE" -p rag-agent-screen \
    up -d --no-build --force-recreate screen-demo && wait_for_health; then
    printf 'Previous release is healthy again.\n' >&2
  else
    docker logs --tail 80 rag-agent-screen-demo >&2 || true
    printf 'Automatic rollback did not pass its health check.\n' >&2
  fi
}

if ! SCREEN_DEMO_IMAGE="$IMAGE" docker compose --env-file "$ROOT/.env" -f "$COMPOSE" -p rag-agent-screen \
  up -d --no-build --force-recreate screen-demo; then
  rollback
  exit 1
fi

if ! wait_for_health; then
  docker logs --tail 80 rag-agent-screen-demo >&2 || true
  printf 'Release container failed its health check.\n' >&2
  rollback
  exit 1
fi

git -C "$ROOT" tag -a "$VERSION" "$RELEASE_COMMIT" -m "Screen release $VERSION"
if grep -q '^SCREEN_DEMO_IMAGE=' "$ROOT/.env"; then
  sed -i "s|^SCREEN_DEMO_IMAGE=.*|SCREEN_DEMO_IMAGE=$IMAGE|" "$ROOT/.env"
else
  printf '\nSCREEN_DEMO_IMAGE=%s\n' "$IMAGE" >> "$ROOT/.env"
fi
printf 'Deployed %s from %s to http://127.0.0.1:9663\n' "$IMAGE" "$RELEASE_COMMIT"
