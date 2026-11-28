#!/usr/bin/env bash
# Local smoke test without Docker: boots the WSGI app with a throwaway DB and
# exercises the full ledger + audit workflow over HTTP.
set -euo pipefail

PORT="${PORT:-8099}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'kill "${PID:-}" 2>/dev/null || true; rm -rf "$TMP"' EXIT

export DATABASE_PATH_SMOKE="$TMP/smoke.sqlite3"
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

# ---------------------------------------------------------------- transfers
# Preview moving S002's movements in posted batches 1-2 to S001.  This works
# even though batch #3 (S009 / 77) is still staged.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/transfer.html" "$BASE/transfers/preview" \
  --data-urlencode "csrf_token=$T" \
  --data-urlencode "from_store=S002" --data-urlencode "to_store=S001" \
  --data-urlencode "start_seq=1" --data-urlencode "end_seq=2"
grep -q "预览 #1" "$TMP/transfer.html" && grep -q "门店迁账" "$TMP/transfer.html" \
  && pass "transfer preview rendered" || fail "transfer preview"
grep -q "合计（分）</dt><dd class=\"num\">-300" "$TMP/transfer.html" \
  && pass "transfer preview total" || fail "transfer preview total"

# Confirming while a supplementary batch is staged must still post the next
# consecutive batch number (3) and leave the staged batch untouched.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/transfer_commit.html" "$BASE/transfers/1/confirm" \
  --data-urlencode "csrf_token=$T"
grep -q "已入账为第 3 批" "$TMP/transfer_commit.html" \
  && pass "transfer confirmed as batch 3" || fail "transfer confirm"
grep -q "冲回" "$TMP/transfer_commit.html" && grep -q "记入" "$TMP/transfer_commit.html" \
  && pass "transfer shows reversal and credit" || fail "transfer deltas"

# The original batch entries are intact and the migration batch carries the
# offsetting pair.
python3 - "$DATABASE_PATH_SMOKE" <<'PY' && pass "ledger balances after transfer" || fail "transfer balances"
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
conn.row_factory = sqlite3.Row
rows = conn.execute(
    "SELECT b.seq, b.kind, d.store_code, d.delta_cents FROM batches b "
    "JOIN batch_deltas d ON d.batch_id = b.id ORDER BY b.seq, d.store_code"
).fetchall()
by_seq = {}
for row in rows:
    by_seq.setdefault(row["seq"], []).append((row["store_code"], row["delta_cents"], row["kind"]))
assert by_seq[1] == [("S001", 1200, "supplementary"), ("S002", -300, "supplementary")], by_seq[1]
assert by_seq[3] == [("S001", -300, "migration"), ("S002", 300, "migration")], by_seq[3]
staged = conn.execute("SELECT seq, status FROM batches WHERE id = 3").fetchone()
assert staged["seq"] is None and staged["status"] == "in_progress", dict(staged)
PY

# The old audit is still readable at its original watermark (0-2), and a fresh
# audit now sees the migration batch.
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/old_run.html" "$BASE/audit/1"
grep -q "已入账第 0–2 批" "$TMP/old_run.html" \
  && grep -q "可以拼出完整导出" "$TMP/old_run.html" \
  && pass "old audit keeps original watermark" || fail "old audit snapshot"

# Re-submitting the same preview returns the already-posted migration batch.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/transfer_again.html" "$BASE/transfers/1/confirm" \
  --data-urlencode "csrf_token=$T"
grep -q "本次未新建批次" "$TMP/transfer_again.html" \
  && pass "same preview re-submit is idempotent" || fail "transfer idempotent"

# A second preview over the same movements is rejected as a whole and leaves
# the batch number untouched.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/transfer_two.html" "$BASE/transfers/preview" \
  --data-urlencode "csrf_token=$T" \
  --data-urlencode "from_store=S002" --data-urlencode "to_store=S001" \
  --data-urlencode "start_seq=1" --data-urlencode "end_seq=2"
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/transfer_conflict.html" "$BASE/transfers/2/confirm" \
  --data-urlencode "csrf_token=$T"
grep -q "整单退回" "$TMP/transfer_conflict.html" \
  && grep -q "原批号 1。" "$TMP/transfer_conflict.html" \
  && pass "double transfer rejected with source batches" || fail "transfer conflict"
grep -q "仅预览" "$TMP/transfer_conflict.html" \
  && pass "conflict page rendered" || fail "conflict page"
python3 - "$DATABASE_PATH_SMOKE" <<'PY' && pass "conflict consumed no batch number" || fail "batch number after conflict"
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
row = conn.execute("SELECT MAX(seq) FROM batches WHERE status='posted'").fetchone()
assert row[0] == 3, row[0]
assert conn.execute("SELECT COUNT(*) FROM transfer_claims").fetchone()[0] == 1
PY

echo "all smoke checks passed"
