"""Store-level tests for the daily scheduling domain (service.scheduling)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.errors import ServiceError  # noqa: E402
from service.scheduling import SchedulingStore  # noqa: E402
from service.store import Store  # noqa: E402

DAY = "2026-12-10"
SURVEY = "S1"


class SchedulingStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="sched-store-test-")
        self.store = Store(self.tmp)
        self.sch = SchedulingStore(self.store.db_path)
        for aid, role in [
                ("sch1", "scheduler"),
                ("iv1", "agent"), ("iv2", "agent"), ("iv3", "agent"),
                ("ip1", "staff"), ("ip2", "staff"), ("ip3", "staff"),
                ("r1", "respondent"), ("r2", "respondent"),
                ("r3", "respondent"), ("r4", "respondent")]:
            self.store.create_actor(role, aid, actor_id=aid, token=f"tok-{aid}")
        self.store.create_survey("scheduling survey", survey_id=SURVEY)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------- validation
    def test_one_request_per_respondent_per_day(self) -> None:
        self._request("r1", "A")
        with self.assertRaises(ServiceError) as ctx:
            self._request("r1", "A")
        self.assertEqual(ctx.exception.code, "REQUEST_EXISTS")

    def test_duration_must_be_positive_integer(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.sch.register_request(
                survey_id=SURVEY, plan_date=DAY, respondent_id="r1",
                area="A", avail_from=8 * 60, avail_to=12 * 60,
                duration_min=0, interpreter_required=False, language=None)
        self.assertEqual(ctx.exception.code, "BAD_DURATION")

    def test_interpreter_request_requires_language(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.sch.register_request(
                survey_id=SURVEY, plan_date=DAY, respondent_id="r1",
                area="A", avail_from=8 * 60, avail_to=12 * 60,
                duration_min=60, interpreter_required=True, language=None)
        self.assertEqual(ctx.exception.code, "BAD_LANGUAGE")

    def test_one_shift_per_person_per_day_and_interpreter_languages(self) -> None:
        self._shift("iv1", "interviewer")
        with self.assertRaises(ServiceError) as ctx:
            self._shift("iv1", "interviewer")
        self.assertEqual(ctx.exception.code, "SHIFT_EXISTS")
        with self.assertRaises(ServiceError) as ctx:
            self.sch.register_shift(
                survey_id=SURVEY, plan_date=DAY, person_id="ip1",
                role="interpreter", shift_from=8 * 60, shift_to=18 * 60,
                start_area="A", end_area="A", languages=[])
        self.assertEqual(ctx.exception.code, "BAD_LANGUAGES")

    def test_unsuitable_actor_role_rejected(self) -> None:
        with self.assertRaises(ServiceError) as ctx:
            self.sch.register_shift(
                survey_id=SURVEY, plan_date=DAY, person_id="r1",
                role="interviewer", shift_from=8 * 60, shift_to=18 * 60,
                start_area="A", end_area="A")
        self.assertEqual(ctx.exception.code, "ACTOR_ROLE_UNSUITABLE")

    def test_travel_is_directional_and_upserted(self) -> None:
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="A", to_area="B", travel_min=30)
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="B", to_area="A", travel_min=45)
        legs = {(t["from_area"], t["to_area"]): t["travel_min"]
                for t in self.sch.list_travel(survey_id=SURVEY, plan_date=DAY)}
        self.assertEqual(legs[("A", "B")], 30)
        self.assertEqual(legs[("B", "A")], 45)
        # Update the A->B direction only.
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="A", to_area="B", travel_min=25)
        self.assertEqual(
            self.sch.get_travel(SURVEY, DAY, "A", "B")["travel_min"], 25)
        self.assertEqual(
            self.sch.get_travel(SURVEY, DAY, "B", "A")["travel_min"], 45)

    # ----------------------------------------------------- plan/invalidate flow
    def _build_small_world(self) -> str:
        self._request("r1", "A", lang="uyghur", ip=True)
        self._request("r2", "B", lang="uyghur", ip=True)
        self._request("r3", "A", a=13 * 60, b=17 * 60, dur=30)
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="A", to_area="B", travel_min=30)
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="B", to_area="A", travel_min=45)
        self._shift("iv1", "interviewer")
        self._shift("iv2", "interviewer", start="B", end="B")
        self._shift("iv3", "interviewer")
        self._shift("ip1", "interpreter", langs=["uyghur"])
        self._shift("ip2", "interpreter", start="B", end="B",
                    a=8 * 60, b=12 * 60, langs=["uyghur"])
        itin = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.assertEqual(itin["plan"]["summary"]["served_total"], 3)
        self.sch.activate_itinerary(itin["id"])
        return itin["id"]

    def test_full_plan_activate_confirm_flow(self) -> None:
        iid = self._build_small_world()
        for rid in ("r1", "r2", "r3"):
            self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id=rid)
        req = next(r for r in self.sch.list_requests(survey_id=SURVEY, plan_date=DAY)
                   if r["respondent_id"] == "r1")
        self.assertEqual(req["status"], "confirmed")
        self.assertIsNotNone(req["confirmed_start"])
        self.assertEqual(req["confirmed_itinerary_id"], iid)
        # Idempotent confirmation.
        again = self.sch.confirm(survey_id=SURVEY, plan_date=DAY,
                                 respondent_id="r1")
        self.assertEqual(again["status"], "confirmed")

    def test_shift_change_invalidates_active_itinerary(self) -> None:
        self._build_small_world()
        ip1 = next(s for s in self.sch.list_shifts(survey_id=SURVEY, plan_date=DAY)
                   if s["person_id"] == "ip1")
        self.sch.update_shift(ip1["id"], shift_from=8 * 60, shift_to=9 * 60)
        self.assertIsNone(self.sch.active_itinerary_id(SURVEY, DAY))
        listings = self.sch.list_itineraries(survey_id=SURVEY, plan_date=DAY)
        self.assertEqual(listings[0]["status"], "invalid")
        # An invalid itinerary cannot be activated.
        with self.assertRaises(ServiceError) as ctx:
            self.sch.activate_itinerary(listings[0]["id"])
        self.assertEqual(ctx.exception.code, "ITINERARY_INVALID")

    def test_travel_and_pending_request_changes_invalidate(self) -> None:
        self._build_small_world()
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="A", to_area="B", travel_min=99)
        self.assertIsNone(self.sch.active_itinerary_id(SURVEY, DAY))

        itin = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.sch.activate_itinerary(itin["id"])
        self._request("r4", "A", a=13 * 60, b=17 * 60, dur=30)
        self.assertIsNone(self.sch.active_itinerary_id(SURVEY, DAY))

    def test_invalid_itinerary_rejects_new_confirmation(self) -> None:
        self._build_small_world()
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        ip1 = next(s for s in self.sch.list_shifts(survey_id=SURVEY, plan_date=DAY)
                   if s["person_id"] == "ip1")
        self.sch.update_shift(ip1["id"], shift_from=8 * 60, shift_to=9 * 60)
        # r2 never confirmed; with no active itinerary it cannot confirm now.
        with self.assertRaises(ServiceError) as ctx:
            self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r2")
        self.assertEqual(ctx.exception.code, "NO_ACTIVE_ITINERARY")

    def test_replan_keeps_confirmed_at_original_time_first(self) -> None:
        self._build_small_world()
        for rid in ("r1", "r2", "r3"):
            self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id=rid)
        before = {r["respondent_id"]: r["confirmed_start"]
                  for r in self.sch.list_requests(survey_id=SURVEY, plan_date=DAY)}
        # A change on an unused leg invalidates the itinerary without making
        # any locked confirmed visit infeasible: replan must preserve times.
        self.sch.upsert_travel(survey_id=SURVEY, plan_date=DAY,
                               from_area="A", to_area="Z", travel_min=7)
        itin2 = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        starts = {a["respondent_id"]: a["start_min"]
                  for a in itin2["plan"]["assignments"]}
        self.assertEqual(itin2["plan"]["summary"]["served_confirmed"], 3)
        for rid, locked in before.items():
            self.assertEqual(starts.get(rid), locked)

        # A change that moves the B-based interviewer's shift out of the
        # locked B visit's window leaves that confirmed appointment unstaffed
        # at its preserved original time rather than silently moving it.
        iv2 = next(s for s in self.sch.list_shifts(survey_id=SURVEY, plan_date=DAY)
                   if s["person_id"] == "iv2")
        self.sch.update_shift(iv2["id"], shift_from=23 * 60, shift_to=24 * 60)
        itin3 = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        unstaffed = {u["respondent_id"]: u["start_min"]
                     for u in itin3["plan"]["unstaffed_confirmed"]}
        self.assertIn("r2", unstaffed)
        self.assertEqual(unstaffed["r2"], before["r2"])

    def test_unstaffed_confirmed_keeps_time_and_is_recoordidable(self) -> None:
        # Two same-language visits with one interpreter; shrink that
        # interpreter's shift so the earlier confirmed visit loses coverage.
        self._request("r1", "A", lang="uyghur", ip=True,
                      a=9 * 60, b=10 * 60, dur=60)
        self._request("r2", "A", lang="uyghur", ip=True,
                      a=10 * 60, b=12 * 60, dur=60)
        self._shift("iv1", "interviewer")
        self._shift("iv3", "interviewer")
        self._shift("ip1", "interpreter", langs=["uyghur"])
        itin = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.sch.activate_itinerary(itin["id"])
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r2")
        locked_r1 = next(
            r for r in self.sch.list_requests(survey_id=SURVEY, plan_date=DAY)
            if r["respondent_id"] == "r1")["confirmed_start"]

        # Interpreter goes on leave (shift moved out of the day's window).
        ip1 = next(s for s in self.sch.list_shifts(survey_id=SURVEY, plan_date=DAY)
                   if s["person_id"] == "ip1")
        self.sch.update_shift(ip1["id"], shift_from=23 * 60, shift_to=24 * 60)
        itin2 = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        unstaffed = itin2["plan"]["unstaffed_confirmed"]
        self.assertEqual({u["respondent_id"] for u in unstaffed}, {"r1", "r2"})
        for u in unstaffed:
            self.assertIn("interpreter", u["missing_roles"])
            self.assertEqual(u["reason"], "missing_qualified_shift")
        # The locked time is preserved on the unstaffed entry.
        self.assertEqual(next(u for u in unstaffed
                              if u["respondent_id"] == "r1")["start_min"],
                         locked_r1)

        # A new interpreter shift covering the language makes the confirmed
        # visits staffable again at the same times.
        self._shift("ip3", "interpreter", langs=["uyghur"])
        itin3 = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.assertEqual(itin3["plan"]["summary"]["served_confirmed"], 2)

    def test_cancel_confirmation_returns_request_to_pending_pool(self) -> None:
        self._build_small_world()
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        result = self.sch.cancel_confirmation(
            survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        self.assertEqual(result["status"], "pending")
        self.assertIsNone(result["confirmed_start"])
        # Cancellation invalidates the active itinerary.
        self.assertIsNone(self.sch.active_itinerary_id(SURVEY, DAY))
        # Idempotent when already pending.
        again = self.sch.cancel_confirmation(
            survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        self.assertTrue(again["already_pending"])

    def test_confirmed_request_cannot_be_edited(self) -> None:
        self._build_small_world()
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        rid = next(r["id"] for r in
                   self.sch.list_requests(survey_id=SURVEY, plan_date=DAY)
                   if r["respondent_id"] == "r1")
        with self.assertRaises(ServiceError) as ctx:
            self.sch.update_request(rid, duration_min=45)
        self.assertEqual(ctx.exception.code, "REQUEST_CONFIRMED_LOCKED")

    def test_coordination_view_lists_work_needed(self) -> None:
        self._request("r1", "A", lang="uyghur", ip=True)
        self._shift("iv1", "interviewer")  # no interpreter shift at all
        itin = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.sch.activate_itinerary(itin["id"])
        view = self.sch.coordination_view(survey_id=SURVEY, plan_date=DAY)
        self.assertEqual(len(view["unscheduled_pending"]), 1)
        self.assertEqual(view["unscheduled_pending"][0]["respondent_id"], "r1")

    def test_reopen_store_preserves_state(self) -> None:
        iid = self._build_small_world()
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        store2 = Store(self.tmp)
        sch2 = SchedulingStore(store2.db_path)
        self.assertEqual(sch2.active_itinerary_id(SURVEY, DAY), iid)
        appts = sch2.confirmed_appointments(survey_id=SURVEY)
        self.assertEqual(len(appts), 1)
        self.assertEqual(appts[0]["status"], "confirmed")

    def test_old_actor_table_migrates_to_include_scheduler_role(self) -> None:
        # Simulate a database created before the scheduler role existed.
        import sqlite3
        conn = sqlite3.connect(self.store.db_path)
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("BEGIN")
        conn.execute("DROP TABLE actors")
        conn.execute(
            """
            CREATE TABLE actors (
                id TEXT PRIMARY KEY,
                role TEXT NOT NULL CHECK (role IN
                    ('agent','respondent','arbitrator','staff','finance','admin')),
                display_name TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL
            )
            """)
        conn.execute(
            "INSERT INTO actors(id, role, display_name, token_hash, created_at)"
            " VALUES ('legacy','agent','legacy','x','t')")
        conn.commit()
        conn.close()
        # Reopening performs the table rebuild migration.
        store2 = Store(self.tmp)
        actor = store2.create_actor("scheduler", "new scheduler",
                                    actor_id="sch-new", token="tok-sch-new")
        self.assertEqual(actor["role"], "scheduler")
        # The legacy row survives the rebuild.
        self.assertEqual(store2.get_actor("legacy")["role"], "agent")

    def test_competing_writes_serialize_to_one_operation_order(self) -> None:
        import threading
        self._request("r1", "A", lang="uyghur", ip=True)
        self._shift("iv1", "interviewer")
        self._shift("ip1", "interpreter", langs=["uyghur"])
        itin = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.sch.activate_itinerary(itin["id"])
        self.sch.confirm(survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
        ip1 = next(s for s in self.sch.list_shifts(survey_id=SURVEY, plan_date=DAY)
                   if s["person_id"] == "ip1")
        errors: list[Exception] = []

        def change_shift() -> None:
            try:
                self.sch.update_shift(ip1["id"],
                                      shift_from=23 * 60, shift_to=24 * 60)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def cancel() -> None:
            try:
                self.sch.cancel_confirmation(
                    survey_id=SURVEY, plan_date=DAY, respondent_id="r1")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=change_shift)
        t2 = threading.Thread(target=cancel)
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(errors, [])
        # Whatever the interleaving, the itinerary must end up invalid.
        self.assertIsNone(self.sch.active_itinerary_id(SURVEY, DAY))

    # ------------------------------------------------------------- staff replace
    def test_replace_staff_enforces_hard_rules(self) -> None:
        self._build_small_world()
        itin = self.sch.list_itineraries(survey_id=SURVEY, plan_date=DAY)[0]
        entry = next(e for e in
                     self.sch.get_itinerary(itin["id"])["entries"]
                     if self.sch.get_request(e["request_id"])["respondent_id"] == "r1")
        # An interpreter id cannot be put into the interviewer slot.
        with self.assertRaises(ServiceError) as ctx:
            self.sch.replace_staff(itin["id"], entry["request_id"],
                                   interviewer_id="ip1")
        self.assertEqual(ctx.exception.code, "ROLE_MISMATCH")
        # A valid swap onto the other same-role interviewer is accepted when
        # feasible; otherwise a clear conflict code is returned.
        try:
            updated = self.sch.replace_staff(
                itin["id"], entry["request_id"], interviewer_id="iv2")
            self.assertEqual(
                next(e for e in updated["entries"]
                     if e["request_id"] == entry["request_id"])["interviewer_id"],
                "iv2")
        except ServiceError as exc:
            self.assertIn(exc.code,
                          ("SHIFT_CANNOT_COVER", "TRAVEL_DIRECTION_MISSING",
                           "PERSON_ALREADY_BOOKED"))

    def test_replace_interpreter_requires_language(self) -> None:
        self._request("r1", "A", lang="uyghur", ip=True)
        self._shift("iv1", "interviewer")
        self._shift("ip1", "interpreter", langs=["uyghur"])
        self._shift("ip3", "interpreter", langs=["kazakh"])
        itin = self.sch.generate_itinerary(survey_id=SURVEY, plan_date=DAY)
        self.sch.activate_itinerary(itin["id"])
        rid = itin["entries"][0]["request_id"]
        with self.assertRaises(ServiceError) as ctx:
            self.sch.replace_staff(itin["id"], rid, interpreter_id="ip3")
        self.assertEqual(ctx.exception.code, "LANGUAGE_UNSUPPORTED")

    # ------------------------------------------------------------------ helpers
    def _request(self, rid, area, *, a=8 * 60, b=12 * 60, dur=60,
                 ip=False, lang=None) -> dict:
        return self.sch.register_request(
            survey_id=SURVEY, plan_date=DAY, respondent_id=rid, area=area,
            avail_from=a, avail_to=b, duration_min=dur,
            interpreter_required=ip, language=lang)

    def _shift(self, pid, role, *, a=8 * 60, b=18 * 60,
               start="A", end="A", langs=None) -> dict:
        return self.sch.register_shift(
            survey_id=SURVEY, plan_date=DAY, person_id=pid, role=role,
            shift_from=a, shift_to=b, start_area=start, end_area=end,
            languages=langs)


if __name__ == "__main__":
    unittest.main()
