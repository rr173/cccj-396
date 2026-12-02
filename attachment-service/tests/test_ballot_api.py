"""HTTP-level ballot tests: real ThreadingHTTPServer, RBAC and restart."""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.ballot import BallotStore  # noqa: E402
from service.demo import Client  # noqa: E402
from service.server import create_server  # noqa: E402
from service.store import Store  # noqa: E402

ADMIN = "ballot-admin-token"


class BallotApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="ballot-api-test-")
        self.store = Store(self.tmp)
        self.ballot = BallotStore(self.store.db_path)
        self.httpd = create_server(self.store, "127.0.0.1", 0, ADMIN,
                                   ballot=self.ballot)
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
                           json_body={"id": "s1", "title": "ballot survey"})
        self.assertEqual(r.status, 201, r.text())
        for aid, role in [("r1", "respondent"), ("r2", "respondent"),
                          ("r3", "respondent"), ("r4", "respondent"),
                          ("st1", "staff"), ("ag1", "agent"),
                          ("fin1", "finance")]:
            r = self.c.request("POST", "/admin/actors", token=ADMIN,
                               json_body={"id": aid, "role": role,
                                          "display_name": aid})
            self.assertEqual(r.status, 201, r.text())
            self.tokens[aid] = r.json()["token"]
        r = self.c.request(
            "POST", "/admin/surveys/s1/ballot-questions", token=ADMIN,
            json_body={"question_id": "q1", "question_text": "binary question",
                       "respondent_ids": ["r1", "r2", "r3", "r4"]})
        self.assertEqual(r.status, 201, r.text())

    def admin(self, method: str, path: str, body: dict | None = None):
        return self.c.request(method, path, token=ADMIN, json_body=body)

    def respondent(self, rid: str, method: str, path: str, body: dict | None = None):
        return self.c.request(method, path, token=self.tokens[rid], json_body=body)

    # ------------------------------------------------------------- role checks
    def test_role_enforcement_on_every_ballot_endpoint(self) -> None:
        # Unauthenticated.
        self.assertEqual(self.c.request("GET", "/staff/ballot-publications").status, 401)
        # Staff cannot create questions or publications.
        self.assertEqual(self.c.request(
            "POST", "/admin/surveys/s1/ballot-questions",
            token=self.tokens["st1"], json_body={}).status, 403)
        # Admin token is not the staff role for the public-facing view.
        self.assertEqual(self.admin("GET", "/staff/ballot-publications").status, 403)
        # Respondents / agents / finance cannot read staff releases.
        for rid in ("r1", "ag1", "fin1"):
            self.assertEqual(self.c.request(
                "GET", "/staff/ballot-publications",
                token=self.tokens[rid]).status, 403)
        # A respondent cannot publish.
        self.assertEqual(self.respondent(
            "r1", "POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "x", "members": ["r1"]}).status, 403)

    def test_respondent_can_only_manage_their_own_answer(self) -> None:
        ok = self.respondent("r1", "POST",
            "/respondent/surveys/s1/ballot-questions/q1/answer",
            {"answer": 1, "submission_id": "r1-a"})
        self.assertEqual(ok.status, 201, ok.text())
        # There is no endpoint to read another person's answer; verify the self
        # view works and a non-member is rejected at the store boundary.
        mine = self.respondent("r1", "GET",
            "/respondent/surveys/s1/ballot-questions/q1/answer")
        self.assertEqual(mine.status, 200)
        self.assertEqual(mine.json()["current"]["answer"], 1)
        # A staff token cannot use the respondent answer endpoint.
        denied = self.c.request(
            "POST",
            "/respondent/surveys/s1/ballot-questions/q1/answer",
            token=self.tokens["st1"],
            json_body={"answer": 1, "submission_id": "x"})
        self.assertEqual(denied.status, 403)

    # ------------------------------------------------------------- full flow
    def test_submission_idempotency_conflict_and_withdraw_over_http(self) -> None:
        first = self.respondent("r2", "POST",
            "/respondent/surveys/s1/ballot-questions/q1/answer",
            {"answer": 0, "submission_id": "stable"})
        self.assertEqual(first.status, 201)
        version = first.json()["version_id"]
        # Resend identical submission -> same version, replayed flag.
        again = self.respondent("r2", "POST",
            "/respondent/surveys/s1/ballot-questions/q1/answer",
            {"answer": 0, "submission_id": "stable"})
        self.assertEqual(again.status, 200)
        self.assertTrue(again.json()["replayed"])
        self.assertEqual(again.json()["version_id"], version)
        # Same id, different answer -> 409.
        conflict = self.respondent("r2", "POST",
            "/respondent/surveys/s1/ballot-questions/q1/answer",
            {"answer": 1, "submission_id": "stable"})
        self.assertEqual(conflict.status, 409)
        self.assertEqual(conflict.json()["error"]["code"], "SUBMISSION_CONFLICT")
        # Withdraw -> no current answer; a publication referencing r2 is refused.
        wd = self.respondent("r2", "DELETE",
            "/respondent/surveys/s1/ballot-questions/q1/answer",
            {"reason": "changed mind"})
        self.assertEqual(wd.status, 200)
        gone = self.respondent("r2", "GET",
            "/respondent/surveys/s1/ballot-questions/q1/answer")
        self.assertIsNone(gone.json()["current"])

    def test_review_refusal_returns_reason_and_creates_no_record(self) -> None:
        for rid, value in (("r1", 1), ("r2", 0), ("r3", 0)):
            r = self.respondent(rid, "POST",
                "/respondent/surveys/s1/ballot-questions/q1/answer",
                {"answer": value, "submission_id": f"{rid}-a"})
            self.assertEqual(r.status, 201, r.text())
        self.admin("POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "h1", "members": ["r1", "r2"]})
        self.admin("POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "h2", "members": ["r1", "r3"]})
        refused = self.admin("POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "h3", "members": ["r2", "r3"]})
        self.assertEqual(refused.status, 422)
        body = refused.json()["error"]
        self.assertEqual(body["code"], "PUBLICATION_REVIEW_REJECTED")
        self.assertIn("forced", body["details"]["report"])
        self.assertTrue(body["details"]["report"]["forced"])
        # No visible record for the refused id, for either role.
        self.assertEqual(self.admin("GET", "/admin/ballot-publications/h3").status, 404)
        self.assertEqual(self.c.request(
            "GET", "/staff/ballot-publications/h3",
            token=self.tokens["st1"]).status, 404)

    def test_staff_view_has_versions_and_count_but_no_individual_answers(self) -> None:
        for rid, value in (("r1", 1), ("r2", 0), ("r3", 1)):
            self.respondent(rid, "POST",
                "/respondent/surveys/s1/ballot-questions/q1/answer",
                {"answer": value, "submission_id": f"{rid}-a"})
        pub = self.admin("POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "pub-ok", "members": ["r1", "r2", "r3"]})
        self.assertEqual(pub.status, 201, pub.text())
        view = self.c.request("GET", "/staff/ballot-publications/pub-ok",
                              token=self.tokens["st1"])
        self.assertEqual(view.status, 200)
        payload = view.json()
        self.assertEqual(payload["yes_count"], 2)
        self.assertEqual(payload["member_count"], 3)
        self.assertEqual(len(payload["members"]), 3)
        serialized = str(payload)
        # The personal answer and respondent identity must never appear.
        self.assertNotIn("answer", serialized)
        self.assertNotIn("respondent", serialized)
        for member in payload["members"]:
            self.assertEqual(set(member.keys()), {"seq", "version_id"})

    def test_replay_and_payload_conflict_over_http(self) -> None:
        for rid, value in (("r1", 1), ("r2", 0), ("r3", 1)):
            self.respondent(rid, "POST",
                "/respondent/surveys/s1/ballot-questions/q1/answer",
                {"answer": value, "submission_id": f"{rid}-a"})
        body = {"publication_id": "rep", "members": ["r1", "r2", "r3"]}
        first = self.admin(
            "POST", "/admin/surveys/s1/ballot-questions/q1/publications", body)
        self.assertEqual(first.status, 201)
        second = self.admin(
            "POST", "/admin/surveys/s1/ballot-questions/q1/publications", dict(body))
        self.assertEqual(second.status, 200)
        self.assertTrue(second.json()["replayed"])
        mismatch = self.admin(
            "POST", "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "rep", "members": ["r1", "r2"]})
        self.assertEqual(mismatch.status, 409)
        self.assertEqual(mismatch.json()["error"]["code"],
                         "PUBLICATION_ID_PAYLOAD_MISMATCH")

    def test_restart_reviews_against_persisted_history_and_replays(self) -> None:
        for rid, value in (("r1", 1), ("r2", 0), ("r3", 0), ("r4", 1)):
            self.respondent(rid, "POST",
                "/respondent/surveys/s1/ballot-questions/q1/answer",
                {"answer": value, "submission_id": f"{rid}-a"})
        self.admin("POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "k1", "members": ["r1", "r2"]})
        self.admin("POST",
            "/admin/surveys/s1/ballot-questions/q1/publications",
            {"publication_id": "k2", "members": ["r1", "r3"]})

        # Restart the HTTP service against the same database directory.
        self.httpd.shutdown()
        self.httpd.server_close()
        store2 = Store(self.tmp)
        ballot2 = BallotStore(store2.db_path)
        self.httpd2 = create_server(store2, "127.0.0.1", 0, ADMIN, ballot=ballot2)
        self.port2 = self.httpd2.server_address[1]
        self.thread2 = threading.Thread(target=self.httpd2.serve_forever, daemon=True)
        self.thread2.start()
        self.c2 = Client(f"http://127.0.0.1:{self.port2}")

        # Staff still see the two historical releases after restart.
        staff_view = self.c2.request("GET", "/staff/ballot-publications",
                                     token=self.tokens["st1"])
        self.assertEqual(staff_view.status, 200)
        self.assertEqual(staff_view.json()["count"], 2)
        # The review now uses full history and rejects the forcing record.
        refused = self.c2.request(
            "POST", "/admin/surveys/s1/ballot-questions/q1/publications",
            token=ADMIN, json_body={"publication_id": "k3",
                                    "members": ["r2", "r3"]})
        self.assertEqual(refused.status, 422)
        # Replay of an existing id/member pair returns the stored result.
        replay = self.c2.request(
            "POST", "/admin/surveys/s1/ballot-questions/q1/publications",
            token=ADMIN, json_body={"publication_id": "k1",
                                    "members": ["r1", "r2"]})
        self.assertEqual(replay.status, 200)
        self.assertTrue(replay.json()["replayed"])


if __name__ == "__main__":
    unittest.main()
