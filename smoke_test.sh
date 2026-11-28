#!/usr/bin/env bash
# Local smoke test without Docker: boots the WSGI app with a throwaway DB and
# exercises the full ledger + audit workflow over HTTP.
set -euo pipefail

PORT="${PORT:-8099}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'kill "${PID:-}" 2>/dev/null || true; rm -rf "$TMP"' EXIT

DATABASE_PATH="$TMP/smoke.sqlite3" SECRET_KEY=smoke \
  python3 -m gunicorn --bind "127.0.0.1:$PORT" --workers 1 wsgi:app \
  >"$TMP/server.log" 2>&1 &
PID=$!

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.25
done

BASE="http://127.0.0.1:$PORT"
JAR="$TMP/cookies.txt"
pass() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; exit 1; }

[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/healthz")" = 200 ] \
  && pass "healthz" || fail "healthz"

[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/")" = 200 ] \
  && pass "ledger page" || fail "ledger page"
[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/audit")" = 200 ] \
  && pass "audit page" || fail "audit page"

# POST without a CSRF token must be refused.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/nocsrf.html" \
  "$BASE/batches" -d 'store=X&amount=1'
grep -q "表单已过期" "$TMP/nocsrf.html" && pass "csrf rejection" || fail "csrf rejection"

token() { curl -sS -c "$JAR" -b "$JAR" "$BASE/" | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' | head -1; }
T="$(token)"
[ -n "$T" ] && pass "csrf token issued" || fail "csrf token"

# Batch 1: opening→day one movement on S001/S002.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" \
  -d 'store=S001&amount=1200&store=S002&amount=-300&biz_date=2026-11-27&note=day1'
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/1/commit" \
  --data-urlencode "csrf_token=$T"
pass "batch 1 posted"

# Batch 2: S001 top-up.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" -d 'store=S001&amount=300&note=topup'
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/2/commit" \
  --data-urlencode "csrf_token=$T"
pass "batch 2 posted"

curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/full.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "可以拼出完整导出" "$TMP/full.html" && pass "full export recognized" \
  || fail "full export"

curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/break.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_break.csv"
grep -q "最早接不上的页" "$TMP/break.html" && pass "break page reported" \
  || fail "break page"

# A staged (补账中) batch must not affect the audit.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" -d 'store=S009&amount=77&note=staged'
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/staged.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "处于补账中" "$TMP/staged.html" && grep -q "可以拼出完整导出" "$TMP/staged.html" \
  && pass "audit ignores staged batch" || fail "staged batch isolation"

# Second staged batch is rejected (one open supplementary batch at a time).
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/conflict.html" \
  "$BASE/batches" --data-urlencode "csrf_token=$T" -d 'store=S009&amount=1' 
grep -q "处于“补账中”" "$TMP/conflict.html" && pass "concurrent staged batch rejected" \
  || fail "staged conflict"

# Invalid amount is rejected with a readable message.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/bad.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_bad_amount.csv"
grep -q "整数分" "$TMP/bad.html" && pass "non-integer amount rejected" \
  || fail "bad amount"

# JSON export is downloadable.
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/run.json" "$BASE/audit/1/export.json"
python3 -c "import json,sys; d=json.load(open('$TMP/run.json')); assert d['full_export'] is True" \
  && pass "json export" || fail "json export"

echo "all smoke checks passed"
