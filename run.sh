#!/bin/bash
set -uo pipefail

# Прямой запуск из venv, собранного в образе, — быстрее, чем `uv run`.
if [ -x /opt/venv/bin/python ]; then
  PYTHON=(/opt/venv/bin/python)
else
  PYTHON=(uv run python)
fi

pids=()

stop() {
  rc=$?
  trap - EXIT INT TERM
  for pid in "${pids[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait 2>/dev/null || true
  exit "$rc"
}
trap stop EXIT INT TERM

# 1. Миграции до запуска API, worker и consumer.
attempt=1
until "${PYTHON[@]}" -m alembic upgrade head; do
  echo "[run.sh] migrations failed (attempt $attempt), retrying in 2s" >&2
  attempt=$((attempt + 1))
  sleep 2
done
echo "[run.sh] migrations applied" >&2

# 2. API и фоновые процессы. Port 9100 занят API только в Compose, поэтому
# в одном pod-е worker и consumer получают отдельные порты метрик.
"${PYTHON[@]}" -m bin.api &
pids+=($!)

METRICS_PORT="${WORKER_METRICS_PORT:-9101}" "${PYTHON[@]}" -m bin.worker &
pids+=($!)

METRICS_PORT="${CONSUMER_METRICS_PORT:-9102}" "${PYTHON[@]}" -m bin.consumer &
pids+=($!)

# 3. Остановка любого процесса завершает контейнер с его кодом.
wait -n "${pids[@]}"
