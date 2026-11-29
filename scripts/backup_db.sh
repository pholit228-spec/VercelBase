#!/usr/bin/env bash
set -euo pipefail

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "DATABASE_URL is required" >&2
  exit 1
fi

mkdir -p backups
timestamp="$(date -u +'%Y-%m-%d_%H-%M-%S')"
output="backups/botik-${timestamp}.dump"

pg_dump "$DATABASE_URL" \
  --format=custom \
  --no-owner \
  --no-privileges \
  --file="$output"

pg_restore --list "$output" >/dev/null
echo "$output"
