"""Store-level tests for the ballot domain (versioning, withdrawal, review)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.ballot import BallotStore  # noqa: E402
from service.errors import ServiceError  # noqa: E402
from service.store import Store  # noqa: E402


class BallotStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ballot-store-test-")
        self.store = Store(self.tmp)
        self.ballot = BallotStore(self.store.db_path)
        self.store.create_survey("ballot survey", survey_id="s1")
        for rid in ("r1", "r2", "r3", "r4"):
            self.store.create_actor("respondent", rid, actor_id=rid, token=f"tok-{rid}")
        self.ballot.create_question(
            survey_id="s1", question_id="q1", question_text="binary?",
            respondent_ids=["r1", "r2", "r3", "r4"])

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _answer(self, rid: str, value: int, sid: str) -> dict:
        return self.ballot.submit_answer(
            survey_id="s1", question_id="q1", respondent_id=rid,
            answer=value, submission_id=sid)

    # ------------------------------------------------------------- versioning
    def test_each_deliberate_submission_gets_a_new_version_even_with_same_answer(self) -> None:
        first = self._answer("r1", 1, "sub-a")
        second = self._answer("r1", 1, "sub-b")
        self.assertNotEqual(first["version_id"], second["version_id"])
        self.assertEqual(first["answer"], second["answer"])
        self.assertTrue(second["is_current"])
        # Re-read history: the older version is no longer the current pointer.
        history = self.ballot.my_submissions(survey_id="s1", question_id="q1",
                                             respondent_id="r1")
        by_id = {s["version_id"]: s for s in history}
        self.assertFalse(by_id[first["version_id"]]["is_current"])
        self.assertTrue(by_id[second["version_id"]]["is_current"])

    def test_resending_same_submission_id_returns_original_version(self) -> None:
        first = self._answer("r1", 0, "dup-id")
        again = self._answer("r1", 0, "dup-id")
        self.assertTrue(again["replayed"])
        self.assertEqual(again["version_id"], first["version_id"])

    def test_same_submission_id_with_another_answer_conflicts(self) -> None:
        self._answer("r1", 0, "stable-id")
        with self.assertRaises(ServiceError) as ctx:
            self._answer("r1", 1, "stable-id")
        self.assertEqual(ctx.exception.code, "SUBMISSION_CONFLICT")
        self.assertEqual(ctx.exception.details["original_answer"], 0)
        # The original answer is still the current one.
        current = self.ballot.my_answer(survey_id="s1", question_id="q1",
                                        respondent_id="r1")
        self.assertEqual(current["answer"], 0)

    def test_only_roster_members_may_answer(self) -> None:
        self.store.create_actor("respondent", "outsider", actor_id="outsider",
                                token="tok-out")
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.submit_answer(survey_id="s1", question_id="q1",
                                      respondent_id="outsider", answer=1,
                                      submission_id="x")
        self.assertEqual(ctx.exception.code, "NOT_YOUR_QUESTION")

    def test_answer_validation_rejects_bools_and_other_values(self) -> None:
        for bad in (True, False, 2, -1, "1", None):
            with self.assertRaises(ServiceError) as ctx:
                self.ballot.submit_answer(survey_id="s1", question_id="q1",
                                          respondent_id="r1", answer=bad,
                                          submission_id=f"s-{id(bad)}")
            self.assertEqual(ctx.exception.code, "BAD_ANSWER")

    # ------------------------------------------------------------- withdrawal
    def test_withdrawal_blocks_future_publication_but_keeps_history(self) -> None:
        v1 = self._answer("r1", 1, "s1")
        self.ballot.withdraw_answer(survey_id="s1", question_id="q1",
                                    respondent_id="r1")
        self.assertIsNone(self.ballot.my_answer(
            survey_id="s1", question_id="q1", respondent_id="r1"))
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.request_publication(
                survey_id="s1", question_id="q1", publication_id="pub-x",
                member_ids=["r1"])
        self.assertEqual(ctx.exception.code, "MEMBER_NO_ACTIVE_ANSWER")
        # The historical version row is retained.
        subs = self.ballot.my_submissions(survey_id="s1", question_id="q1",
                                          respondent_id="r1")
        self.assertEqual(subs[0]["version_id"], v1["version_id"])
        self.assertEqual(subs[0]["status"], "withdrawn")

    def test_reanswer_after_withdrawal_creates_fresh_independent_version(self) -> None:
        old = self._answer("r1", 1, "before")
        self.ballot.withdraw_answer(survey_id="s1", question_id="q1",
                                    respondent_id="r1")
        new = self._answer("r1", 0, "after")
        self.assertNotEqual(old["version_id"], new["version_id"])
        self.assertTrue(new["is_current"])
        current = self.ballot.my_answer(survey_id="s1", question_id="q1",
                                        respondent_id="r1")
        self.assertEqual(current["version_id"], new["version_id"])

    def test_withdraw_is_idempotent_when_nothing_active(self) -> None:
        out = self.ballot.withdraw_answer(survey_id="s1", question_id="q1",
                                          respondent_id="r2")
        self.assertTrue(out["already_withdrawn"])

    # ------------------------------------------------------------- review gate
    def _all_answer(self, values: dict[str, int]) -> dict[str, str]:
        versions = {}
        for i, (rid, value) in enumerate(values.items()):
            out = self._answer(rid, value, f"sub-{rid}-{i}")
            versions[rid] = out["version_id"]
        return versions

    def test_unanimous_publication_is_refused_and_leaves_no_record(self) -> None:
        self._all_answer({"r1": 0, "r2": 0})
        before = self.ballot.list_publications(survey_id="s1", question_id="q1")
        self.assertEqual(before, [])
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.request_publication(
                survey_id="s1", question_id="q1", publication_id="pub-unan",
                member_ids=["r1", "r2"])
        self.assertEqual(ctx.exception.code, "PUBLICATION_REVIEW_REJECTED")
        report = ctx.exception.details["report"]
        # The all-zero assignment exists, so the system is feasible, but every
        # version is forced to 0 and therefore fails the bivalence gate.
        self.assertTrue(report["feasible"])
        self.assertFalse(report["ok"])
        self.assertEqual({f["forced_value"] for f in report["forced"]}, {0})
        self.assertIsNone(self.ballot.get_publication("pub-unan"))

    def test_mixed_publication_passes_and_exposes_only_versions_and_count(self) -> None:
        versions = self._all_answer({"r1": 1, "r2": 0, "r3": 1})
        out = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-1",
            member_ids=["r1", "r2", "r3"])
        self.assertEqual(out["yes_count"], 2)
        self.assertEqual(out["no_count"], 1)
        seen_versions = {m["version_id"] for m in out["members"]}
        self.assertEqual(seen_versions, set(versions.values()))
        # No per-person answer field is stored on the public member rows.
        for member in out["members"]:
            self.assertNotIn("answer", member)

    def test_duplicate_member_in_request_is_rejected(self) -> None:
        self._all_answer({"r1": 1, "r2": 0})
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.request_publication(
                survey_id="s1", question_id="q1", publication_id="pub-dup",
                member_ids=["r1", "r1"])
        self.assertEqual(ctx.exception.code, "DUPLICATE_MEMBER")

    def test_member_outside_roster_is_rejected(self) -> None:
        self._all_answer({"r1": 1})
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.request_publication(
                survey_id="s1", question_id="q1", publication_id="pub-roster",
                member_ids=["r1", "r4"])
        # r4 is on the roster but has no answer here; test the no-answer branch.
        self.assertEqual(ctx.exception.code, "MEMBER_NO_ACTIVE_ANSWER")

    def test_history_can_turn_a_safe_group_into_a_rejected_one(self) -> None:
        # Four people, two overlapping pairs.  Each pair alone has one 赞成.
        versions = self._all_answer({"r1": 1, "r2": 0, "r3": 0, "r4": 0})
        pub1 = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-A",
            member_ids=["r1", "r2"])
        self.assertEqual(pub1["yes_count"], 1)
        pub2 = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-B",
            member_ids=["r1", "r3"])
        # Two records together are still bivalent (r1 may be 0 or 1).
        self.assertEqual(pub2["yes_count"], 1)
        # The third record would force r1's version to 1 -> refused.
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.request_publication(
                survey_id="s1", question_id="q1", publication_id="pub-C",
                member_ids=["r2", "r3"])
        self.assertEqual(ctx.exception.code, "PUBLICATION_REVIEW_REJECTED")
        report = ctx.exception.details["report"]
        forced_ids = {f["version_id"] for f in report["forced"]}
        self.assertIn(versions["r1"], forced_ids)
        # The refused publication must not exist.
        self.assertIsNone(self.ballot.get_publication("pub-C"))
        self.assertEqual(len(self.ballot.list_publications(survey_id="s1",
                                                            question_id="q1")), 2)

    def test_replay_same_id_and_members_returns_stored_result(self) -> None:
        self._all_answer({"r1": 1, "r2": 0, "r3": 1})
        body_members = ["r1", "r2", "r3"]
        first = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-rep",
            member_ids=body_members)
        second = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-rep",
            member_ids=list(body_members))
        self.assertTrue(second["replayed"])
        self.assertEqual(
            [m["version_id"] for m in second["members"]],
            [m["version_id"] for m in first["members"]])
        self.assertEqual(second["yes_count"], first["yes_count"])
        self.assertEqual(len(self.ballot.list_publications(survey_id="s1",
                                                            question_id="q1")), 1)

    def test_same_id_with_different_members_conflicts(self) -> None:
        self._all_answer({"r1": 1, "r2": 0, "r3": 1})
        self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-id",
            member_ids=["r1", "r2"])
        with self.assertRaises(ServiceError) as ctx:
            self.ballot.request_publication(
                survey_id="s1", question_id="q1", publication_id="pub-id",
                member_ids=["r1", "r3"])
        self.assertEqual(ctx.exception.code, "PUBLICATION_ID_PAYLOAD_MISMATCH")

    def test_reanswer_changes_snapshot_but_old_publication_is_immutable(self) -> None:
        first = self._answer("r1", 1, "v1")
        self._answer("r2", 0, "v-r2")
        # First record uses r1's original version and r2; a mixed pair is safe.
        pub = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-old",
            member_ids=["r1", "r2"])
        self.assertIn(first["version_id"],
                      [m["version_id"] for m in pub["members"]])
        second = self._answer("r1", 0, "v2")
        self._answer("r3", 1, "v-r3")
        self._answer("r4", 0, "v-r4")
        # The new record references r1's *fresh* version plus r3/r4.  It shares
        # no version identifier with the first record (r1's two versions are
        # independent variables), so the two constraints cannot force anything.
        pub2 = self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-new",
            member_ids=["r1", "r3", "r4"])
        new_ids = [m["version_id"] for m in pub2["members"]]
        self.assertIn(second["version_id"], new_ids)
        self.assertNotIn(first["version_id"], new_ids)
        # The first record permanently keeps the old identifier and its count.
        old = self.ballot.get_publication("pub-old")
        old_ids = [m["version_id"] for m in old["members"]]
        self.assertIn(first["version_id"], old_ids)
        self.assertNotIn(second["version_id"], old_ids)
        self.assertEqual(old["yes_count"], pub["yes_count"])

    # ------------------------------------------------------------- concurrency
    def test_concurrent_publications_that_jointly_expose_answer_cannot_both_commit(self) -> None:
        # Build history so that each of two candidate records alone is fine,
        # but together they force an answer.  Fire them concurrently.
        self._all_answer({"r1": 1, "r2": 0, "r3": 0})
        self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-h1",
            member_ids=["r1", "r2"])
        self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="pub-h2",
            member_ids=["r1", "r3"])
        errors: list[ServiceError] = []

        def run(pub_id: str, members: list[str]) -> None:
            try:
                self.ballot.request_publication(
                    survey_id="s1", question_id="q1", publication_id=pub_id,
                    member_ids=members)
            except ServiceError as exc:  # noqa: PERF203
                errors.append(exc)

        t1 = threading.Thread(target=run, args=("pub-cc1", ["r2", "r3"]))
        t2 = threading.Thread(target=run, args=("pub-cc2", ["r2", "r3"]))
        t1.start(); t2.start(); t1.join(); t2.join()
        # At most one may commit; any loser must be a review rejection (not a
        # raw database error).
        committed = [p for p in ("pub-cc1", "pub-cc2")
                     if self.ballot.get_publication(p) is not None]
        self.assertLessEqual(len(committed), 1)
        for exc in errors:
            self.assertEqual(exc.code, "PUBLICATION_REVIEW_REJECTED")

    def test_concurrent_answer_updates_serialize_into_distinct_versions(self) -> None:
        barrier = threading.Barrier(2)
        results: list[dict] = []

        def submit(sub_id: str) -> None:
            barrier.wait()
            results.append(self.ballot.submit_answer(
                survey_id="s1", question_id="q1", respondent_id="r1",
                answer=1, submission_id=sub_id))

        t1 = threading.Thread(target=submit, args=("cc-a",))
        t2 = threading.Thread(target=submit, args=("cc-b",))
        t1.start(); t2.start(); t1.join(); t2.join()
        self.assertEqual(len({r["version_id"] for r in results}), 2)
        subs = self.ballot.my_submissions(survey_id="s1", question_id="q1",
                                          respondent_id="r1")
        self.assertEqual(len(subs), 2)

    # ------------------------------------------------------------- persistence
    def test_restart_reviews_against_complete_history(self) -> None:
        self._all_answer({"r1": 1, "r2": 0, "r3": 0, "r4": 1})
        self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="keep-1",
            member_ids=["r1", "r2"])
        self.ballot.request_publication(
            survey_id="s1", question_id="q1", publication_id="keep-2",
            member_ids=["r1", "r3"])
        revived = BallotStore(self.store.db_path)
        # History is fully visible after reopening the database.
        pubs = revived.list_publications(survey_id="s1", question_id="q1")
        self.assertEqual([p["publication_id"] for p in pubs], ["keep-1", "keep-2"])
        with self.assertRaises(ServiceError) as ctx:
            revived.request_publication(
                survey_id="s1", question_id="q1", publication_id="after-restart",
                member_ids=["r2", "r3"])
        self.assertEqual(ctx.exception.code, "PUBLICATION_REVIEW_REJECTED")
        # Replay still works after restart.
        replay = revived.request_publication(
            survey_id="s1", question_id="q1", publication_id="keep-1",
            member_ids=["r1", "r2"])
        self.assertTrue(replay["replayed"])


if __name__ == "__main__":
    unittest.main()
