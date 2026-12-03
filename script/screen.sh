#!/usr/bin/env bash
set -euo pipefail

SCRIPT_PATH="$(realpath "$0")"
SCRIPT_DIR="$(dirname "$SCRIPT_PATH")"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"
ENV_FILE="${RAG_ENV_FILE:-$REPO_ROOT/.env}"
SESSION="${SCREEN_SESSION_NAME:-rag-agent-screen}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # The service environment file is maintained by the project operator.
  source "$ENV_FILE"
  set +a
fi

ROOT="${RAG_SOURCE_ROOT:-${XDG_DATA_HOME:-$HOME/.local/share}/DocFlow/imports}"
PORT="${SCREEN_PORT:-9663}"
PYTHON_BIN="${SCREEN_PYTHON:-python3}"

has_session() {
  screen -ls 2>/dev/null | grep -Fq ".$SESSION"
}

health_ok() {
  curl -fsS --max-time 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1
}

serve() {
  local port="$1"
  local root="$2"
  cd "$REPO_ROOT"
  exec env "PYTHONPATH=$REPO_ROOT/src${PYTHONPATH:+:$PYTHONPATH}" \
    "$PYTHON_BIN" -m web.screen \
    --root "$root" --port "$port" --env-file "$ENV_FILE"
}

start_service() {
  if has_session; then
    if health_ok; then
      printf 'Screen 服务已运行：会话 %s，端口 %s\n' "$SESSION" "$PORT"
      return 0
    fi
    printf 'Screen 会话 %s 已存在，但健康检查未通过。请先查看 logs 或执行 restart。\n' "$SESSION" >&2
    return 1
  fi
  if health_ok; then
    printf '端口 %s 已被其他进程占用，未启动 Screen 服务。\n' "$PORT" >&2
    return 1
  fi
  screen -dmS "$SESSION" "$SCRIPT_PATH" _serve "$PORT" "$ROOT"
  for _ in {1..30}; do
    if health_ok; then
      printf 'Screen 服务已启动：会话 %s，端口 %s\n' "$SESSION" "$PORT"
      return 0
    fi
    if ! has_session; then
      printf 'Screen 服务启动失败，请检查 .env、Python 依赖和端口 %s。\n' "$PORT" >&2
      return 1
    fi
    sleep 0.5
  done
  printf 'Screen 会话已启动，但端口 %s 未通过健康检查。\n' "$PORT" >&2
  return 1
}

stop_service() {
  if ! has_session; then
    printf 'Screen 服务当前未运行。\n'
    return 0
  fi
  screen -S "$SESSION" -X quit
  for _ in {1..20}; do
    if ! has_session; then
      printf 'Screen 服务已停止：会话 %s。\n' "$SESSION"
      return 0
    fi
    sleep 0.25
  done
  printf '停止命令已发送，但会话 %s 仍存在。\n' "$SESSION" >&2
  return 1
}

case "${1:-status}" in
  _serve)
    shift
    serve "$@"
    ;;
  start)
    start_service
    ;;
  restart)
    stop_service
    start_service
    ;;
  stop)
    stop_service
    ;;
  status)
    if has_session; then
      screen -ls | grep -F ".$SESSION"
      if health_ok; then
        printf '健康检查通过：http://127.0.0.1:%s\n' "$PORT"
      else
        printf '健康检查未通过：请执行 ./script/screen.sh logs 查看服务输出。\n' >&2
        exit 1
      fi
    else
      printf 'Screen 服务当前未运行。\n'
      exit 1
    fi
    ;;
  logs)
    if ! has_session; then
      printf 'Screen 服务当前未运行。\n' >&2
      exit 1
    fi
    exec screen -r "$SESSION"
    ;;
  *)
    printf '用法：%s {start|restart|stop|status|logs}\n' "$0" >&2
    exit 2
    ;;
esac
