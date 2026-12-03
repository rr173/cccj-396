"""HTTP-level scheduling tests: real server, RBAC, confirmations, restart."""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.demo import Client  # noqa: E402
from service.scheduling import SchedulingStore  # noqa: E402
from service.server import create_server  # noqa: E402
from service.store import Store  # noqa: E402

ADMIN = "sched-admin-token"
DAY = "2026-12-10"
SURVEY = "S1"
BASE_DAY = f"/scheduler/surveys/{SURVEY}/days/{DAY}"


class SchedulingApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sched-api-test-")
        self.store = Store(self.tmp)
        self.sch = SchedulingStore(self.store.db_path)
        self.httpd = create_server(self.store, "127.0.0.1", 0, ADMIN,
                                   scheduling=self.sch)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.c = Client(f"http://127.0.0.1:{self.port}")
        self.tokens: dict[str, str] = {}
        self._bootstrap()

    def tearDown(self) -> None:
        for httpd in (getattr(self, "httpd2", None), self.httpd):
            if httpd is None:
                continue
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _bootstrap(self) -> None:
        r = self.c.request("POST", "/admin/surveys", token=ADMIN,
                           json_body={"id": SURVEY, "title": "sched survey"})
        self.assertEqual(r.status, 201, r.text())
        for aid, role in [
                ("sch1", "scheduler"),
                ("iv1", "agent"), ("iv2", "agent"), ("iv3", "agent"),
                ("ip1", "staff"), ("ip2", "staff"),
                ("r1", "respondent"), ("r2", "respondent"),
                ("r3", "respondent"), ("st1", "staff")]:
            r = self.c.request("POST", "/admin/actors", token=ADMIN,
                               json_body={"id": aid, "role": role,
                                          "display_name": aid,
                                          "token": f"tok-{aid}"})
            self.assertEqual(r.status, 201, r.text())
            self.tokens[aid] = r.json()["token"]

    def sched(self, method: str, path: str, body: dict | None = None):
        return self.c.request(method, path, token=self.tokens["sch1"],
                              json_body=body)

    def respondent(self, rid: str, method: str, path: str,
                   body: dict | None = None):
        return self.c.request(method, path, token=self.tokens[rid],
                              json_body=body)

    def _register_world(self) -> None:
        # Two Uyghur visits (A and B) and one plain visit.
        self.assertEqual(self.sched(
            "POST", f"{BASE_DAY}/requests",
            {"respondent_id": "r1", "area": "A", "avail_from": 8 * 60,
             "avail_to": 12 * 60, "duration_min": 60,
             "interpreter_required": True, "language": "uyghur"}).status, 201)
        self.assertEqual(self.sched(
            "POST", f"{BASE_DAY}/requests",
            {"respondent_id": "r2", "area": "B", "avail_from": 8 * 60,
             "avail_to": 12 * 60, "duration_min": 60,
             "interpreter_required": True, "language": "uyghur"}).status, 201)
        self.assertEqual(self.sched(
            "POST", f"{BASE_DAY}/requests",
            {"respondent_id": "r3", "area": "A", "avail_from": 13 * 60,
             "avail_to": 17 * 60, "duration_min": 30}).status, 201)
        self.assertEqual(self.sched(
            "PUT", f"{BASE_DAY}/travel",
            {"from_area": "A", "to_area": "B", "travel_min": 30}).status, 200)
        self.assertEqual(self.sched(
            "PUT", f"{BASE_DAY}/travel",
            {"from_area": "B", "to_area": "A", "travel_min": 45}).status, 200)
        for pid, role, kwargs in [
                ("iv1", "interviewer", {}),
                ("iv2", "interviewer",
                 {"start_area": "B", "end_area": "B"}),
                ("iv3", "interviewer", {}),
                ("ip1", "interpreter", {"languages": ["uyghur"]}),
                ("ip2", "interpreter",
                 {"start_area": "B", "end_area": "B",
                  "shift_from": 8 * 60, "shift_to": 18 * 60,
                  "languages": ["kazakh"]})]:
            body = {"person_id": pid, "role": role,
                    "shift_from": 8 * 60, "shift_to": 18 * 60,
                    "start_area": "A", "end_area": "A"}
            body.update(kwargs)
            r = self.sched("POST", f"{BASE_DAY}/shifts", body)
            self.assertEqual(r.status, 201, r.text())

    def _generate_and_activate(self) -> dict:
        r = self.sched("POST", f"{BASE_DAY}/itineraries/generate")
        self.assertEqual(r.status, 201, r.text())
        itin = r.json()
        self.assertEqual(itin["status"], "draft")
        r2 = self.sched("POST", f"/scheduler/itineraries/{itin['id']}/activate")
        self.assertEqual(r2.status, 200, r2.text())
        self.assertEqual(r2.json()["status"], "active")
        return itin

    # ------------------------------------------------------------------- RBAC
    def test_role_enforcement_on_scheduling_endpoints(self) -> None:
        # Unauthenticated.
        self.assertEqual(self.c.request(
            "GET", f"{BASE_DAY}/requests").status, 401)
        # Staff/respondent/agent cannot reach scheduler endpoints.
        for rid in ("st1", "r1", "iv1"):
            self.assertEqual(self.c.request(
                "GET", f"{BASE_DAY}/requests",
                token=self.tokens[rid]).status, 403)
        # Admin token is not the scheduler role either.
        self.assertEqual(self.c.request(
            "GET", f"{BASE_DAY}/requests", token=ADMIN).status, 403)
        # A scheduler cannot use a respondent endpoint.
        self.assertEqual(self.c.request(
            "GET", f"/respondent/surveys/{SURVEY}/days/{DAY}/arrangement",
            token=self.tokens["sch1"]).status, 403)

    # -------------------------------------------------------------- happy path
    def test_plan_confirm_and_respondent_view(self) -> None:
        self._register_world()
        self._generate_and_activate()
        view = self.respondent(
            "r1", "GET",
            f"/respondent/surveys/{SURVEY}/days/{DAY}/arrangement")
        self.assertEqual(view.status, 200)
        payload = view.json()
        self.assertIsNotNone(payload["arrangement"])
        self.assertEqual(payload["request"]["status"], "pending")

        ok = self.respondent(
            "r1", "POST",
            f"/respondent/surveys/{SURVEY}/days/{DAY}/confirm")
        self.assertEqual(ok.status, 200)
        self.assertEqual(ok.json()["status"], "confirmed")
        # The respondent only sees their own arrangement.
        other = self.respondent(
            "r2", "GET",
            f"/respondent/surveys/{SURVEY}/days/{DAY}/arrangement")
        self.assertEqual(other.json()["respondent_id"], "r2")

    def test_interpreter_shift_change_forces_replan(self) -> None:
        self._register_world()
        itin1 = self._generate_and_activate()
        for rid in ("r1", "r2", "r3"):
            r = self.respondent(
                rid, "POST",
                f"/respondent/surveys/{SURVEY}/days/{DAY}/confirm")
            self.assertEqual(r.status, 200, r.text())
        locked = {
            r["respondent_id"]: r["confirmed_start"]
            for r in self.sched("GET", f"{BASE_DAY}/requests").json()["requests"]}

        # Interpreter ip1 moves to a late shift that cannot cover any visit.
        shifts = self.sched("GET", f"{BASE_DAY}/shifts").json()["shifts"]
        ip1 = next(s for s in shifts if s["person_id"] == "ip1")
        changed = self.sched("PUT", f"/scheduler/shifts/{ip1['id']}",
                             {"shift_from": 23 * 60, "shift_to": 24 * 60})
        self.assertEqual(changed.status, 200)

        # The old itinerary is now invalid and cannot take confirmations.
        listings = self.sched("GET", f"{BASE_DAY}/itineraries").json()
        self.assertEqual(listings["itineraries"][0]["status"], "invalid")
        stale = self.respondent(
            "r3", "POST",
            f"/respondent/surveys/{SURVEY}/days/{DAY}/confirm")
        self.assertEqual(stale.status, 409)
        self.assertEqual(stale.json()["error"]["code"], "NO_ACTIVE_ITINERARY")

        # Coordination view shows which confirmed households still need work.
        coord = self.sched("GET", f"{BASE_DAY}/coordination").json()
        understaffed = {u["respondent_id"]: u for u in
                        coord["understaffed_confirmed"]}
        # With no active itinerary right now every confirmed visit is listed;
        # the two Uyghur visits specifically lack any qualified interpreter.
        self.assertIn("r1", understaffed)
        self.assertIn("r2", understaffed)
        self.assertIn("interpreter", understaffed["r1"]["missing_roles"])
        self.assertIn("interpreter", understaffed["r2"]["missing_roles"])

        # Replan: the two Uyghur confirmed appointments lack a qualified
        # interpreter and keep their original times; r3 (no interpreter) is
        # still served by the dedicated third interviewer.
        itin2 = self.sched("POST", f"{BASE_DAY}/itineraries/generate").json()
        summary = itin2["plan"]["summary"]
        self.assertEqual(summary["served_confirmed"], 1)
        served = {a["respondent_id"] for a in itin2["plan"]["assignments"]}
        self.assertEqual(served, {"r3"})
        unstaffed = {u["respondent_id"]: u for u in
                     itin2["plan"]["unstaffed_confirmed"]}
        self.assertEqual(set(unstaffed), {"r1", "r2"})
        self.assertEqual(unstaffed["r1"]["start_min"], locked["r1"])
        self.assertEqual(unstaffed["r2"]["start_min"], locked["r2"])
        self.sched("POST", f"/scheduler/itineraries/{itin2['id']}/activate")

        # Confirmed appointments remain queryable, including on old itineraries.
        appts = self.sched(
            "GET", f"/scheduler/surveys/{SURVEY}/confirmed-appointments").json()
        self.assertEqual(appts["count"], 3)
        statuses = {a["respondent_id"]: a["confirmed_on_itinerary"]["status"]
                    for a in appts["appointments"]}
        self.assertEqual(statuses["r1"], "invalid")

    def test_cross_area_too_late_is_reported_as_understaffed(self) -> None:
        # One B-based interpreter who cannot reach an A visit in time.
        self.assertEqual(self.sched(
            "POST", f"{BASE_DAY}/requests",
            {"respondent_id": "r1", "area": "A", "avail_from": 9 * 60,
             "avail_to": 10 * 60, "duration_min": 60,
             "interpreter_required": True,
             "language": "uyghur"}).status, 201)
        # Long A<->B drives make the cross-area trip impossible inside the
        # availability window.
        self.sched("PUT", f"{BASE_DAY}/travel",
                   {"from_area": "B", "to_area": "A", "travel_min": 90})
        self.sched("PUT", f"{BASE_DAY}/travel",
                   {"from_area": "A", "to_area": "B", "travel_min": 90})
        self.sched("POST", f"{BASE_DAY}/shifts",
                   {"person_id": "iv1", "role": "interviewer",
                    "shift_from": 8 * 60, "shift_to": 18 * 60,
                    "start_area": "A", "end_area": "A"})
        self.sched("POST", f"{BASE_DAY}/shifts",
                   {"person_id": "ip1", "role": "interpreter",
                    "shift_from": 8 * 60, "shift_to": 18 * 60,
                    "start_area": "B", "end_area": "B",
                    "languages": ["uyghur"]})
        itin = self.sched("POST",
                          f"{BASE_DAY}/itineraries/generate").json()
        # No assignment possible; the pending request is unscheduled.
        self.assertEqual(itin["plan"]["summary"]["served_total"], 0)
        self.assertEqual(
          itin["plan"]["unscheduled_pending"][0]["respondent_id"], "r1")

        # After the dispatcher later confirms a different feasible arrangement
        # and a travel change breaks it, the same condition surfaces as an
        # understaffed *confirmed* appointment keeping its time.
        self.sched("PUT", f"{BASE_DAY}/travel",
                   {"from_area": "B", "to_area": "A", "travel_min": 10})
        self.sched("PUT", f"{BASE_DAY}/travel",
                   {"from_area": "A", "to_area": "B", "travel_min": 10})
        itin2 = self.sched("POST",
                           f"{BASE_DAY}/itineraries/generate").json()
        self.assertEqual(itin2["plan"]["summary"]["served_total"], 1)
        self.sched("POST", f"/scheduler/itineraries/{itin2['id']}/activate")
        self.assertEqual(self.respondent(
            "r1", "POST",
            f"/respondent/surveys/{SURVEY}/days/{DAY}/confirm").status, 200)
        locked = next(r for r in self.sched(
            "GET", f"{BASE_DAY}/requests").json()["requests"]
            if r["respondent_id"] == "r1")["confirmed_start"]
        # Break the B->A direction again.
        self.sched("PUT", f"{BASE_DAY}/travel",
                   {"from_area": "B", "to_area": "A", "travel_min": 90})
        itin3 = self.sched("POST",
                           f"{BASE_DAY}/itineraries/generate").json()
        unstaffed = itin3["plan"]["unstaffed_confirmed"]
        self.assertEqual(len(unstaffed), 1)
        self.assertEqual(unstaffed[0]["respondent_id"], "r1")
        self.assertEqual(unstaffed[0]["start_min"], locked)
        coord = self.sched("GET", f"{BASE_DAY}/coordination").json()
        self.assertEqual(
            coord["understaffed_confirmed"][0]["missing_roles"],
            ["interpreter"])

    def test_restart_distinguishes_confirmed_and_active_itinerary(self) -> None:
        self._register_world()
        itin = self._generate_and_activate()
        self.respondent("r1", "POST",
                        f"/respondent/surveys/{SURVEY}/days/{DAY}/confirm")

        self.httpd.shutdown()
        self.httpd.server_close()
        store2 = Store(self.tmp)
        sch2 = SchedulingStore(store2.db_path)
        self.httpd2 = create_server(store2, "127.0.0.1", 0, ADMIN,
                                    scheduling=sch2)
        thread2 = threading.Thread(target=self.httpd2.serve_forever, daemon=True)
        thread2.start()
        c2 = Client(f"http://127.0.0.1:{self.httpd2.server_address[1]}")

        active = c2.request("GET", f"{BASE_DAY}/itineraries",
                            token=self.tokens["sch1"]).json()
        self.assertEqual(active["itineraries"][0]["status"], "active")
        appts = c2.request(
            "GET", f"/scheduler/surveys/{SURVEY}/confirmed-appointments",
            token=self.tokens["sch1"]).json()
        self.assertEqual(appts["count"], 1)
        view = c2.request(
            "GET", f"/respondent/surveys/{SURVEY}/days/{DAY}/arrangement",
            token=self.tokens["r1"]).json()
        self.assertEqual(view["request"]["status"], "confirmed")
        self.assertEqual(view["active_itinerary_id"], itin["id"])

    def test_staff_replacement_over_http(self) -> None:
        self._register_world()
        itin = self._generate_and_activate()
        entry = itin["entries"][0]
        # Replacing the interpreter with a non-interpreter is rejected.
        bad = self.sched(
            "POST",
            f"/scheduler/itineraries/{itin['id']}/entries/"
            f"{entry['request_id']}/replace-staff",
            {"interpreter_id": "iv1"})
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.json()["error"]["code"], "ROLE_MISMATCH")


if __name__ == "__main__":
    unittest.main()
