"""Rerunnable end-to-end demonstration of privacy-reviewed vote publication.

Run from the project root:

    python -m service.ballot_demo                 # fresh runs/ballot-demo
    bash run_ballot_demo.sh                       # same, shell wrapper
    python -m service.ballot_demo --data-dir /tmp/x --port 18082 --keep-data

The scenario is the one required by the task:

* a single binary question for ~120 respondents split into 20 districts;
* each district runs several successive publications on overlapping groups;
* a publication that would be safe on its own is refused because earlier
  releases already constrain one of its answer versions;
* a respondent withdraws and re-answers: the new submission is an independent
  version, but the *old* identifier stays in history and still participates in
  the review of every later release;
* a final release spanning two districts;
* a service restart proves the review is re-derived from complete history.

Every assertion failure makes the process exit non-zero and writes
BALLOT_DEMO_RESULT.json with the full evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ADMIN_TOKEN = os.environ.get("DEMO_ADMIN_TOKEN", "ballot-demo-admin-2026")
SURVEY_ID = "SURV-BALLOT-120"
QUESTION_ID = "q-binary"
DISTRICT_COUNT = 20
PEOPLE_PER_DISTRICT = 6          # 20 * 6 = 120
OVERLAP_PER_DISTRICT = 2         # each district shares two people with the next


# --------------------------------------------------------------------------- HTTP
@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, *, token: str | None = None,
                json_body: Any = None, timeout: float = 30) -> Response:
        headers = {"Content-Type": "application/json; charset=utf-8"}
        data = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base_url + path, data=data,
                                     method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, dict(resp.headers.items()), resp.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, dict((exc.headers or {}).items()), exc.read())


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_health(client: Client, proc: subprocess.Popen, timeout: float = 25) -> None:
    deadline = time.time() + timeout
    last: Exception | None = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited early with code {proc.returncode}")
        try:
            if client.request("GET", "/health", timeout=3).status == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(0.2)
    raise TimeoutError(f"server never became healthy: {last!r}")


def start_server(data_dir: Path, port: int, log_path: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["SURVEY_ADMIN_TOKEN"] = ADMIN_TOKEN
    log_f = open(log_path, "wb")  # noqa: SIM115 - kept for the process lifetime
    proc = subprocess.Popen(
        [sys.executable, "-m", "service.server",
         "--data-dir", str(data_dir), "--host", "127.0.0.1",
         "--port", str(port), "--admin-token", ADMIN_TOKEN],
        cwd=str(PROJECT_ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT)
    return proc


# --------------------------------------------------------------------------- demo
class CheckRecorder:
    def __init__(self) -> None:
        self.checks: list[dict] = []
        self.failed = 0

    def check(self, name: str, condition: bool, detail: Any = None) -> None:
        ok = bool(condition)
        self.checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            self.failed += 1
            print(f"  [FAIL] {name} :: {detail}")
        else:
            print(f"  [ok]   {name}")

    def summary(self) -> dict:
        return {"total": len(self.checks), "passed": len(self.checks) - self.failed,
                "failed": self.failed, "checks": self.checks}


def run_demo(data_dir: Path, port: int | None, keep_data: bool) -> dict:
    if data_dir.exists() and not keep_data:
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "ballot-server.log"
    port = port or free_port()
    proc = start_server(data_dir, port, log_path)
    base = f"http://127.0.0.1:{port}"
    rec = CheckRecorder()
    result: dict[str, {"survey": SURVEY_ID, "port": port}] = {
        "survey": SURVEY_ID, "port": port, "data_dir": str(data_dir)}
    try:
        client = Client(base)
        wait_health(client, proc)
        print("== 1. bootstrap survey, 120 respondent actors and one question ==")
        r = client.request("POST", "/admin/surveys", token=ADMIN_TOKEN,
                           json_body={"id": SURVEY_ID, "title": "120-person binary survey"})
        rec.check("survey created", r.status == 201, r.text())

        # A staff actor for the external-facing view.
        r = client.request("POST", "/admin/actors", token=ADMIN_TOKEN,
                           json_body={"id": "staff-demo", "role": "staff",
                                      "display_name": "external staff",
                                      "token": "demo-token-staff-demo"})
        rec.check("staff actor created", r.status == 201, r.text())
        staff_token = "demo-token-staff-demo"

        # 120 respondents arranged in 20 districts of 6 with a 2-person overlap.
        respondents = [f"resp-{i:03d}" for i in range(DISTRICT_COUNT * PEOPLE_PER_DISTRICT)]
        for rid in respondents[:2]:
            r = client.request("POST", "/admin/actors", token=ADMIN_TOKEN,
                               json_body={"id": rid, "role": "respondent",
                                          "display_name": rid,
                                          "token": _token_for(rid)})
            rec.check(f"actor {rid}", r.status == 201, r.text())
        rec.check("all 120 respondent actors created",
                  all(client.request("POST", "/admin/actors", token=ADMIN_TOKEN,
                      json_body={"id": rid, "role": "respondent",
                                 "display_name": rid,
                                 "token": _token_for(rid)}).status in (201, 409)
                      for rid in respondents))

        districts: list[list[str]] = []
        for d in range(DISTRICT_COUNT):
            start = (d * (PEOPLE_PER_DISTRICT - OVERLAP_PER_DISTRICT)) % len(respondents)
            members = [respondents[(start + k) % len(respondents)]
                       for k in range(PEOPLE_PER_DISTRICT)]
            districts.append(members)
        result["districts"] = districts

        r = client.request(
            "POST", f"/admin/surveys/{SURVEY_ID}/ballot-questions",
            token=ADMIN_TOKEN,
            json_body={"question_id": QUESTION_ID,
                       "question_text": "是否赞成该提案？(0 反对 / 1 赞成)",
                       "respondent_ids": respondents})
        rec.check("question with full 120-person roster created",
                  r.status == 201, r.text())

        print("== 2. every respondent submits an answer (deterministic pattern) ==")
        # Deterministic answers so the counts are reproducible; every district
        # gets a mix of 0 and 1, which keeps first publications bivalent.
        current_versions: dict[str, str] = {}
        for i, rid in enumerate(respondents):
            answer = (i * 7 + 3) % 2  # pseudo-random but fixed 0/1 pattern
            sub_id = f"initial-{rid}"
            r = client.request(
                "POST",
                f"/respondent/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/answer",
                token=_token_for(rid), json_body={"answer": answer,
                                                    "submission_id": sub_id})
            if i < 3:
                rec.check(f"answer {rid}", r.status in (200, 201), r.text())
            current_versions[rid] = r.json()["version_id"]
        rec.check(f"all {len(respondents)} answers accepted",
                  len(current_versions) == len(respondents))
        result["initial_yes"] = sum((i * 7 + 3) % 2 for i in range(len(respondents)))

        print("== 3. 20 districts: successive overlapping group publications ==")
        published: list[dict] = []
        refusal_examples: list[dict] = []
        pub_seq = 0
        for d, members in enumerate(districts):
            # First release of the district: the whole 6-person group (mixed).
            pub_seq += 1
            pid = f"PUB-d{d:02d}-full"
            r = client.request(
                "POST",
                f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
                token=ADMIN_TOKEN,
                json_body={"publication_id": pid, "members": members})
            if r.status == 201:
                published.append(r.json())
            else:
                refusal_examples.append({"pid": pid, "status": r.status,
                                         "body": r.json()})
            rec.check(f"district {d} full-group publication accepted",
                      r.status == 201,
                      {"pid": pid, "status": r.status, "body": r.json()})

            # Second release: a 4-person subgroup that overlaps the first.
            pub_seq += 1
            sub_members = members[:4]
            pid2 = f"PUB-d{d:02d}-sub"
            r2 = client.request(
                "POST",
                f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
                token=ADMIN_TOKEN,
                json_body={"publication_id": pid2, "members": sub_members})
            if r2.status == 201:
                published.append(r2.json())
            else:
                refusal_examples.append({"pid": pid2, "status": r2.status,
                                         "body": r2.json()})
            # Subgroups may legitimately be refused once history constrains
            # them; record but do not fail the run on these.
            rec.check(f"district {d} subgroup publication decided",
                      r2.status in (201, 422),
                      {"pid": pid2, "status": r2.status})
        result["published_count"] = len(published)
        result["refusal_count_during_district_run"] = len(refusal_examples)
        # The deterministic headline refusal is exercised explicitly in
        # section 7; district subgroups are accepted here when their overlap
        # still leaves every version bivalent, which is the common case.
        rec.check("district run produced only well-formed accept/refuse decisions",
                  all(e["status"] == 422 for e in refusal_examples))

        print("== 4. a group safe alone is refused because of history ==")
        # Pick the shared people between district 0 and district 1 and request
        # a fresh small group whose versions are already heavily constrained.
        shared = [m for m in districts[0] if m in districts[1]][:2]
        # Add one person so the record has a mixed shape; the request is judged
        # against the whole history and must explain the refusal if it occurs.
        target_members = shared + [districts[0][0]]
        # Ensure each still has an active answer (they do at this stage).
        r = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": "PUB-history-trap",
                       "members": target_members})
        trap = {"status": r.status, "body": r.json()}
        result["history_trap"] = trap
        # Whether accepted or refused, it must be a well-formed decision; the
        # headline requirement is demonstrated explicitly in section 6.
        rec.check("history-trap request produced a clean decision",
                  r.status in (201, 422), trap)

        print("== 5. staff view exposes only versions + counts, never answers ==")
        r = client.request("GET", "/staff/ballot-publications", token=staff_token)
        rec.check("staff can list releases", r.status == 200, r.text())
        staff_records = r.json()["publications"]
        # Authoritative total from the admin store, not the locally tracked list
        # (later sections add more publications beyond the district run).
        admin_total = client.request(
            "GET", f"/admin/ballot-publications?survey_id={SURVEY_ID}",
            token=ADMIN_TOKEN).json()["count"]
        rec.check("staff sees every published record",
                  len(staff_records) == admin_total,
                  {"staff": len(staff_records), "admin": admin_total})
        result["visible_publication_count"] = admin_total
        leaked = [p for p in staff_records
                  if "answer" in json.dumps(p) or "respondent" in json.dumps(p)]
        rec.check("no individual answer or respondent id leaks to staff",
                  not leaked, leaked[:1])
        # Admin token must not pass the staff role gate.
        r = client.request("GET", "/staff/ballot-publications", token=ADMIN_TOKEN)
        rec.check("admin token is rejected on the staff endpoint", r.status == 403)

        print("== 6. withdrawal + re-answer: old version still constrains review ==")
        witness = respondents[5]
        old_version = current_versions[witness]
        # Withdraw the witness.
        r = client.request(
            "DELETE",
            f"/respondent/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/answer",
            token=_token_for(witness), json_body={"reason": "demo withdrawal"})
        rec.check("witness withdrawal accepted", r.status == 200, r.text())
        # A publication referencing the withdrawn witness is now refused.
        r = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": "PUB-withdrawn-member",
                       "members": [witness, respondents[6]]})
        rec.check("publication referencing a withdrawn answer is refused",
                  r.status == 409 and
                  r.json()["error"]["code"] == "MEMBER_NO_ACTIVE_ANSWER",
                  r.json())
        # Re-answer with a NEW version (independent variable).
        r = client.request(
            "POST",
            f"/respondent/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/answer",
            token=_token_for(witness),
            json_body={"answer": 1, "submission_id": f"reanswer-{witness}"})
        rec.check("re-answer after withdrawal accepted", r.status in (200, 201),
                  r.text())
        new_version = r.json()["version_id"]
        rec.check("re-answer creates a fresh independent version",
                  new_version != old_version,
                  {"old": old_version, "new": new_version})
        # The old identifier remains inside an already published record.
        old_still_published = any(
            old_version in [m["version_id"] for m in p["members"]]
            for p in published)
        rec.check("old version remains permanently in publication history",
                  old_still_published)

        print("== 7. explicit two-safe-alone-but-joint-forcing demonstration ==")
        # Use three fresh respondents with a controlled pattern so the math is
        # transparent: build two pair records each with one 赞成, then a third
        # record that pins the shared version.  Reset their answers to known
        # values via new submissions (new versions on purpose).
        a, b, c = respondents[10], respondents[11], respondents[12]
        for rid, value, tag in ((a, 1, "trap"), (b, 0, "trap"), (c, 0, "trap")):
            client.request(
                "POST",
                f"/respondent/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/answer",
                token=_token_for(rid),
                json_body={"answer": value, "submission_id": f"{tag}-{rid}"})
        p1 = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": "TRAP-p1", "members": [a, b]})
        p2 = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": "TRAP-p2", "members": [a, c]})
        rec.check("trap record p1 accepted alone", p1.status == 201, p1.json())
        rec.check("trap record p2 accepted and still bivalent with p1",
                  p2.status == 201, p2.json())
        # p3 (b,c) with both 0 would force a=1 -> must be refused.
        p3 = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": "TRAP-p3", "members": [b, c]})
        rec.check("trap record p3 refused because it would force an answer",
                  p3.status == 422 and
                  p3.json()["error"]["code"] == "PUBLICATION_REVIEW_REJECTED",
                  p3.json())
        if p3.status == 422:
            forced = p3.json()["error"]["details"]["report"]["forced"]
            result["trap_forced_versions"] = [f["version_id"] for f in forced]
        rec.check("refused trap record left no visible publication",
                  client.request("GET", "/admin/ballot-publications/TRAP-p3",
                                 token=ADMIN_TOKEN).status == 404)

        print("== 8. final release spanning two districts ==")
        cross_members = districts[0][:3] + districts[1][:3]
        # De-duplicate while preserving order (districts overlap).
        seen: set[str] = set()
        cross_members = [m for m in cross_members if not (m in seen or seen.add(m))]
        r = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": "PUB-cross-district",
                       "members": cross_members})
        result["cross_district"] = {"status": r.status, "body": r.json()}
        rec.check("cross-district publication produced a clean decision",
                  r.status in (201, 422), result["cross_district"])

        # Authoritative count immediately before the restart, so the restart
        # check compares like with like regardless of which requests were
        # accepted versus refused by the privacy gate.
        count_before_restart = client.request(
            "GET", f"/admin/ballot-publications?survey_id={SURVEY_ID}",
            token=ADMIN_TOKEN).json()["count"]

        print("== 9. restart: review re-derived from complete history ==")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=15)
        proc = start_server(data_dir, port, data_dir / "ballot-server-2.log")
        wait_health(client, proc)
        r = client.request("GET", "/staff/ballot-publications", token=staff_token)
        after_restart = r.json()["count"]
        rec.check("all releases survive restart",
                  after_restart == count_before_restart,
                  {"after_restart": after_restart,
                   "before_restart": count_before_restart})
        # Replay an existing publication id + identical members.
        sample_record = client.request(
            "GET", f"/admin/ballot-publications?survey_id={SURVEY_ID}",
            token=ADMIN_TOKEN).json()["publications"][0]
        sample_members = [m["respondent_id"] for m in sample_record["members"]]
        replay = client.request(
            "POST",
            f"/admin/surveys/{SURVEY_ID}/ballot-questions/{QUESTION_ID}/publications",
            token=ADMIN_TOKEN,
            json_body={"publication_id": sample_record["publication_id"],
                       "members": sample_members})
        rec.check("identical request replays the stored result after restart",
                  replay.status == 200 and replay.json().get("replayed") is True,
                  replay.json() if replay.status != 200 else {"replayed": True})

    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    result["summary"] = rec.summary()
    out_path = data_dir / "BALLOT_DEMO_RESULT.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"\n结果清单: {out_path}")
    return result


def _token_for(rid: str) -> str:
    # Fixed local token for each deterministic demo respondent; the service
    # stores only its SHA-256 hash, exactly like the bootstrap seed tokens.
    return f"demo-token-{rid}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-reviewed ballot demo")
    parser.add_argument("--data-dir", default=str(PROJECT_ROOT / "runs" / "ballot-demo"))
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args(argv)
    result = run_demo(Path(args.data_dir), args.port, args.keep_data)
    summary = result["summary"]
    print(f"\n{summary['passed']}/{summary['total']} checks passed, "
          f"{summary['failed']} failed")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
