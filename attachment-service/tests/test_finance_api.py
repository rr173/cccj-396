"""HTTP-level finance tests: real ThreadingHTTPServer for both the survey
service (with finance routes) and the standalone mock payout channel, plus a
finance-service restart against the same SQLite/channel state."""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.channel import ChannelStore, ChannelClient, create_channel_server  # noqa: E402
from service.demo import Client  # noqa: E402
from service.finance import FinanceStore  # noqa: E402
from service.server import create_server  # noqa: E402
from service.store import Store  # noqa: E402

ADMIN = "finance-api-admin-token"
T = "KJ-TRAFFIC"
L = "KJ-LOSS"


class FinanceApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="finance-api-test-")
        self.store = Store(self.tmp)
        self.channel_store = ChannelStore(Path(self.tmp) / "channel")
        self.ch_httpd = create_channel_server(self.channel_store, "127.0.0.1", 0)
        self.ch_port = self.ch_httpd.server_address[1]
        self.ch_thread = threading.Thread(target=self.ch_httpd.serve_forever, daemon=True)
        self.ch_thread.start()
        self.ch = Client(f"http://127.0.0.1:{self.ch_port}")
        self.channel_client = ChannelClient(f"http://127.0.0.1:{self.ch_port}")

        self.finance = FinanceStore(self.store.db_path, self.channel_client)
        self.httpd = create_server(self.store, "127.0.0.1", 0, ADMIN, finance=self.finance)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.c = Client(f"http://127.0.0.1:{self.port}")
        self.tokens: dict[str, str] = {}
        self._bootstrap()

    def tearDown(self) -> None:
        for httpd in (getattr(self, "httpd2", None), self.httpd, self.ch_httpd):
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
                           json_body={"id": "s1", "title": "finance api survey"})
        self.assertEqual(r.status, 201, r.text())
        r = self.c.request("POST", "/admin/surveys", token=ADMIN,
                           json_body={"id": "s2", "title": "void branch survey"})
        self.assertEqual(r.status, 201, r.text())
        for aid, role in [("fin1", "finance"), ("ag1", "agent"),
                          ("r1", "respondent"), ("r2", "respondent"),
                          ("r3", "respondent"), ("r4", "respondent")]:
            r = self.c.request("POST", "/admin/actors", token=ADMIN,
                               json_body={"id": aid, "role": role, "display_name": aid})
            self.assertEqual(r.status, 201, r.text())
            self.tokens[aid] = r.json()["token"]

    def fin(self, method: str, path: str, body: dict | None = None):
        return self.c.request(method, path, token=self.tokens["fin1"], json_body=body)

    def test_role_enforcement_and_happy_path(self) -> None:
        # No token -> 401; agent/respondent roles -> 403.
        self.assertEqual(self.c.request("GET", "/finance/surveys/s1/balances").status, 401)
        self.assertEqual(self.c.request("GET", "/finance/surveys/s1/balances",
                                       token=self.tokens["ag1"]).status, 403)
        self.assertEqual(self.c.request("GET", "/finance/surveys/s1/balances",
                                       token=self.tokens["r1"]).status, 403)
        # Admin token is the bootstrap admin, not the finance role.
        self.assertEqual(self.c.request("GET", "/finance/surveys/s1/balances",
                                       token=ADMIN).status, 403)

        r = self.fin("PUT", "/finance/surveys/s1/quotas",
                     {"subjects": [
                         {"subject_code": T, "subject_name": "交通补助", "quota_cents": 60000},
                         {"subject_code": L, "subject_name": "误工补贴", "quota_cents": 200000}]})
        self.assertEqual(r.status, 200, r.text())
        self.assertEqual({b["subject_code"]: b["available_cents"]
                          for b in r.json()["quotas"]}, {T: 60000, L: 200000})

        r = self.fin("POST", "/finance/subsidies", {
            "survey_id": "s1", "interview_no": "INT-1", "respondent_id": "r1",
            "approved_total_cents": 10000, "subject_code": T})
        self.assertEqual(r.status, 201, r.text())
        sid = r.json()["id"]

        r = self.fin("POST", "/finance/batches", {
            "batch_id": "B-HAPPY", "survey_id": "s1",
            "items": [{"interview_no": "INT-1", "respondent_id": "r1"}]})
        self.assertEqual(r.status, 200, r.text())
        item = r.json()["items"][0]
        self.assertEqual(item["outcome"], "paid")
        self.assertEqual(item["payment_no"], "PAY-B-HAPPY-001")
        self.assertTrue(item["receipt"]["receipt_id"].startswith("CHR-"))

        g = self.fin("GET", f"/finance/payments/PAY-B-HAPPY-001")
        self.assertEqual(g.status, 200)
        self.assertEqual(g.json()["state"], "paid")
        self.assertEqual(g.json()["channel_receipt_id"], item["receipt"]["receipt_id"])

        bal = self.fin("GET", "/finance/surveys/s1/balances").json()["balances"]
        t = next(b for b in bal if b["subject_code"] == T)
        self.assertEqual((t["quota_cents"], t["paid_cents"], t["available_cents"]),
                         (60000, 10000, 50000))

        detail = self.fin("GET", f"/finance/subsidies/{sid}").json()
        self.assertEqual(detail["paid_cents"], 10000)
        self.assertEqual(detail["payable_now_cents"], 0)
        audit = self.fin("GET", "/finance/audit?limit=50").json()["audit"]
        self.assertTrue(any(a["action"] == "finance.payment.reserve" for a in audit))

        # Malformed money is rejected at the API boundary.
        bad = self.fin("POST", "/finance/subsidies", {
            "survey_id": "s1", "interview_no": "INT-BAD", "respondent_id": "r2",
            "approved_total_cents": 12.5, "subject_code": T})
        self.assertEqual(bad.status, 400)
        self.assertEqual(bad.json()["error"]["code"], "BAD_AMOUNT_CENTS")

    def test_lost_receipt_correction_restart_and_void_branch_over_http(self) -> None:
        self.fin("PUT", "/finance/surveys/s1/quotas", {"subjects": [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 60000},
            {"subject_code": L, "subject_name": "误工补贴", "quota_cents": 200000}]})
        self.fin("PUT", "/finance/surveys/s2/quotas", {"subjects": [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 100000},
            {"subject_code": L, "subject_name": "误工补贴", "quota_cents": 200000}]})
        x = self.fin("POST", "/finance/subsidies", {
            "survey_id": "s1", "interview_no": "INT-X", "respondent_id": "r1",
            "approved_total_cents": 10000, "subject_code": T}).json()
        q = self.fin("POST", "/finance/subsidies", {
            "survey_id": "s2", "interview_no": "INT-Q", "respondent_id": "r2",
            "approved_total_cents": 10000, "subject_code": T}).json()
        u = self.fin("POST", "/finance/subsidies", {
            "survey_id": "s2", "interview_no": "INT-U", "respondent_id": "r3",
            "approved_total_cents": 95000, "subject_code": T}).json()
        self.assertIsNotNone(u["id"])

        # ---- Act 1: debit commits at channel, reply is lost ---------------
        arm = self.ch.request("POST", "/control/arm",
                              json_body={"payment_no": "PAY-FA-B1-001",
                                         "fault": "lose_reply"})
        self.assertEqual(arm.status, 200, arm.text())
        b1 = self.fin("POST", "/finance/batches", {
            "batch_id": "FA-B1", "survey_id": "s1",
            "items": [{"interview_no": "INT-X", "respondent_id": "r1"}]})
        self.assertEqual(b1.status, 200, b1.text())
        self.assertEqual(b1.json()["items"][0]["outcome"], "awaiting_confirmation")
        # The channel independently shows the deduction + receipt.
        ch_rec = self.ch.request("GET", "/channel/payments/PAY-FA-B1-001")
        self.assertEqual(ch_rec.status, 200)
        self.assertEqual(ch_rec.json()["status"], "deducted")
        # Finance still shows 待确认 and no receipt.
        fp = self.fin("GET", "/finance/payments/PAY-FA-B1-001").json()
        self.assertEqual(fp["state"], "awaiting_confirmation")
        self.assertNotIn("receipt", fp)

        # Finance corrects the subsidy (total + subject) -> correction pending.
        corr = self.fin("POST", f"/finance/subsidies/{x['id']}/corrections", {
            "approved_total_cents": 16000, "subject_code": L,
            "note": "交通改误工，100->160 元"})
        self.assertEqual(corr.status, 200, corr.text())
        self.assertEqual(corr.json()["correction_status"], "pending_confirmation")

        # ---- Restart the finance service against the same DB + channel ------
        self.httpd.shutdown()
        self.httpd.server_close()
        store2 = Store(self.tmp)
        finance2 = FinanceStore(store2.db_path,
                                 ChannelClient(f"http://127.0.0.1:{self.ch_port}"))
        self.httpd2 = create_server(store2, "127.0.0.1", 0, ADMIN, finance=finance2)
        self.port2 = self.httpd2.server_address[1]
        self.thread2 = threading.Thread(target=self.httpd2.serve_forever, daemon=True)
        self.thread2.start()
        self.c2 = Client(f"http://127.0.0.1:{self.port2}")
        c2 = lambda method, path, body=None: self.c2.request(  # noqa: E731
            method, path, token=self.tokens["fin1"], json_body=body)
        self.assertEqual(self.c2.request("GET", "/health").status, 200)

        # Reconcile after restart: receipt recovered, correction completed.
        rec = c2("POST", "/finance/payments/PAY-FA-B1-001/reconcile")
        self.assertEqual(rec.status, 200, rec.text())
        body = rec.json()
        self.assertTrue(body["resolved"])
        self.assertEqual(body["channel_status"], "deducted")
        self.assertEqual(body["settlements"][0]["status"], "completed")
        detail = c2("GET", f"/finance/subsidies/{x['id']}").json()
        self.assertEqual(detail["current_revision_no"], 2)
        self.assertEqual(detail["approved_total_cents"], 16000)
        self.assertEqual(detail["subject_code"], L)
        self.assertEqual(detail["paid_cents"], 10000)
        bal1 = {b["subject_code"]: b for b in c2("GET", "/finance/surveys/s1/balances").json()["balances"]}
        self.assertEqual(bal1[T]["paid_cents"], 10000)
        self.assertEqual(bal1[L]["paid_cents"], 0)
        # New separate batch pays the corrected difference on the new subject.
        b3 = c2("POST", "/finance/batches", {"batch_id": "FA-B3", "survey_id": "s1",
            "items": [{"interview_no": "INT-X", "respondent_id": "r1"}]})
        self.assertEqual(b3.json()["items"][0]["outcome"], "paid")
        self.assertEqual(b3.json()["items"][0]["amount_cents"], 6000)
        bal1 = {b["subject_code"]: b for b in c2("GET", "/finance/surveys/s1/balances").json()["balances"]}
        self.assertEqual(bal1[L]["paid_cents"], 6000)
        self.assertEqual(bal1[T]["paid_cents"], 10000)

        # ---- Act 2: blackhole old payment -> no record -> void confirm -----
        arm2 = self.ch.request("POST", "/control/arm",
                               json_body={"payment_no": "PAY-FB-B1-001",
                                          "fault": "blackhole"})
        self.assertEqual(arm2.status, 200)
        bb1 = c2("POST", "/finance/batches", {"batch_id": "FB-B1", "survey_id": "s2",
            "items": [{"interview_no": "INT-Q", "respondent_id": "r2"}]})
        self.assertEqual(bb1.json()["items"][0]["outcome"], "awaiting_confirmation")
        self.assertEqual(self.ch.request("GET", "/channel/payments/PAY-FB-B1-001").status, 404)
        recq = c2("POST", "/finance/payments/PAY-FB-B1-001/reconcile").json()
        self.assertFalse(recq["resolved"])
        self.assertEqual(recq["reason"], "CHANNEL_NO_RECORD")
        # The hold blocks the 95000 entry (available 90000).
        bu = c2("POST", "/finance/batches", {"batch_id": "FB-B2", "survey_id": "s2",
            "items": [{"interview_no": "INT-U", "respondent_id": "r3"}]})
        self.assertEqual(bu.json()["items"][0]["outcome"], "insufficient_quota")
        self.assertEqual(bu.json()["items"][0]["detail"]["available_cents"], 90000)
        # Same correction shape as Act 1, reported pending.
        corrq = c2("POST", f"/finance/subsidies/{q['id']}/corrections", {
            "approved_total_cents": 16000, "subject_code": L})
        self.assertEqual(corrq.json()["correction_status"], "pending_confirmation")
        # Mutex: the Act 1 payment was deducted, so channel void is refused.
        mutex = self.ch.request("POST", "/control/payments/PAY-FA-B1-001/void",
                                json_body={"reason": "should fail"})
        self.assertEqual(mutex.status, 409)
        self.assertEqual(mutex.json()["error"]["code"], "CHANNEL_ALREADY_DEDUCTED")
        # Channel formally confirms the Act 2 old payment as void.
        voidr = self.ch.request("POST", "/control/payments/PAY-FB-B1-001/void",
                                json_body={"reason": "channel stale sweep"})
        self.assertEqual(voidr.status, 200, voidr.text())
        self.assertEqual(voidr.json()["status"], "void")
        recq2 = c2("POST", "/finance/payments/PAY-FB-B1-001/reconcile")
        self.assertEqual(recq2.status, 200, recq2.text())
        self.assertEqual(recq2.json()["channel_status"], "void")
        self.assertEqual(recq2.json()["settlements"][0]["status"], "completed")
        # Full corrected amount now goes to the new subject in a new batch.
        bq2 = c2("POST", "/finance/batches", {"batch_id": "FB-B3", "survey_id": "s2",
            "items": [{"interview_no": "INT-Q", "respondent_id": "r2"}]})
        self.assertEqual(bq2.json()["items"][0]["outcome"], "paid")
        self.assertEqual(bq2.json()["items"][0]["amount_cents"], 16000)
        bal2 = {b["subject_code"]: b for b in c2("GET", "/finance/surveys/s2/balances").json()["balances"]}
        self.assertEqual(bal2[T]["paid_cents"], 0)
        self.assertEqual(bal2[L]["paid_cents"], 16000)

    def test_batch_replay_over_http_returns_stored_result(self) -> None:
        self.fin("PUT", "/finance/surveys/s1/quotas", {"subjects": [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 10000}]})
        self.fin("POST", "/finance/subsidies", {
            "survey_id": "s1", "interview_no": "INT-R", "respondent_id": "r4",
            "approved_total_cents": 3000, "subject_code": T})
        body = {"batch_id": "B-REPLAY-HTTP", "survey_id": "s1",
                "items": [{"interview_no": "INT-R", "respondent_id": "r4"}]}
        first = self.fin("POST", "/finance/batches", body)
        self.assertEqual(first.status, 200)
        self.assertFalse(first.json()["replayed"])
        second = self.fin("POST", "/finance/batches", body)
        self.assertEqual(second.status, 200)
        self.assertTrue(second.json()["replayed"])
        self.assertEqual(second.json()["items"], first.json()["items"])
        got = self.fin("GET", "/finance/batches/B-REPLAY-HTTP")
        self.assertEqual(got.status, 200)
        self.assertEqual(got.json()["result"]["batch_id"], "B-REPLAY-HTTP")
        # Only one payment exists despite two POSTs.
        pays = self.fin("GET", "/finance/payments?survey_id=s1").json()["payments"]
        self.assertEqual(len(pays), 1)


if __name__ == "__main__":
    unittest.main()
