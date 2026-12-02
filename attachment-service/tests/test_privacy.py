"""Unit tests for the privacy-review solver in :mod:`service.privacy`."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.privacy import (  # noqa: E402
    Constraint,
    ReviewTooComplex,
    bivalence_report,
    review_candidate,
    system_feasible,
)


def con(record_id: str, variables: list[str], yes: int) -> Constraint:
    return Constraint(record_id, tuple(variables), yes)


class PrivacySolverTests(unittest.TestCase):
    def test_single_record_mixed_count_keeps_every_version_bivalent(self) -> None:
        report = bivalence_report([con("r1", ["a", "b", "c"], 1)])
        self.assertTrue(report.ok)
        self.assertTrue(report.feasible)
        self.assertEqual(report.variable_count, 3)
        self.assertEqual(report.forced, [])

    def test_unanimous_count_forces_every_answer(self) -> None:
        report = bivalence_report([con("r1", ["a", "b"], 0)])
        self.assertFalse(report.ok)
        self.assertEqual({f.version_id for f in report.forced}, {"a", "b"})
        self.assertTrue(all(f.forced_value == 0 for f in report.forced))

        report_all_yes = bivalence_report([con("r1", ["a", "b"], 2)])
        self.assertFalse(report_all_yes.ok)
        self.assertTrue(all(f.forced_value == 1 for f in report_all_yes.forced))

    def test_two_overlapping_pairs_leave_the_shared_version_bivalent(self) -> None:
        # (a+b == 1) and (a+c == 1) admit both a=0 and a=1, so nothing is
        # forced yet -- this is why a third overlapping record is needed below.
        history = [con("p1", ["a", "b"], 1)]
        candidate = con("p2", ["a", "c"], 1)
        self.assertTrue(bivalence_report(history).ok)
        report = review_candidate(history, candidate)
        self.assertTrue(report.ok)
        self.assertEqual(report.forced, [])

    def test_third_record_forces_the_shared_version_and_is_refused(self) -> None:
        # Records p1, p2 are jointly safe; adding p3 pins a to 1 in every
        # assignment, so p3 must be refused.
        history = [
            con("p1", ["a", "b"], 1),
            con("p2", ["a", "c"], 1),
        ]
        candidate = con("p3", ["b", "c"], 0)
        # Brute force: p3 says b=c=0; p1 then forces a=1 and p2 agrees.
        report = review_candidate(history, candidate)
        self.assertFalse(report.ok)
        self.assertTrue(report.feasible)
        forced = {f.version_id: f.forced_value for f in report.forced}
        self.assertEqual(forced.get("a"), 1)
        self.assertEqual(forced.get("b"), 0)
        self.assertEqual(forced.get("c"), 0)

    def test_safe_three_record_system_keeps_all_versions_bivalent(self) -> None:
        # Three pairs on four variables with slack: no version is pinned.
        report = bivalence_report([
            con("r1", ["a", "b"], 1),
            con("r2", ["b", "c"], 1),
            con("r3", ["c", "d"], 1),
        ])
        self.assertTrue(report.ok)
        self.assertEqual(report.forced, [])

    def test_contradictory_counts_are_infeasible(self) -> None:
        report = bivalence_report([
            con("r1", ["a", "b"], 1),
            con("r2", ["a", "b"], 2),
        ])
        self.assertFalse(report.feasible)
        self.assertFalse(report.ok)

    def test_fresh_version_after_reanswer_breaks_the_link(self) -> None:
        # Same person re-answers: the new identifier is an independent variable.
        history = [con("p1", ["v1a", "v1b"], 1)]
        candidate = con("p2", ["v2a", "v1c"], 1)
        report = review_candidate(history, candidate)
        self.assertTrue(report.ok, report.to_dict())

    def test_counts_generated_from_a_true_assignment_are_always_feasible(self) -> None:
        import random
        rng = random.Random(20261202)
        variables = [f"v{i:03d}" for i in range(40)]
        truth = {v: rng.randrange(2) for v in variables}
        constraints = []
        for r in range(60):
            size = rng.randrange(2, 8)
            members = rng.sample(variables, size)
            constraints.append(con(f"r{r}", members, sum(truth[m] for m in members)))
        self.assertTrue(system_feasible(constraints))

    def test_node_budget_raises_instead_of_hanging(self) -> None:
        # Overlapping records with slack leave free variables after
        # propagation, so the search must branch; a zero node budget then
        # surfaces ReviewTooComplex rather than stalling or mis-deciding.
        constraints = [
            con(f"r{i}", [f"v{i}", f"v{i + 1}", f"v{i + 2}", f"v{i + 3}"], 2)
            for i in range(9)
        ]
        with self.assertRaises(ReviewTooComplex):
            bivalence_report(constraints, node_limit=0)

    def test_duplicate_version_inside_one_record(self) -> None:
        with self.assertRaises(ValueError):
            Constraint("bad", ("a", "a"), 1)

    def test_large_overlapping_history_stays_fast_and_correct(self) -> None:
        # Mirrors the 120-person / 20-district demo: one growing connected
        # component reviewed incrementally.  Guards against a regression back
        # to per-variable exhaustive search that grew exponentially.
        import time
        districts, people, overlap = 20, 6, 2
        total = districts * people
        respondents = [f"r{i:03d}" for i in range(total)]
        truth = {f"r{i:03d}": (i * 7 + 3) % 2 for i in range(total)}
        versions = {rid: f"v{rid}" for rid in respondents}
        groups = []
        for d in range(districts):
            start = (d * (people - overlap)) % total
            groups.append([respondents[(start + k) % total] for k in range(people)])
        history: list[Constraint] = []
        started = time.monotonic()
        for d, members in enumerate(groups):
            for tag, mem in (("full", members), ("sub", members[:4])):
                candidate = con(
                    f"d{d}-{tag}", [versions[m] for m in mem],
                    sum(truth[m] for m in mem))
                report = review_candidate(history, candidate)
                self.assertTrue(report.feasible)
                history.append(candidate)
        # The mixed deterministic pattern keeps every version bivalent.
        self.assertTrue(report.ok)
        self.assertLess(time.monotonic() - started, 5.0)


if __name__ == "__main__":
    unittest.main()
