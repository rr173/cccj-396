"""Rerunnable end-to-end demo for daily interview scheduling.

Run from the project root:

    python -m service.scheduling_demo
    bash run_scheduling_demo.sh

The scenario explicitly demonstrates the two situations the task asks for:

1. **Interpreter shift change forces a replan.**  A Uyghur interpreter's
   shift is moved to the evening after households have confirmed their
   appointments.  The active itinerary is invalidated, stale confirmations
   are refused, the replan keeps every still-coverable confirmed appointment
   at its original time, and the households that lost their interpreter are
   listed (with the missing role) for coordination.
2. **One interpreter cannot make a cross-area visit in time.**  A B-based
   interpreter faces a long B->A drive and cannot reach an A-area household
   inside its availability window; the appointment is reported as an
   understaffed confirmed appointment that keeps its original time and can be
   re-coordinated once a closer interpreter shift is registered.

The demo also covers: 15-minute grid starts, directional (asymmetric) travel,
first/last/inter-visit drive legs, respondent confirmation and cancellation,
staff replacement, restart persistence, and the distinction between
invalidated itineraries and queryable confirmed appointments.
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
ADMIN_TOKEN = os.environ.get("DEMO_ADMIN_TOKEN", "scheduling-demo-admin-2026")
SURVEY_ID = "SURV-SCHED-1"
DAY = "2026-12-10"
BASE_DAY = f"/scheduler/surveys/{SURVEY_ID}/days/{DAY}"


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
    log_f = open(log_path, "wb")  # noqa: SIM115
    return subprocess.Popen(
        [sys.executable, "-m", "service.server",
         "--data-dir", str(data_dir), "--host", "127.0.0.1",
         "--port", str(port), "--admin-token", ADMIN_TOKEN],
        cwd=str(PROJECT_ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT)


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


def hhmm(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def run_demo(data_dir: Path, port: int | None, keep_data: bool) -> dict:
    if data_dir.exists() and not keep_data:
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path = data_dir / "scheduling-server.log"
    port = port or free_port()
    proc = start_server(data_dir, port, log_path)
    base = f"http://127.0.0.1:{port}"
    c = Client(base)
    rec = CheckRecorder()
    result: dict[str, {"survey_id": SURVEY_ID, "plan_date": DAY}] = {
        "survey_id": SURVEY_ID, "plan_date": DAY}
    tokens: dict[str, str] = {}

    def expect(method: str, path: str, token: str, body: dict | None,
               status: int, label: str) -> dict:
        r = c.request(method, path, token=token, json_body=body)
        rec.check(f"{label} -> HTTP {status}", r.status == status,
                  None if r.status == status else r.text())
        return r.json()

    try:
        wait_health(c, proc)

        # ------------------------------------------------------------ 1. setup
        print("== 1. bootstrap survey, scheduler, staff and respondents ==")
        expect("POST", "/admin/surveys", ADMIN_TOKEN,
               {"id": SURVEY_ID, "title": "社区入户访谈日排班"}, 201, "create survey")
        actors = [
            ("sch1", "scheduler"),
            ("iv1", "agent"), ("iv2", "agent"), ("iv3", "agent"),
            ("ip1", "staff"), ("ip2", "staff"),
            ("r-a1", "respondent"), ("r-a2", "respondent"),
            ("r-b1", "respondent"), ("r-cross", "respondent"),
        ]
        for aid, role in actors:
            out = expect("POST", "/admin/actors", ADMIN_TOKEN,
                         {"id": aid, "role": role, "display_name": aid,
                          "token": f"tok-{aid}"}, 201, f"actor {aid}")
            tokens[aid] = out["token"]
        sch = tokens["sch1"]

        # RBAC: the scheduler role is distinct from admin/staff/respondent.
        denied = c.request("GET", f"{BASE_DAY}/requests", token=ADMIN_TOKEN)
        rec.check("admin token cannot use scheduler endpoints",
                  denied.status == 403, denied.status)
        denied2 = c.request(
            "GET", f"/respondent/surveys/{SURVEY_ID}/days/{DAY}/arrangement",
            token=sch)
        rec.check("scheduler token cannot use respondent endpoints",
                  denied2.status == 403, denied2.status)

        # ------------------------------------------------- 2. requests & travel
        print("== 2. register interview requests and directional travel ==")
        requests_body = [
            ("r-a1", "A", 8 * 60, 12 * 60, 60, True, "uyghur"),
            ("r-a2", "A", 8 * 60, 12 * 60, 60, True, "uyghur"),
            ("r-b1", "B", 8 * 60, 12 * 60, 60, False, None),
            # Tight window: the only grid-aligned 30-minute slot starts 09:00;
            # a B-based interpreter facing a 90-minute B->A drive cannot make it.
            ("r-cross", "A", 9 * 60, 9 * 60 + 60, 30, True, "uyghur"),
        ]
        for rid, area, a, b, dur, ip, lang in requests_body:
            expect("POST", f"{BASE_DAY}/requests", sch,
                   {"respondent_id": rid, "area": area, "avail_from": a,
                    "avail_to": b, "duration_min": dur,
                    "interpreter_required": ip, "language": lang},
                   201, f"request {rid}")
        # Duplicate respondent/day request is rejected.
        dup = c.request("POST", f"{BASE_DAY}/requests", token=sch,
                        json_body={"respondent_id": "r-a1", "area": "A",
                                   "avail_from": 8 * 60, "avail_to": 12 * 60,
                                   "duration_min": 60})
        rec.check("one request per respondent per survey/day",
                  dup.status == 409 and
                  dup.json()["error"]["code"] == "REQUEST_EXISTS",
                  dup.status)
        # Asymmetric legs: A->B 30, B->A 45 (and a long B->A used later).
        expect("PUT", f"{BASE_DAY}/travel", sch,
               {"from_area": "A", "to_area": "B", "travel_min": 30},
               200, "travel A->B 30")
        expect("PUT", f"{BASE_DAY}/travel", sch,
               {"from_area": "B", "to_area": "A", "travel_min": 45},
               200, "travel B->A 45")

        # ------------------------------------------------------------- 3. shifts
        print("== 3. register interviewer/interpreter shifts ==")
        shifts_body = [
            ("iv1", "interviewer", 8 * 60, 18 * 60, "A", "A", None),
            ("iv2", "interviewer", 8 * 60, 18 * 60, "B", "B", None),
            ("iv3", "interviewer", 8 * 60, 18 * 60, "A", "A", None),
            ("ip1", "interpreter", 8 * 60, 18 * 60, "A", "A", ["uyghur"]),
            # B-based Uyghur interpreter: the cross-area case.
            ("ip2", "interpreter", 8 * 60, 18 * 60, "B", "B", ["uyghur"]),
        ]
        for pid, role, a, b, sa, ea, langs in shifts_body:
            expect("POST", f"{BASE_DAY}/shifts", sch,
                   {"person_id": pid, "role": role, "shift_from": a,
                    "shift_to": b, "start_area": sa, "end_area": ea,
                    "languages": langs}, 201, f"shift {pid}")

        # ------------------------------------------------- 4. first itinerary
        print("== 4. generate and activate the first itinerary ==")
        itin1 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "generate itinerary 1")
        plan1 = itin1["plan"]
        rec.check("all four requests are placed initially",
                  plan1["summary"]["served_total"] == 4, plan1["summary"])
        # Every start is on a 15-minute grid.
        grid_ok = all(a["start_min"] % 15 == 0 for a in plan1["assignments"])
        rec.check("every interview starts on a 15-minute grid", grid_ok)
        # Person itineraries expose the ordered sequence.
        persons = {p["person_id"]: p["order"] for p in plan1["person_itineraries"]}
        rec.check("each working person has an ordered visit list",
                  all(isinstance(v, list) for v in persons.values()))
        expect("POST", f"/scheduler/itineraries/{itin1['id']}/activate", sch,
               None, 200, "activate itinerary 1")

        # --------------------------------------------- 5. respondent confirmation
        print("== 5. respondents view and confirm their arrangements ==")
        locked: dict[str, int] = {}
        for rid, *_ in requests_body:
            view = c.request(
                "GET", f"/respondent/surveys/{SURVEY_ID}/days/{DAY}/arrangement",
                token=tokens[rid])
            rec.check(f"{rid} sees an active arrangement",
                      view.json()["arrangement"] is not None)
            conf = c.request(
                "POST", f"/respondent/surveys/{SURVEY_ID}/days/{DAY}/confirm",
                token=tokens[rid])
            rec.check(f"{rid} confirms the visible start time",
                      conf.status == 200 and conf.json()["status"] == "confirmed",
                      conf.text())
            locked[rid] = conf.json()["confirmed_start"]
        rec.check("all four appointments are confirmed",
                  len(locked) == 4, locked)

        # ------------------------------- 6. scenario A: interpreter shift change
        print("== 6. scenario A: Uyghur interpreter ip1 changes shift ==")
        ip1_shift = next(s for s in c.request(
            "GET", f"{BASE_DAY}/shifts", token=sch).json()["shifts"]
            if s["person_id"] == "ip1")
        expect("PUT", f"/scheduler/shifts/{ip1_shift['id']}", sch,
               {"shift_from": 20 * 60, "shift_to": 23 * 60},
               200, "move ip1 shift to evening")
        listings = c.request("GET", f"{BASE_DAY}/itineraries", token=sch).json()
        rec.check("the active itinerary is invalidated by the shift change",
                  all(i["status"] == "invalid" for i in listings["itineraries"]),
                  [(i["id"], i["status"]) for i in listings["itineraries"]])
        # An invalid itinerary cannot accept a new confirmation.
        stale = c.request(
            "POST", f"/respondent/surveys/{SURVEY_ID}/days/{DAY}/confirm",
            token=tokens["r-b1"])
        rec.check("stale itinerary rejects a new confirmation",
                  stale.status == 409 and
                  stale.json()["error"]["code"] == "NO_ACTIVE_ITINERARY",
                  stale.status)
        # The old invalid itinerary cannot be re-activated.
        bad_activate = c.request(
            "POST", f"/scheduler/itineraries/{itin1['id']}/activate", token=sch)
        rec.check("invalidated itinerary cannot be activated",
                  bad_activate.status == 409 and
                  bad_activate.json()["error"]["code"] == "ITINERARY_INVALID",
                  bad_activate.status)

        coord = c.request("GET", f"{BASE_DAY}/coordination", token=sch).json()
        rec.check("coordination view lists households needing work",
                  len(coord["understaffed_confirmed"]) >= 1,
                  [(u["respondent_id"], u["missing_roles"])
                   for u in coord["understaffed_confirmed"]])

        itin2 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "generate itinerary 2 (replan)")
        plan2 = itin2["plan"]
        # Confirmed appointments that remain staffable keep their exact time.
        preserved = {a["respondent_id"]: a["start_min"]
                     for a in plan2["assignments"]}
        kept = [rid for rid, start in locked.items()
                if rid in preserved and preserved[rid] == locked[rid]]
        rec.check("replan keeps staffable confirmed appointments at original time",
                  len(kept) == plan2["summary"]["served_confirmed"],
                  {"locked": locked, "preserved": preserved, "kept": kept})
        understaffed = {u["respondent_id"]: u
                        for u in plan2["unstaffed_confirmed"]}
        # Every understaffed household carries an explicit reason; households
        # whose interpreter shift vanished name the missing role, while
        # households that lost out to contention keep the contention reason.
        rec.check("every understaffed household carries an explicit reason",
                  all(u["reason"] for u in understaffed.values()),
                  {rid: u["reason"] for rid, u in understaffed.items()})
        rec.check("the household that lost its interpreter names the role",
                  "r-a1" in understaffed and
                  "interpreter" in understaffed["r-a1"]["missing_roles"],
                  {rid: u["missing_roles"]
                   for rid, u in understaffed.items()})
        # Understaffed confirmed appointments keep their original time.
        rec.check("understaffed confirmed appointments retain original time",
                  all(u["start_min"] == locked[u["respondent_id"]]
                      for u in understaffed.values()),
                  {rid: (u["start_min"], locked[rid])
                   for rid, u in understaffed.items()})
        expect("POST", f"/scheduler/itineraries/{itin2['id']}/activate", sch,
               None, 200, "activate itinerary 2")

        # Confirmed appointments remain queryable even on invalid itineraries.
        appts = c.request(
            "GET", f"/scheduler/surveys/{SURVEY_ID}/confirmed-appointments",
            token=sch).json()
        rec.check("all confirmed appointments remain queryable",
                  appts["count"] == 4, appts["count"])
        old_refs = {a["respondent_id"]: a["confirmed_on_itinerary"]["status"]
                    for a in appts["appointments"]}
        rec.check("old itinerary references are marked invalid",
                  "invalid" in old_refs.values(), old_refs)

        # A replacement interpreter shift makes the households coverable again.
        expect("POST", f"{BASE_DAY}/shifts", sch,
               {"person_id": "ip1", "role": "interpreter",
                "shift_from": 8 * 60, "shift_to": 18 * 60,
                "start_area": "A", "end_area": "A",
                "languages": ["uyghur"]}, 409, "duplicate shift is rejected")
        ip1_row = next(s for s in c.request(
            "GET", f"{BASE_DAY}/shifts", token=sch).json()["shifts"]
            if s["person_id"] == "ip1")
        expect("PUT", f"/scheduler/shifts/{ip1_row['id']}", sch,
               {"shift_from": 8 * 60, "shift_to": 18 * 60},
               200, "restore ip1 daytime shift")
        itin3 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "generate itinerary 3")
        rec.check("households re-coordinated after interpreter returns",
                  itin3["plan"]["summary"]["served_confirmed"] == 4,
                  itin3["plan"]["summary"])

        # ------------------ 7. scenario B: cross-area interpreter too late
        print("== 7. scenario B: cross-area interpreter cannot make it in time ==")
        expect("POST", f"/scheduler/itineraries/{itin3['id']}/activate", sch,
               None, 200, "activate itinerary 3")
        # Remove the A-based interpreter; only the B-based ip2 remains.
        ip1_row = next(s for s in c.request(
            "GET", f"{BASE_DAY}/shifts", token=sch).json()["shifts"]
            if s["person_id"] == "ip1")
        expect("PUT", f"/scheduler/shifts/{ip1_row['id']}", sch,
               {"shift_from": 20 * 60, "shift_to": 23 * 60},
               200, "move ip1 to evening again")
        # Make B->A long enough that ip2 cannot reach r-cross's 09:00 window.
        expect("PUT", f"{BASE_DAY}/travel", sch,
               {"from_area": "B", "to_area": "A", "travel_min": 90},
               200, "lengthen B->A drive to 90 minutes")
        itin4 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "generate itinerary 4 (cross-area)")
        cross = next((u for u in itin4["plan"]["unstaffed_confirmed"]
                      if u["respondent_id"] == "r-cross"), None)
        rec.check("r-cross is understaffed: B interpreter cannot arrive in time",
                  cross is not None and
                  cross["start_min"] == locked["r-cross"] and
                  "interpreter" in cross["missing_roles"],
                  cross)
        print(f"    r-cross 保留原开访 {hhmm(locked['r-cross'])}，"
              f"缺失角色: {cross['missing_roles'] if cross else None}")

        # Register a new A-based interpreter and the visit is coverable again
        # at the same confirmed time (the long B->A leg stays in place).
        expect("POST", "/admin/actors", ADMIN_TOKEN,
               {"id": "ip3", "role": "staff", "display_name": "ip3",
                "token": "tok-ip3"}, 201, "create ip3 actor")
        expect("POST", f"{BASE_DAY}/shifts", sch,
               {"person_id": "ip3", "role": "interpreter",
                "shift_from": 8 * 60, "shift_to": 18 * 60,
                "start_area": "A", "end_area": "A",
                "languages": ["uyghur"]}, 201, "A-based interpreter ip3 shift")
        itin5 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "generate itinerary 5 (rescue)")
        rescued = next((a for a in itin5["plan"]["assignments"]
                        if a["respondent_id"] == "r-cross"), None)
        rec.check("r-cross re-staffed at the same confirmed time",
                  rescued is not None and
                  rescued["start_min"] == locked["r-cross"] and
                  rescued["interpreter_id"] == "ip3",
                  rescued)

        # ------------------------------------------------- 8. staff replacement
        print("== 8. dispatcher replaces attending staff ==")
        expect("POST", f"/scheduler/itineraries/{itin5['id']}/activate", sch,
               None, 200, "activate itinerary 5")
        # A second A-based Uyghur interpreter gives a valid same-area swap.
        # Registering a new shift invalidates the active itinerary, so a fresh
        # plan is generated and activated before editing entries.
        expect("POST", "/admin/actors", ADMIN_TOKEN,
               {"id": "ip4", "role": "staff", "display_name": "ip4",
                "token": "tok-ip4"}, 201, "create ip4 actor")
        expect("POST", f"{BASE_DAY}/shifts", sch,
               {"person_id": "ip4", "role": "interpreter",
                "shift_from": 8 * 60, "shift_to": 18 * 60,
                "start_area": "A", "end_area": "A",
                "languages": ["uyghur"]}, 201, "A-based interpreter ip4 shift")
        itin6 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "regenerate after adding ip4")
        expect("POST", f"/scheduler/itineraries/{itin6['id']}/activate", sch,
               None, 200, "activate fresh itinerary for staff replacement")
        a_entry = next(e for e in itin6["entries"]
                       if e["interpreter_id"] in ("ip3", "ip4"))
        current_ip = next(en for en in itin6["entries"]
                          if en["request_id"] == a_entry["request_id"])["interpreter_id"]
        target_ip = "ip4" if current_ip == "ip3" else "ip3"
        replaced = expect(
            "POST",
            f"/scheduler/itineraries/{itin6['id']}/entries/"
            f"{a_entry['request_id']}/replace-staff",
            sch, {"interpreter_id": target_ip}, 200,
            f"replace interpreter {current_ip}->{target_ip}")
        rec.check("replacement is reflected in the itinerary entries",
                  next(e for e in replaced["entries"]
                       if e["request_id"] == a_entry["request_id"])
                  ["interpreter_id"] == target_ip)
        bad = c.request(
            "POST",
            f"/scheduler/itineraries/{itin6['id']}/entries/"
            f"{a_entry['request_id']}/replace-staff",
            token=sch, json_body={"interviewer_id": "ip2"})
        rec.check("role mismatch on staff replacement is rejected",
                  bad.status == 400 and
                  bad.json()["error"]["code"] == "ROLE_MISMATCH", bad.status)

        # --------------------------------------- 9. cancel confirmation flow
        print("== 9. respondent cancels a confirmation ==")
        cancel = c.request(
            "POST", f"/respondent/surveys/{SURVEY_ID}/days/{DAY}/cancel-confirmation",
            token=tokens["r-b1"], json_body={"reason": "时间需要调整"})
        rec.check("cancellation returns the request to the pending pool",
                  cancel.status == 200 and cancel.json()["status"] == "pending",
                  cancel.text())
        rec.check("cancellation invalidates the active itinerary",
                  c.request("GET", f"{BASE_DAY}/itineraries", token=sch)
                  .json()["itineraries"][-1]["status"] == "invalid")
        itin7 = expect("POST", f"{BASE_DAY}/itineraries/generate", sch,
                       None, 201, "replan after cancellation")
        rec.check("the cancelled request is scheduled again as pending",
                  itin7["plan"]["summary"]["served_pending"] >= 1,
                  itin7["plan"]["summary"])
        expect("POST", f"/scheduler/itineraries/{itin7['id']}/activate", sch,
               None, 200, "activate the post-cancellation itinerary")

        # ------------------------------------------------- 10. restart check
        print("== 10. restart: confirmed appointments vs active itinerary ==")
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        proc2 = start_server(data_dir, port, data_dir / "scheduling-server-2.log")
        try:
            wait_health(c, proc2)
            after = c.request(
                "GET", f"/scheduler/surveys/{SURVEY_ID}/confirmed-appointments",
                token=sch).json()
            rec.check("confirmed appointments survive restart",
                      after["count"] == 3, after["count"])
            active = c.request("GET", f"{BASE_DAY}/itineraries", token=sch).json()
            statuses = {i["id"]: i["status"] for i in active["itineraries"]}
            rec.check("restart still distinguishes active from invalid itineraries",
                      "active" in statuses.values() and
                      "invalid" in statuses.values(), statuses)
            view = c.request(
                "GET", f"/respondent/surveys/{SURVEY_ID}/days/{DAY}/arrangement",
                token=tokens["r-a1"]).json()
            rec.check("respondent still sees confirmed status after restart",
                      view["request"]["status"] == "confirmed")
        finally:
            if proc2.poll() is None:
                proc2.send_signal(signal.SIGTERM)
                try:
                    proc2.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc2.kill()

    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    result["summary"] = rec.summary()
    out_path = data_dir / "SCHEDULING_DEMO_RESULT.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"\n结果清单: {out_path}")
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily scheduling demo")
    parser.add_argument("--data-dir",
                        default=str(PROJECT_ROOT / "runs" / "scheduling-demo"))
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args(argv)
    result = run_demo(Path(args.data_dir), args.port, args.keep_data)
    s = result["summary"]
    print(f"\n{s['passed']}/{s['total']} checks passed, {s['failed']} failed")
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
