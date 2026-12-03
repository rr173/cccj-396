"""Unit tests for the pure daily planning engine (service.planner)."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.planner import (  # noqa: E402
    GRID_MINUTES,
    Request,
    Shift,
    SchedulingTooComplex,
    TravelIndex,
    missing_roles,
    plan_day,
)


def req(rid, area, a, b, dur, lang=None, *, confirmed=False, locked=None):
    return Request(rid, f"resp-{rid}", area, a, b, dur, lang,
                   confirmed=confirmed, locked_start=locked)


def shift(pid, role, a=8 * 60, b=18 * 60, start="A", end="A", langs=()):
    return Shift(pid, role, a, b, start, end, frozenset(langs))


class PlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        # Asymmetric directional travel: A->B 30, B->A 45.
        self.travel = TravelIndex({("A", "B"): 30, ("B", "A"): 45})

    def test_basic_interviewer_only_visit(self) -> None:
        plan = plan_day([req("r1", "A", 8 * 60, 12 * 60, 30)],
                        [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(plan.summary()["served_total"], 1)
        a = plan.assignments["r1"]
        self.assertEqual(a.start, 8 * 60)  # earliest grid time
        self.assertIsNone(a.interpreter_id)

    def test_starts_snap_to_15_minute_grid(self) -> None:
        plan = plan_day([req("r1", "A", 8 * 60 + 7, 10 * 60, 30)],
                        [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(plan.assignments["r1"].start, 8 * 60 + 15)

    def test_interpreter_language_must_match(self) -> None:
        r = req("r1", "A", 8 * 60, 12 * 60, 60, "uyghur")
        # Interpreter serves a different language -> nothing staffed.
        plan = plan_day([r],
                        [shift("iv1", "interviewer"),
                         shift("ip1", "interpreter", langs=["kazakh"])],
                        self.travel)
        self.assertEqual(plan.summary()["served_total"], 0)
        self.assertEqual(plan.unscheduled_pending, ["r1"])
        # Matching language -> staffed with both roles, distinct people.
        plan2 = plan_day([r],
                         [shift("iv1", "interviewer"),
                          shift("ip1", "interpreter", langs=["uyghur"])],
                         self.travel)
        a = plan2.assignments["r1"]
        self.assertEqual(a.interviewer_id, "iv1")
        self.assertEqual(a.interpreter_id, "ip1")

    def test_missing_travel_direction_is_unusable(self) -> None:
        # Area C has no registered legs from A at all.
        plan = plan_day([req("r1", "C", 8 * 60, 12 * 60, 30)],
                        [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(plan.unscheduled_pending, ["r1"])

    def test_asymmetric_travel_both_legs_checked(self) -> None:
        # Shift starts/ends in A; visit in B.  Outbound A->B is 30 minutes and
        # the B->A return is 45.  Whatever equally-good slot the search picks,
        # both travel legs must fit inside the 08:00-12:00 shift.
        iv = shift("iv1", "interviewer", 8 * 60, 12 * 60)
        plan = plan_day([req("r1", "B", 8 * 60, 12 * 60, 60)],
                        [iv], self.travel)
        a = plan.assignments["r1"]
        self.assertGreaterEqual(a.start, 8 * 60 + 30)          # outbound leg
        self.assertLessEqual(a.end + 45, 12 * 60)              # return leg
        self.assertEqual(a.start % GRID_MINUTES, 0)
        # A shift ending too early for even the outbound leg + interview makes
        # the visit impossible, proving travel legs really gate feasibility.
        tight_shift = shift("iv1", "interviewer", 8 * 60, 9 * 60)
        tight = plan_day([req("r1", "B", 8 * 60, 12 * 60, 60)],
                         [tight_shift], self.travel)
        self.assertEqual(tight.unscheduled_pending, ["r1"])
        # A shift ending in B (no return drive) is feasible again.
        no_return = plan_day(
            [req("r1", "B", 8 * 60, 12 * 60, 60)],
            [shift("iv1", "interviewer", 8 * 60, 12 * 60, end="B")],
            self.travel)
        self.assertIn("r1", no_return.assignments)

    def test_first_leg_from_shift_start_area(self) -> None:
        # Shift starts in B at 08:00; the B->A drive is 45 minutes, so a
        # 08:30 visit in A cannot be reached but the 08:45 grid slot can.
        plan = plan_day(
            [req("r1", "A", 8 * 60, 12 * 60, 30)],
            [shift("iv1", "interviewer", 8 * 60, 12 * 60, start="B", end="B")],
            self.travel)
        self.assertEqual(plan.assignments["r1"].start, 8 * 60 + 45)

    def test_two_visits_chained_with_drive_between(self) -> None:
        # A single interviewer must chain both visits through the A->B drive.
        plan = plan_day(
            [req("r1", "A", 8 * 60, 14 * 60, 60),
             req("r2", "B", 8 * 60, 14 * 60, 60)],
            [shift("iv1", "interviewer")], self.travel)
        order = plan.person_orders["iv1"]
        self.assertEqual(len(order), 2)
        first, second = order
        area_by_id = {"r1": "A", "r2": "B"}
        # Whichever order the tie-break chooses, the gap between the two
        # interviews must equal the registered directional drive time.
        drive = self.travel.trip(area_by_id[first.request_id],
                                 area_by_id[second.request_id])
        self.assertEqual(second.start - first.end, drive)
        self.assertGreaterEqual(drive, 0)
        # And the return leg from the last visit's area back to A fits.
        last_area = area_by_id[second.request_id]
        self.assertLessEqual(
            second.end + self.travel.trip(last_area, "A"), 18 * 60)

    def test_same_area_chain_has_zero_drive(self) -> None:
        plan = plan_day(
            [req("r1", "A", 8 * 60, 14 * 60, 30),
             req("r2", "A", 8 * 60, 14 * 60, 30)],
            [shift("iv1", "interviewer")], self.travel)
        order = plan.person_orders["iv1"]
        self.assertEqual(order[0].end, order[1].start)

    def test_confirmed_requests_have_locked_time_only(self) -> None:
        r = req("r1", "A", 8 * 60, 14 * 60, 60,
                confirmed=True, locked=11 * 60)
        plan = plan_day([r], [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(plan.assignments["r1"].start, 11 * 60)

    def test_confirmed_priority_is_lexicographic(self) -> None:
        # One interviewer, three overlapping requests; one is confirmed at
        # 09:00.  The optimum must keep the confirmed one even if a different
        # arrangement could serve more pending visits.
        confirmed = req("rc", "A", 8 * 60, 12 * 60, 120,
                        confirmed=True, locked=9 * 60)
        pending = [req(f"p{i}", "A", 8 * 60, 12 * 60, 30) for i in range(3)]
        plan = plan_day([confirmed, *pending],
                        [shift("iv1", "interviewer")], self.travel)
        self.assertIn("rc", plan.assignments)
        self.assertEqual(plan.summary()["served_confirmed"], 1)
        # And among plans keeping the confirmed visit, pending count is maxed.
        self.assertEqual(plan.summary()["served_pending"], 2)

    def test_unstaffed_confirmed_keeps_identity(self) -> None:
        r = req("rc", "C", 8 * 60, 12 * 60, 60,
                confirmed=True, locked=10 * 60)
        plan = plan_day([r], [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(plan.unstaffed_confirmed, ["rc"])
        self.assertEqual(plan.assignments, {})

    def test_two_confirmed_same_time_one_interpreter(self) -> None:
        # Tight windows force both confirmed visits to 09:00; one interpreter
        # cannot be in two interviews at once -> exactly one is unstaffed.
        r1 = req("c1", "A", 9 * 60, 10 * 60, 60,
                 confirmed=True, locked=9 * 60)
        r2 = req("c2", "A", 9 * 60, 10 * 60, 60,
                 confirmed=True, locked=9 * 60)
        plan = plan_day([r1, r2], [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(plan.summary()["served_confirmed"], 1)
        self.assertEqual(len(plan.unstaffed_confirmed), 1)

    def test_maximizes_pending_after_confirmed(self) -> None:
        confirmed = req("c1", "A", 9 * 60, 10 * 60, 30,
                        confirmed=True, locked=9 * 60)
        pending = [req(f"p{i}", "A", 8 * 60, 12 * 60, 30) for i in range(4)]
        plan = plan_day([confirmed, *pending],
                        [shift("iv1", "interviewer")], self.travel)
        # Confirmed 09:00-09:30 plus the maximum feasible pending around it.
        self.assertEqual(plan.summary()["served_confirmed"], 1)
        self.assertEqual(plan.summary()["served_total"], 5)

    def test_missing_roles_reports_uncoverable_role(self) -> None:
        r = req("rc", "A", 9 * 60, 12 * 60, 60, "uyghur",
                confirmed=True, locked=10 * 60)
        roles = missing_roles(r, [shift("iv1", "interviewer")], self.travel)
        self.assertEqual(roles, ["interpreter"])
        roles2 = missing_roles(
            r, [shift("iv1", "interviewer"),
                shift("ip1", "interpreter", langs=["uyghur"])], self.travel)
        self.assertEqual(roles2, [])

    def test_node_budget_is_enforced(self) -> None:
        requests = [req(f"r{i}", "A", 8 * 60, 18 * 60, 15) for i in range(40)]
        with self.assertRaises(SchedulingTooComplex):
            plan_day(requests, [shift("iv1", "interviewer")], self.travel,
                     node_limit=10)

    def test_grid_constant_is_15_minutes(self) -> None:
        self.assertEqual(GRID_MINUTES, 15)


if __name__ == "__main__":
    unittest.main()
