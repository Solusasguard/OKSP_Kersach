#!/usr/bin/env bash
# Run one version per invocation against a disposable, initialized database.
set -euo pipefail
: "${DATABASE_URL:?Use a disposable database}"
version=${1:?Version label}
[[ $version =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]*$ ]] || { printf 'Invalid version label\n' >&2; exit 2; }
out=$(realpath -m "${2:?Output directory}")/$version
mkdir -p "$(dirname "$out")"
mkdir "$out" || { printf 'Use a fresh output directory: %s\n' "$out" >&2; exit 2; }
export BASE_URL=http://127.0.0.1:8000
if curl -sS --max-time 1 -o /dev/null "$BASE_URL" 2>/dev/null; then
  printf 'Port 8000 already serves HTTP\n' >&2
  exit 2
fi
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 >"$out/api.log" 2>&1 &
app_pid=$!
collector_pid=
trap 'if [[ -n "$collector_pid" ]]; then kill "$collector_pid" 2>/dev/null || true; fi; kill "$app_pid" 2>/dev/null || true' EXIT
for _ in {1..30}; do
  kill -0 "$app_pid" 2>/dev/null || { printf 'API stopped: %s/api.log\n' "$out" >&2; exit 1; }
  curl -fsS --max-time 1 "$BASE_URL/openapi.json" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS --max-time 1 "$BASE_URL/openapi.json" >/dev/null
for scenario in mixed heavy; do
  if [[ $scenario == mixed ]]; then
    rates=${MIXED_RATES:-'1 2 4 8 16 32 64 128 256 512 1024'}
  else
    rates=${HEAVY_RATES:-'2 4 8 16 32 64 128 256 512'}
  fi
  for rate in $rates; do
    python database/fill_db.py --size working >"$out/seed.log"
    prefix="$out/$scenario-$rate"
    python load/collect_metrics.py --app-pid "$app_pid" --interval 1 --out "$prefix.csv" >"$prefix.resources.log" 2>&1 &
    collector_pid=$!
    for _ in {1..8}; do
      kill -0 "$collector_pid" 2>/dev/null || { printf 'Collector stopped: %s.resources.log\n' "$prefix" >&2; exit 1; }
      [[ -s $prefix.csv ]] && break
      sleep 0.25
    done
    test -s "$prefix.csv"
    status=0
    SCENARIO=$scenario RATE=$rate DURATION=${DURATION:-30s} k6 run --summary-trend-stats 'med,p(95),max' --summary-export "$prefix.json" load/test.js >"$prefix.log" 2>&1 || status=$?
    kill "$collector_pid" 2>/dev/null
    wait "$collector_pid"
    collector_pid=
    python -c 'import csv,sys; rows=csv.DictReader(open(sys.argv[1])); sys.exit(not any(r["app_cpu_percent"] and r["db_cpu_percent"] and r["db_connections_total"] for r in rows))' "$prefix.csv"
    [[ $status == 0 || $status == 99 ]] || { printf 'k6 failed: %s (%s)\n' "$prefix.log" "$status" >&2; exit "$status"; }
    test -s "$prefix.json"
    printf '%s %s %s (k6 exit %s)\n' "$version" "$scenario" "$rate" "$status"
  done
done
