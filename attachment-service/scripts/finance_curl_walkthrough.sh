#!/usr/bin/env bash
# Manual curl walkthrough for the finance disbursement feature.
# Starts the persistent mock channel AND the survey+finance service as local
# processes, then walks the core rules with real HTTP calls and integer-cent
# amounts:
#   quota setup -> subsidy registration (identity triple) -> ordered batch
#   (one item starved by quota) -> simulated lost receipt after channel debit
#   -> correction pending -> reconcile recovers receipt -> correction completes
#   -> NEW batch pays the corrected difference on the new subject -> replay
#   the original batch -> query balances / receipts.
#
# Full two-branch (deducted-lost vs confirmed-void) asserted story:
#   bash run_finance_demo.sh
#
#   DATA_DIR=/tmp/fin-curl FIN_PORT=18081 CH_PORT=18091 \
#       bash scripts/finance_curl_walkthrough.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"

DATA_DIR="${DATA_DIR:-$ROOT/runs/finance-curl}"
FIN_PORT="${FIN_PORT:-18081}"
CH_PORT="${CH_PORT:-18091}"
ADMIN_TOKEN="${SURVEY_ADMIN_TOKEN:-finance-curl-admin}"
FIN_TOKEN="curl-fin-token-001"
FIN_BASE="http://127.0.0.1:${FIN_PORT}"
CH_BASE="http://127.0.0.1:${CH_PORT}"

rm -rf "$DATA_DIR"
mkdir -p "$DATA_DIR"

python3 -m service.channel --data-dir "$DATA_DIR/channel" --port "$CH_PORT" \
    >"$DATA_DIR/channel.log" 2>&1 &
CH_PID=$!
python3 -m service.server --data-dir "$DATA_DIR" --port "$FIN_PORT" \
    --admin-token "$ADMIN_TOKEN" --channel-url "$CH_BASE" \
    >"$DATA_DIR/server.log" 2>&1 &
SRV_PID=$!
trap 'kill "$SRV_PID" "$CH_PID" 2>/dev/null || true' EXIT

curl -s --retry 30 --retry-connrefused --retry-delay 0 --retry-max-time 15 \
    "$CH_BASE/health" >/dev/null && echo "channel healthy"
curl -s --retry 30 --retry-connrefused --retry-delay 0 --retry-max-time 15 \
    "$FIN_BASE/health" >/dev/null && echo "finance service healthy"

api() { curl -s -H "Authorization: Bearer $FIN_TOKEN" -H 'Content-Type: application/json' "$@"; }
admin() { curl -s -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' "$@"; }
jget() { python3 -c 'import sys,json; d=json.load(sys.stdin); print(eval("d" + sys.argv[1]))' "$1"; }

echo "== 0. bootstrap survey + finance/respondent actors (fixed tokens) =="
admin -X POST "$FIN_BASE/admin/surveys" -d '{"id":"SURV-CURL","title":"curl 财务走查调查"}' >/dev/null
admin -X POST "$FIN_BASE/admin/actors" \
    -d "{\"id\":\"fin-curl\",\"role\":\"finance\",\"display_name\":\"curl 财务\",\"token\":\"$FIN_TOKEN\"}" >/dev/null
for r in rc1 rc2 rc3; do
  admin -X POST "$FIN_BASE/admin/actors" \
      -d "{\"id\":\"$r\",\"role\":\"respondent\",\"display_name\":\"$r\",\"token\":\"tok-$r\"}" >/dev/null
done
echo "actors ready"

echo "== 1. finance sets per-subject quotas (integer cents) =="
api -X PUT "$FIN_BASE/finance/surveys/SURV-CURL/quotas" -d '{
  "subjects": [
    {"subject_code":"KJ-TRAFFIC","subject_name":"交通补助","quota_cents":60000},
    {"subject_code":"KJ-LOSS","subject_name":"误工补贴","quota_cents":200000}
  ]}' | python3 -m json.tool

echo "== 2. register the same interview identity triple (survey/interview/respondent) =="
REG_X="$(api -X POST "$FIN_BASE/finance/subsidies" -d '{
  "survey_id":"SURV-CURL","interview_no":"INT-CURL-1","respondent_id":"rc1",
  "approved_total_cents":10000,"subject_code":"KJ-TRAFFIC"}')"
echo "$REG_X" | python3 -m json.tool
SID_X="$(echo "$REG_X" | jget "['id']")"
api -X POST "$FIN_BASE/finance/subsidies" -d '{
  "survey_id":"SURV-CURL","interview_no":"INT-CURL-2","respondent_id":"rc2",
  "approved_total_cents":30000,"subject_code":"KJ-TRAFFIC"}' >/dev/null
api -X POST "$FIN_BASE/finance/subsidies" -d '{
  "survey_id":"SURV-CURL","interview_no":"INT-CURL-3","respondent_id":"rc3",
  "approved_total_cents":25000,"subject_code":"KJ-TRAFFIC"}' >/dev/null
echo "three subsidies registered (X=10000, Y=30000, Z=25000 on KJ-TRAFFIC quota 60000)"

echo "== 3. arm channel fault: PAY-CURL-B1-001 is debited but the reply is lost =="
curl -s -X POST "$CH_BASE/control/arm" -H 'Content-Type: application/json' \
    -d '{"payment_no":"PAY-CURL-B1-001","fault":"lose_reply"}' | python3 -m json.tool

echo "== 4. submit batch CURL-B1 in order X,Y,Z (Z must be isolated as insufficient) =="
B1="$(api -X POST "$FIN_BASE/finance/batches" -d '{
  "batch_id":"CURL-B1","survey_id":"SURV-CURL",
  "items":[
    {"interview_no":"INT-CURL-1","respondent_id":"rc1"},
    {"interview_no":"INT-CURL-2","respondent_id":"rc2"},
    {"interview_no":"INT-CURL-3","respondent_id":"rc3"}
  ]}')"
echo "$B1" | python3 -c '
import sys, json
b = json.load(sys.stdin)
for i in b["items"]:
    print("  seq=%s %s: %s payment=%s amount=%s" % (
        i.get("seq"), i.get("interview_no"), i.get("outcome"),
        i.get("payment_no"), i.get("amount_cents")))
    if i.get("outcome") == "insufficient_quota":
        print("    detail:", json.dumps(i["detail"], ensure_ascii=False))
'

echo "== 5. finance shows X payment 待确认; channel shows the actual deducted receipt =="
api "$FIN_BASE/finance/payments/PAY-CURL-B1-001" | python3 -c '
import sys, json; p=json.load(sys.stdin)
print("  finance state:", p["state"], "| receipt saved:", bool(p.get("receipt")))'
curl -s "$CH_BASE/channel/payments/PAY-CURL-B1-001" | python3 -c '
import sys, json; p=json.load(sys.stdin)
print("  channel:", p["status"], p["amount_cents"], p["receipt"]["receipt_id"])'

echo "== 6. correct X: 10000/KJ-TRAFFIC -> 16000/KJ-LOSS while old payment pending =="
api -X POST "$FIN_BASE/finance/subsidies/$SID_X/corrections" -d '{
  "approved_total_cents":16000,"subject_code":"KJ-LOSS",
  "note":"curl correction pending channel confirmation"}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print("  correction:", d["correction_status"], "v", d["current_revision_no"])'

echo "== 7. reconcile the lost payment: receipt recovered -> correction completed =="
api -X POST "$FIN_BASE/finance/payments/PAY-CURL-B1-001/reconcile" \
  | python3 -m json.tool

echo "== 8. a NEW batch pays the corrected difference 6000 on the new subject =="
api -X POST "$FIN_BASE/finance/batches" -d '{
  "batch_id":"CURL-B2","survey_id":"SURV-CURL",
  "items":[{"interview_no":"INT-CURL-1","respondent_id":"rc1"}]}' \
  | python3 -c 'import sys,json; i=json.load(sys.stdin)["items"][0]
print("  CURL-B2:", i["outcome"], i["amount_cents"], i["subject_code"], i["payment_no"])'

echo "== 9. resend the SAME batch CURL-B1 -> stored original result (replayed) =="
api -X POST "$FIN_BASE/finance/batches" -d '{
  "batch_id":"CURL-B1","survey_id":"SURV-CURL",
  "items":[
    {"interview_no":"INT-CURL-1","respondent_id":"rc1"},
    {"interview_no":"INT-CURL-2","respondent_id":"rc2"},
    {"interview_no":"INT-CURL-3","respondent_id":"rc3"}
  ]}' | python3 -c 'import sys,json; b=json.load(sys.stdin)
print("  replayed:", b["replayed"], "| outcomes:", [i["outcome"] for i in b["items"]])'

echo "== 10. finance queries: per-subject balances + every payment =="
api "$FIN_BASE/finance/surveys/SURV-CURL/balances" | python3 -m json.tool
api "$FIN_BASE/finance/payments?survey_id=SURV-CURL" \
  | python3 -c 'import sys,json
for p in json.load(sys.stdin)["payments"]:
    print("  %-22s %-12s %7d %s" % (
        p["payment_no"], p["subject_code"], p["amount_cents"], p["state"]))'

echo "CURL FINANCE WALKTHROUGH OK"
echo "Artifacts: $DATA_DIR (server.log, channel.log, service.sqlite3, channel/channel.sqlite3)"
