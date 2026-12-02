#!/usr/bin/env bash
# Manual curl walkthrough for privacy-reviewed ballot publication.
# Bootstraps a fresh server, registers a binary question, drives respondent
# submissions/withdrawal, and shows a publication accepted, a replay, and a
# privacy-review refusal with the forced-version reason.
#
#   bash scripts/ballot_curl_walkthrough.sh
#   DATA_DIR=/tmp/ballot-curl PORT=18093 bash scripts/ballot_curl_walkthrough.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export PYTHONPATH="$ROOT"

DATA_DIR="${DATA_DIR:-$ROOT/runs/ballot-curl}"
PORT="${PORT:-18093}"
ADMIN_TOKEN="${SURVEY_ADMIN_TOKEN:-admin-dev-token}"
BASE="http://127.0.0.1:${PORT}"

rm -rf "$DATA_DIR"

python3 -m service.server --data-dir "$DATA_DIR" --port "$PORT" \
  --admin-token "$ADMIN_TOKEN" >"$DATA_DIR-server.log" 2>&1 &
SRV_PID=$!
trap 'kill "$SRV_PID" 2>/dev/null || true' EXIT

curl -s --retry 30 --retry-connrefused --retry-delay 0 --retry-max-time 15 \
  "$BASE/health" >/dev/null && echo "server healthy"

SURVEY="SURV-CURL"
QUESTION="q1"

echo "== 1. admin creates a survey and four respondent actors + a staff actor =="
curl -s -X POST "$BASE/admin/surveys" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"id\":\"$SURVEY\",\"title\":\"curl ballot survey\"}" | python3 -m json.tool
for rid in r1 r2 r3 r4; do
  curl -s -X POST "$BASE/admin/actors" -H "Authorization: Bearer $ADMIN_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"id\":\"$rid\",\"role\":\"respondent\",\"display_name\":\"$rid\",\"token\":\"tok-$rid\"}" >/dev/null
done
STAFF_TOKEN="tok-staff"
curl -s -X POST "$BASE/admin/actors" -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"id\":\"st1\",\"role\":\"staff\",\"display_name\":\"staff\",\"token\":\"$STAFF_TOKEN\"}" >/dev/null
echo "actors ready"

echo "== 2. admin registers one binary question with the participant list =="
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d "{\"question_id\":\"$QUESTION\",\"question_text\":\"赞成提案吗？\",\"respondent_ids\":[\"r1\",\"r2\",\"r3\",\"r4\"]}" \
  | python3 -m json.tool

answer() {  # $1=respondent $2=answer(0|1) $3=submission_id
  curl -s -X POST "$BASE/respondent/surveys/$SURVEY/ballot-questions/$QUESTION/answer" \
    -H "Authorization: Bearer tok-$1" -H 'Content-Type: application/json' \
    -d "{\"answer\":$2,\"submission_id\":\"$3\"}"
}

echo "== 3. respondents submit answers; each deliberate submission gets a new version =="
V1="$(answer r1 1 sub-r1-1 | python3 -c 'import sys,json; print(json.load(sys.stdin)["version_id"])')"
answer r2 0 sub-r2-1 >/dev/null
answer r3 0 sub-r3-1 >/dev/null
answer r4 1 sub-r4-1 >/dev/null
echo "r1 first version: $V1"
echo "-- resend the SAME submission id with the same answer returns the original version --"
answer r1 1 sub-r1-1 | python3 -m json.tool
echo "-- the same id with a DIFFERENT answer is a 409 conflict --"
answer r1 0 sub-r1-1 | python3 -m json.tool

echo "== 4. a mixed group publication passes the privacy review =="
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions/$QUESTION/publications" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication_id":"PUB-1","members":["r1","r2","r3","r4"]}' | python3 -m json.tool

echo "== 5. replaying the same publication id + members returns the stored result =="
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions/$QUESTION/publications" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication_id":"PUB-1","members":["r1","r2","r3","r4"]}' \
  | python3 -c 'import sys,json; d=json.load(sys.stdin); print("replayed =", d["replayed"], "yes =", d["yes_count"])'

echo "== 6. two safe-alone pairs, then a third record that would force an answer =="
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions/$QUESTION/publications" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication_id":"PUB-A","members":["r1","r2"]}' | python3 -m json.tool
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions/$QUESTION/publications" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication_id":"PUB-B","members":["r1","r3"]}' | python3 -m json.tool
echo "-- PUB-C on (r2,r3), both currently 0, would force r1's version to 1: refused --"
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions/$QUESTION/publications" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication_id":"PUB-C","members":["r2","r3"]}' | python3 -m json.tool

echo "== 7. staff sees only version ids and the count, never an individual answer =="
curl -s -H "Authorization: Bearer $STAFF_TOKEN" "$BASE/staff/ballot-publications/PUB-1" \
  | python3 -m json.tool
echo "-- the admin token is rejected on the staff endpoint --"
curl -s -o /dev/null -w "admin->staff HTTP %{http_code}\n" \
  -H "Authorization: Bearer $ADMIN_TOKEN" "$BASE/staff/ballot-publications"

echo "== 8. r1 withdraws; a release using r1 is refused, then r1 re-answers =="
curl -s -X DELETE "$BASE/respondent/surveys/$SURVEY/ballot-questions/$QUESTION/answer" \
  -H "Authorization: Bearer tok-r1" -H 'Content-Type: application/json' \
  -d '{"reason":"curl withdrawal"}' | python3 -m json.tool
curl -s -X POST "$BASE/admin/surveys/$SURVEY/ballot-questions/$QUESTION/publications" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  -d '{"publication_id":"PUB-WITHDRAWN","members":["r1","r2"]}' | python3 -m json.tool
V2="$(answer r1 1 sub-r1-2 | python3 -c 'import sys,json; print(json.load(sys.stdin)["version_id"])')"
echo "r1 new version after re-answer: $V2 (old $V1 stays in PUB-1 history)"
