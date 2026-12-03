#!/usr/bin/env bash
# Manual curl walkthrough for daily interview scheduling.
# Bootstraps a fresh server, registers requests/shifts/directional travel,
# generates and activates an itinerary, walks respondent confirmations, then
# demonstrates an interpreter shift change forcing a replan and a cross-area
# visit that cannot be reached in time.
#
#   bash scripts/scheduling_curl_walkthrough.sh
#   DATA_DIR=/tmp/sched-curl PORT=18094 bash scripts/scheduling_curl_walkthrough.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"

DATA_DIR="${DATA_DIR:-$ROOT/runs/scheduling-curl}"
PORT="${PORT:-18094}"
ADMIN_TOKEN="${SURVEY_ADMIN_TOKEN:-admin-dev-token}"
BASE="http://127.0.0.1:${PORT}"
SURVEY="SURV-CURL-SCHED"
DAY="2026-12-10"
D="$BASE/scheduler/surveys/$SURVEY/days/$DAY"

rm -rf "$DATA_DIR"

python3 -m service.server --data-dir "$DATA_DIR" --port "$PORT" \
  --admin-token "$ADMIN_TOKEN" >"$DATA_DIR-server.log" 2>&1 &
SRV_PID=$!
trap 'kill "$SRV_PID" 2>/dev/null || true' EXIT

curl -s --retry 30 --retry-connrefused --retry-delay 0 --retry-max-time 15 \
  "$BASE/health" >/dev/null && echo "server healthy"

j() { python3 -m json.tool; }

echo "== 1. survey + actors (scheduler, interviewers, interpreters, respondents) =="
curl -s -X POST "$BASE/admin/surveys" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"id\":\"$SURVEY\",\"title\":\"curl scheduling survey\"}" | j
for spec in sch1:scheduler iv1:agent iv2:agent iv3:agent ip1:staff ip2:staff \
            r-a1:respondent r-a2:respondent r-b1:respondent r-cross:respondent; do
  aid="${spec%%:*}"; role="${spec##*:}"
  curl -s -X POST "$BASE/admin/actors" -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"id\":\"$aid\",\"role\":\"$role\",\"display_name\":\"$aid\",\"token\":\"tok-$aid\"}" >/dev/null
done
echo "actors ready"
SCHED="tok-sch1"

echo "== 2. interview requests (times are minutes since midnight) =="
curl -s -X POST "$D/requests" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"respondent_id":"r-a1","area":"A","avail_from":480,"avail_to":720,"duration_min":60,"interpreter_required":true,"language":"uyghur"}' | j
curl -s -X POST "$D/requests" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"respondent_id":"r-a2","area":"A","avail_from":480,"avail_to":720,"duration_min":60,"interpreter_required":true,"language":"uyghur"}' | j
curl -s -X POST "$D/requests" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"respondent_id":"r-b1","area":"B","avail_from":480,"avail_to":720,"duration_min":60}' | j
# Tight 09:00-10:00 window: only a 09:00 grid start fits the 30-minute visit.
curl -s -X POST "$D/requests" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"respondent_id":"r-cross","area":"A","avail_from":540,"avail_to":600,"duration_min":30,"interpreter_required":true,"language":"uyghur"}' | j

echo "== 3. directional travel (the two directions differ) =="
curl -s -X PUT "$D/travel" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"from_area":"A","to_area":"B","travel_min":30}' | j
curl -s -X PUT "$D/travel" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"from_area":"B","to_area":"A","travel_min":45}' | j

echo "== 4. shifts (interviewers and language-carrying interpreter shifts) =="
curl -s -X POST "$D/shifts" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"person_id":"iv1","role":"interviewer","shift_from":480,"shift_to":1080,"start_area":"A","end_area":"A"}' | j
curl -s -X POST "$D/shifts" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"person_id":"iv2","role":"interviewer","shift_from":480,"shift_to":1080,"start_area":"B","end_area":"B"}' | j
curl -s -X POST "$D/shifts" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"person_id":"iv3","role":"interviewer","shift_from":480,"shift_to":1080,"start_area":"A","end_area":"A"}' | j
curl -s -X POST "$D/shifts" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"person_id":"ip1","role":"interpreter","shift_from":480,"shift_to":1080,"start_area":"A","end_area":"A","languages":["uyghur"]}' | j
curl -s -X POST "$D/shifts" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"person_id":"ip2","role":"interpreter","shift_from":480,"shift_to":1080,"start_area":"B","end_area":"B","languages":["uyghur"]}' | j

echo "== 5. generate, inspect and activate an itinerary =="
ITIN=$(curl -s -X POST "$D/itineraries/generate" -H "Authorization: Bearer $SCHED")
echo "$ITIN" | j
ITIN_ID=$(echo "$ITIN" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
curl -s -X POST "$BASE/scheduler/itineraries/$ITIN_ID/activate" \
  -H "Authorization: Bearer $SCHED" | python3 -c 'import sys,json; print("active:", json.load(sys.stdin)["status"])'

echo "== 6. respondents view their arrangement and confirm =="
for rid in r-a1 r-a2 r-b1 r-cross; do
  curl -s "$BASE/respondent/surveys/$SURVEY/days/$DAY/arrangement" \
    -H "Authorization: Bearer tok-$rid" | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d["respondent_id"], "arrangement:", d["arrangement"]["start_min"] if d["arrangement"] else None)'
  curl -s -X POST "$BASE/respondent/surveys/$SURVEY/days/$DAY/confirm" \
    -H "Authorization: Bearer tok-$rid" | python3 -c 'import sys,json; d=json.load(sys.stdin); print("confirmed:", d["respondent_id"], d["confirmed_start"])'
done

echo "== 7. interpreter ip1 changes to an evening shift -> itinerary invalidated =="
IP1_ID=$(curl -s "$D/shifts" -H "Authorization: Bearer $SCHED" \
  | python3 -c 'import sys,json; print(next(s["id"] for s in json.load(sys.stdin)["shifts"] if s["person_id"]=="ip1"))')
curl -s -X PUT "$BASE/scheduler/shifts/$IP1_ID" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"shift_from":1200,"shift_to":1380}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print("ip1 shift now:", d["shift_from"], d["shift_to"])'
echo "-- itinerary status after the shift change --"
curl -s "$D/itineraries" -H "Authorization: Bearer $SCHED" \
  | python3 -c 'import sys,json; print([(i["id"][:18], i["status"]) for i in json.load(sys.stdin)["itineraries"]])'
echo "-- a stale confirmation is refused --"
curl -s -X POST "$BASE/respondent/surveys/$SURVEY/days/$DAY/confirm" \
  -H "Authorization: Bearer tok-r-b1" | j

echo "== 8. coordination view + replan: confirmed times kept where coverable =="
curl -s "$D/coordination" -H "Authorization: Bearer $SCHED" | j
ITIN2=$(curl -s -X POST "$D/itineraries/generate" -H "Authorization: Bearer $SCHED")
echo "$ITIN2" | python3 -c '
import sys, json
p = json.load(sys.stdin)["plan"]
print("summary:", p["summary"])
print("assignments:", [(a["respondent_id"], a["start_min"], a["interviewer_id"], a["interpreter_id"]) for a in p["assignments"]])
print("understaffed_confirmed:", [(u["respondent_id"], u["start_min"], u["reason"], u["missing_roles"]) for u in p["unstaffed_confirmed"]])
print("unscheduled_pending:", [u["respondent_id"] for u in p["unscheduled_pending"]])
'
ITIN2_ID=$(echo "$ITIN2" | python3 -c 'import sys,json; print(json.load(sys.stdin)["id"])')
curl -s -X POST "$BASE/scheduler/itineraries/$ITIN2_ID/activate" \
  -H "Authorization: Bearer $SCHED" >/dev/null && echo "itinerary 2 active"
echo "-- confirmed appointments remain queryable (including old invalid plan refs) --"
curl -s "$BASE/scheduler/surveys/$SURVEY/confirmed-appointments?date=$DAY" \
  -H "Authorization: Bearer $SCHED" \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print("count:", d["count"]); [print(" ", a["respondent_id"], a["confirmed_start"], a["confirmed_on_itinerary"]["status"]) for a in d["appointments"]]'

echo "== 9. cross-area interpreter cannot make r-cross in time =="
# Lengthen B->A to 90 minutes: the B-based ip2 cannot reach the 09:00 slot.
curl -s -X PUT "$D/travel" -H "Authorization: Bearer $SCHED" \
  -H 'Content-Type: application/json' \
  -d '{"from_area":"B","to_area":"A","travel_min":90}' >/dev/null
ITIN3=$(curl -s -X POST "$D/itineraries/generate" -H "Authorization: Bearer $SCHED")
echo "$ITIN3" | python3 -c '
import sys, json
u = [x for x in json.load(sys.stdin)["plan"]["unstaffed_confirmed"] if x["respondent_id"]=="r-cross"]
print("r-cross understaffed entry:", u[0] if u else "NOT FOUND")
'
echo "walkthrough complete"
