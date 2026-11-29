#!/usr/bin/env bash
# 门下「更新」事件延迟 E2E（docs/EVENT-LISTENER.md；服务端 menxia-service docs/RUNNER-EVENTS.md）。
# 对 staging：建测试折 → 起本地 event_listener（--mode dry-ack：收到 refresh.requested 只 PATCH running，不碰台账、不跑 agent）
# → 发 refresh 请求 → 计时直到服务里该请求状态变 running（App 显示「更新中」的依据）→ 打印秒数，断言 < LIMIT 秒。
# 前置：staging 已部署含 GET /api/v1/runner/events 与 POST /__test/runner-token 的版本；~/.config/menxia-service/staging-sink.token 存在。
# 只用 @menxia.test 测试账号；令牌只放进环境变量 / 600 临时文件，不回显。
set -euo pipefail

BASE="${MENXIA_STAGING_BASE:-https://menxia-service-staging.menxia-service.workers.dev}"
ADMIN="${MENXIA_STAGING_ADMIN:-e2e-admin@menxia.test}"   # staging 的 ADMIN_EMAIL（mxa_ 只签给实例管理员）
LIMIT="${LIMIT:-30}"
HERE="$(cd "$(dirname "$0")/.." && pwd)"
SINK_FILE="${MENXIA_STAGING_SINK_FILE:-$HOME/.config/menxia-service/staging-sink.token}"

[ -r "$SINK_FILE" ] || { echo "FAIL: 读不到 $SINK_FILE"; exit 2; }
TEST_SINK_TOKEN="$(cat "$SINK_FILE")"
export TEST_SINK_TOKEN

TMP="$(mktemp -d)"
LPID=""
cleanup() { [ -n "$LPID" ] && kill "$LPID" 2>/dev/null || true; rm -rf "$TMP"; }
trap cleanup EXIT

jget() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(eval("d"+sys.argv[1]))' "$1"; }
hook() { # hook PATH JSON → stdout body；非 2xx 打印状态码并退出
  local code
  code=$(curl -sS -o "$TMP/hook.out" -w '%{http_code}' -X POST "$BASE$1" \
    -H "Authorization: Bearer $TEST_SINK_TOKEN" -H 'Content-Type: application/json' --data "$2")
  if [ "${code:0:1}" != "2" ]; then
    echo "FAIL: POST $1 → HTTP $code $(head -c 300 "$TMP/hook.out")" >&2
    [ "$code" = "404" ] && [ "$1" = "/__test/runner-token" ] && \
      echo "缺口：staging 还没部署 /__test/runner-token（menxia-service PR feat/refresh-events）。部署后重跑。" >&2
    exit 3
  fi
  cat "$TMP/hook.out"
}

echo "== staging: $BASE  admin: $ADMIN"
hook /__test/reset "{\"email\":\"$ADMIN\"}" >/dev/null
hook /__test/user "{\"email\":\"$ADMIN\"}" >/dev/null
( umask 077; OUT="$(hook /__test/runner-token "{\"email\":\"$ADMIN\"}")"; printf '%s' "$OUT" | jget '["token"]' > "$TMP/runner.token" )
OUT="$(hook /__test/token "{\"email\":\"$ADMIN\"}")"; USER_TOKEN="$(printf '%s' "$OUT" | jget '["access_token"]')"
OUT="$(hook /__test/review "{\"email\":\"$ADMIN\",\"title\":\"E2E 更新延迟\",\"documents\":[{\"path\":\"docs/e2e.zh-CN.md\",\"content\":\"# E2E\\n\\n测试折，用完即删。\"}]}")"
RID="$(printf '%s' "$OUT" | jget '["review_id"]')"; unset OUT
echo "== 测试折 $RID"

python3 "$HERE/collectors/event_listener.py" --mode dry-ack --base "$BASE" --token-file "$TMP/runner.token" \
  --state "$TMP/listener.json" --wait 25 --max-seconds 120 > "$TMP/listener.log" 2>&1 &
LPID=$!
for _ in $(seq 1 60); do  # 等 listener 拿到起始游标（bootstrap 落盘）再发请求
  [ -s "$TMP/listener.json" ] && python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("cursor") else 1)' "$TMP/listener.json" 2>/dev/null && break
  sleep 0.5
done
[ -s "$TMP/listener.json" ] || { echo "FAIL: listener 30s 内没拿到游标"; cat "$TMP/listener.log"; exit 4; }
sleep 1  # 让 listener 进入下一次长轮询

T0=$(python3 -c 'import time; print(time.time())')
REQ="$(curl -fsS -X POST "$BASE/api/v1/reviews/$RID/refresh-requests" -H "Authorization: Bearer $USER_TOKEN" \
  -H 'Content-Type: application/json' --data '{}' | jget '["request_id"]')"
echo "== 已发 refresh 请求 ${REQ}，计时……"
STATUS=queued
while :; do
  NOW=$(python3 -c 'import time; print(time.time())')
  EL=$(python3 -c "print(round($NOW-$T0,2))")
  STATUS="$(curl -fsS "$BASE/api/v1/reviews/$RID/refresh-requests" -H "Authorization: Bearer $USER_TOKEN" | \
    python3 -c 'import json,sys; r=[x for x in json.load(sys.stdin)["items"] if x["request_id"]==sys.argv[1]]; print(r[0]["status"] if r else "missing")' "$REQ")"
  [ "$STATUS" = "running" ] && break
  python3 -c "import sys; sys.exit(0 if $EL < $LIMIT + 30 else 1)" || break
  sleep 0.5
done
echo "== listener 日志："; sed 's/^/   /' "$TMP/listener.log"
if [ "$STATUS" = "running" ]; then
  echo "RESULT: queued → running 用时 ${EL}s（上限 ${LIMIT}s）"
  python3 -c "import sys; sys.exit(0 if $EL < $LIMIT else 1)" && { echo PASS; exit 0; }
  echo "FAIL: 超过 ${LIMIT}s"; exit 1
fi
echo "FAIL: $((LIMIT + 30))s 内状态仍是 $STATUS"; exit 1
