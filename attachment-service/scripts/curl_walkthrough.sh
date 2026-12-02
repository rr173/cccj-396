#!/usr/bin/env bash
# Manual curl walkthrough against a freshly bootstrapped local server.
# Demonstrates the core happy path + withdrawal + arbitrator access with the
# fixed tokens created by `python -m service.bootstrap`.
#
#   bash scripts/curl_walkthrough.sh
#   DATA_DIR=/tmp/curl-demo PORT=18092 bash scripts/curl_walkthrough.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"

DATA_DIR="${DATA_DIR:-$ROOT/runs/curl-smoke}"
PORT="${PORT:-18092}"
ADMIN_TOKEN="${SURVEY_ADMIN_TOKEN:-admin-dev-token}"
BASE="http://127.0.0.1:${PORT}"
SAMPLE="$ROOT/samples/survey-evidence.txt"

rm -rf "$DATA_DIR"
python3 -m service.bootstrap --data-dir "$DATA_DIR" >/dev/null

python3 -m service.server --data-dir "$DATA_DIR" --port "$PORT" \
  --admin-token "$ADMIN_TOKEN" >"$DATA_DIR-server.log" 2>&1 &
SRV_PID=$!
trap 'kill "$SRV_PID" 2>/dev/null || true' EXIT

curl -s --retry 30 --retry-connrefused --retry-delay 0 --retry-max-time 15 \
  "$BASE/health" >/dev/null && echo "server healthy"

AGENT="Authorization: Bearer demo-token-agent-01"
RESP="Authorization: Bearer demo-token-resp-01"
ARB="Authorization: Bearer demo-token-arb-01"
STAFF="Authorization: Bearer demo-token-staff-01"

SIZE="$(stat -c %s "$SAMPLE")"
SHA="$(sha256sum "$SAMPLE" | cut -d' ' -f1)"

echo "== 1. agent starts a one-chunk resumable upload =="
INIT="$(curl -s -X POST "$BASE/agent/uploads" -H "$AGENT" -H 'Content-Type: application/json' \
  -d "{\"survey_id\":\"survey-demo\",\"respondent_id\":\"resp-01\",\"filename\":\"curl-note.txt\",\"size\":$SIZE,\"sha256\":\"$SHA\",\"chunk_size\":$SIZE}")"
echo "$INIT" | python3 -m json.tool
AID="$(python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])' <<<"$INIT")"
echo "AID=$AID"

echo "== 2. upload the real sample bytes as chunk 0 =="
curl -s -X PUT "$BASE/agent/uploads/$AID/chunks/0" -H "$AGENT" \
  -H "X-Chunk-Sha256: $SHA" --data-binary @"$SAMPLE"; echo

echo "== 3. complete (hash verified) =="
curl -s -X POST "$BASE/agent/uploads/$AID/complete" -H "$AGENT" | python3 -m json.tool

echo "== 4. respondent grants public authorization =="
curl -s -X POST "$BASE/respondent/attachments/$AID/authorization" -H "$RESP" \
  -H 'Content-Type: application/json' \
  -d '{"scope":"public","note":"curl walkthrough grant"}'; echo

echo "== 5. external staff sees it in the public index and downloads =="
curl -s -H "$STAFF" "$BASE/public/index" | python3 -m json.tool
curl -s -H "$STAFF" -o /tmp/curl-public-body -w "public download HTTP %{http_code}, %{size_download} bytes\n" \
  "$BASE/public/attachments/$AID/download"
cmp -s "$SAMPLE" /tmp/curl-public-body && echo "public bytes match sample"

echo "== 6. arbitrator opens a dispute targeting THIS upload and preserves it =="
DISP="$(curl -s -X POST "$BASE/arb/disputes" -H "$ARB" -H 'Content-Type: application/json' \
  -d "{\"survey_id\":\"survey-demo\",\"title\":\"curl dispute\",\"target_attachment_id\":\"$AID\"}")"
DID="$(python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])' <<<"$DISP")"
curl -s -X POST "$BASE/arb/preservations" -H "$ARB" -H 'Content-Type: application/json' \
  -d "{\"attachment_id\":\"$AID\",\"dispute_id\":\"$DID\",\"reason\":\"curl hold\"}" \
  | python3 -m json.tool

echo "== 7. respondent withdraws the attachment =="
curl -s -X POST "$BASE/respondent/attachments/$AID/withdraw" -H "$RESP" \
  -H 'Content-Type: application/json' -d '{"reason":"curl withdrawal"}' \
  | python3 -m json.tool

echo "== 8. the old public URL is now refused =="
curl -s -H "$STAFF" -o /tmp/curl-old-body -w "old public URL HTTP %{http_code}\n" \
  "$BASE/public/attachments/$AID/download"
python3 -c 'import json; d=json.load(open("/tmp/curl-old-body")); print("error code:", d["error"]["code"])'

echo "== 9. arbitrator can still fetch the preserved original =="
curl -s -H "$ARB" -o /tmp/curl-arb-body -w "arb original HTTP %{http_code}, %{size_download} bytes\n" \
  "$BASE/arb/attachments/$AID/original"
cmp -s "$SAMPLE" /tmp/curl-arb-body && echo "arb bytes match sample" || { echo "ARB BYTES MISMATCH"; exit 1; }

echo "CURL WALKTHROUGH OK"
