"""Repository-level finance invariants: quota ledger, identity, batch order,
idempotent replay, concurrency safety, correction/settlement state machine
and restart persistence.  Uses the in-process direct channel gateway plus a
real persistent ChannelStore (the HTTP boundary is covered in
test_finance_api.py)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.channel import ChannelStore, DirectChannelGateway, ChannelTransportError  # noqa: E402
from service.errors import ServiceError  # noqa: E402
from service.finance import FinanceStore  # noqa: E402
from service.store import Store  # noqa: E402
from tests.world import bootstrap_world  # noqa: E402

SURVEY = "survey-1"
T = "KJ-TRAFFIC"
L = "KJ-LOSS"


class FinanceStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="finance-store-test-")
        self.store = Store(self.tmp)
        self.tokens = bootstrap_world(self.store, survey_id=SURVEY)
        self.store.create_actor("finance", "钱会计", actor_id="fin-1", token="fin-token")
        for rid in ("r4", "r5", "r6", "r7", "r8", "r9"):
            self.store.create_actor("respondent", rid, actor_id=rid, token=f"tok-{rid}")
        self.channel_store = ChannelStore(Path(self.tmp) / "channel")
        self.gateway = DirectChannelGateway(self.channel_store)
        self.fin = FinanceStore(self.store.db_path, self.gateway)
        self.fin.set_quotas(SURVEY, [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 60000},
            {"subject_code": L, "subject_name": "误工补贴", "quota_cents": 200000},
        ], actor_id="fin-1")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def register(self, interview: str, respondent: str, total: int,
                  subject: str = T) -> dict:
        return self.fin.register_subsidy(
            survey_id=SURVEY, interview_no=interview, respondent_id=respondent,
            approved_total_cents=total, subject_code=subject, actor_id="fin-1")

    def batch(self, batch_id: str, items: list[tuple[str, str]]) -> dict:
        return self.fin.submit_batch(
            batch_id=batch_id, survey_id=SURVEY,
            items=[{"interview_no": i, "respondent_id": r} for i, r in items],
            actor_id="fin-1")

    def balances(self) -> dict[str, dict]:
        return {b["subject_code"]: b for b in self.fin.balances(SURVEY)}

    # ------------------------------------------------------------- quotas
    def test_quota_set_topup_and_integer_validation(self) -> None:
        q = self.balances()[T]
        self.assertEqual(q["quota_cents"], 60000)
        self.assertEqual(q["available_cents"], 60000)
        self.assertEqual(q["version"], 1)
        # Top-up changes quota and bumps version with an event.
        self.fin.set_quotas(SURVEY, [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 90000}])
        q = self.balances()[T]
        self.assertEqual(q["quota_cents"], 90000)
        self.assertEqual(q["version"], 2)
        events = self.store
        conn = events._connect()
        try:
            versions = [r["version"] for r in conn.execute(
                "SELECT version FROM quota_events WHERE survey_id=? AND subject_code=? "
                "ORDER BY id", (SURVEY, T)).fetchall()]
        finally:
            conn.close()
        self.assertEqual(versions, [1, 2])
        for bad in (1.5, "60000", True, -1):
            with self.assertRaises(ServiceError) as ctx:
                self.fin.set_quotas(SURVEY, [
                    {"subject_code": T, "subject_name": "x", "quota_cents": bad}])
            self.assertIn(ctx.exception.code, ("BAD_AMOUNT_CENTS", "BAD_AMOUNT"))
        with self.assertRaises(ServiceError) as ctx:
            self.fin.set_quotas("missing-survey", [
                {"subject_code": T, "subject_name": "x", "quota_cents": 1}])
        self.assertEqual(ctx.exception.code, "SURVEY_NOT_FOUND")

    # ------------------------------------------------------------ identity
    def test_subsidy_identity_triple_and_attachment_independence(self) -> None:
        reg = self.register("INT-1", "resp-1", 10000)
        self.assertTrue(reg["changed"])
        self.assertEqual(reg["current_revision_no"], 1)
        sid = reg["id"]
        # Same triple + same values is an idempotent no-op.
        again = self.register("INT-1", "resp-1", 10000)
        self.assertFalse(again["changed"])
        self.assertEqual(again["id"], sid)
        # Same respondent, different interview number -> distinct subsidy.
        other = self.register("INT-2", "resp-1", 2000)
        self.assertNotEqual(other["id"], sid)
        # Unknown respondent / non-respondent role rejected.
        with self.assertRaises(ServiceError) as ctx:
            self.register("INT-3", "ghost", 100)
        self.assertEqual(ctx.exception.code, "RESPONDENT_NOT_FOUND")
        with self.assertRaises(ServiceError) as ctx:
            self.fin.register_subsidy(
                survey_id=SURVEY, interview_no="INT-4", respondent_id="agent-1",
                approved_total_cents=100, subject_code=T, actor_id="fin-1")
        self.assertEqual(ctx.exception.code, "RESPONDENT_REQUIRED")
        # Subject without configured quota rejected.
        with self.assertRaises(ServiceError) as ctx:
            self.register("INT-5", "resp-2", 100, subject="NOT-CONFIGURED")
        self.assertEqual(ctx.exception.code, "SUBJECT_QUOTA_NOT_FOUND")
        # No attachments exist anywhere: eligibility does not depend on them.
        self.assertEqual(self.store.list_attachments(), [])
        b = self.batch("B-ATT-INDEP", [("INT-1", "resp-1")])
        self.assertEqual(b["items"][0]["outcome"], "paid")

    # ------------------------------------------------------- batch ordering
    def test_batch_order_competes_for_quota_and_isolates_failures(self) -> None:
        reg_x = self.register("INT-X", "resp-1", 10000, T)
        self.register("INT-Y", "resp-2", 30000, T)
        reg_z = self.register("INT-Z", "resp-3", 25000, T)
        self.register("INT-W", "r4", 100000, L)

        b = self.batch("B1", [("INT-X", "resp-1"), ("INT-Y", "resp-2"),
                             ("INT-Z", "resp-3"), ("INT-W", "r4")])
        outcomes = [(i["seq"], i["outcome"], i.get("payment_no")) for i in b["items"]]
        self.assertEqual([o[1] for o in outcomes],
                         ["paid", "paid", "insufficient_quota", "paid"])
        z = b["items"][2]
        self.assertEqual(z["detail"]["available_cents"], 20000)  # 60k - 10k - 30k
        self.assertEqual(z["detail"]["requested_cents"], 25000)
        self.assertIsNone(z["payment_no"])
        # Z has no payment row at all.
        self.assertEqual(self.fin.list_payments(subsidy_id=reg_z["id"]), [])
        # X's payment snapshots the subject and carries a channel receipt.
        px = self.fin.get_payment("PAY-B1-001")
        self.assertEqual(px["state"], "paid")
        self.assertTrue(px["receipt"]["receipt_id"].startswith("CHR-"))
        self.assertEqual(px["subject_code"], T)
        self.assertEqual(reg_x["id"], px["subsidy_id"])
        bal = self.balances()
        self.assertEqual(bal[T]["paid_cents"], 40000)   # X + Y
        self.assertEqual(bal[T]["available_cents"], 20000)
        self.assertEqual(bal[L]["paid_cents"], 100000)  # W
        self.assertEqual(bal[L]["available_cents"], 100000)

    def test_replay_same_batch_returns_original_result(self) -> None:
        self.register("INT-X", "resp-1", 10000, T)
        b1 = self.batch("B-REPLAY", [("INT-X", "resp-1")])
        self.assertFalse(b1["replayed"])
        pno = b1["items"][0]["payment_no"]
        # Resend the identical batch id/body -> stored original, no new work.
        b2 = self.batch("B-REPLAY", [("INT-X", "resp-1")])
        self.assertTrue(b2["replayed"])
        self.assertEqual(b2["items"][0]["payment_no"], pno)
        self.assertEqual(len(self.fin.list_payments()), 1)
        # Same batch id with a different item set is a conflict.
        with self.assertRaises(ServiceError) as ctx:
            self.batch("B-REPLAY", [("INT-Y", "resp-2")])
        self.assertEqual(ctx.exception.code, "BATCH_ID_PAYLOAD_MISMATCH")
        stored = self.fin.get_batch("B-REPLAY")
        self.assertEqual(stored["result"]["batch_id"], "B-REPLAY")
        self.assertEqual(len(stored["items"]), 1)

    def test_concurrent_batches_same_subsidy_pay_at_most_once(self) -> None:
        self.register("INT-DUP", "r5", 5000, T)
        results: list[dict] = []
        lock = threading.Lock()

        def run(i: int) -> None:
            b = self.batch(f"CC-{i}", [("INT-DUP", "r5")])
            with lock:
                results.append(b["items"][0])

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(run, range(8)))
        outcomes = [r["outcome"] for r in results]
        self.assertEqual(outcomes.count("paid"), 1, outcomes)
        self.assertEqual(outcomes.count("no_payable_balance"), 7, outcomes)
        sub = next(s for s in self.fin.list_subsidies(SURVEY) if s["interview_no"] == "INT-DUP")
        pays = self.fin.list_payments(subsidy_id=sub["id"])
        self.assertEqual(len(pays), 1)
        self.assertEqual(pays[0]["amount_cents"], 5000)
        channel_rows = self.channel_store.list_payments()
        self.assertEqual(len(channel_rows), 1)
        self.assertEqual(channel_rows[0]["status"], "deducted")
        bal = self.balances()[T]
        self.assertEqual(bal["paid_cents"], 5000)
        self.assertEqual(bal["available_cents"], 55000)

    def test_concurrent_distinct_subsidies_never_overcommit_quota(self) -> None:
        # Quota exactly fits 10 of 20 competing 10000-cent subsidies.
        self.fin.set_quotas(SURVEY, [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 100000},
            {"subject_code": L, "subject_name": "误工补贴", "quota_cents": 200000},
        ], actor_id="fin-1")
        results: list[dict] = []
        lock = threading.Lock()

        def run(i: int) -> None:
            rid = f"rc{i}"
            if self.store.get_actor(rid) is None:
                self.store.create_actor("respondent", rid, actor_id=rid, token=f"t{rid}")
            self.fin.register_subsidy(
                survey_id=SURVEY, interview_no=f"INT-STRESS-{i:02d}", respondent_id=rid,
                approved_total_cents=10000, subject_code=T, actor_id="fin-1")
            b = self.batch(f"STRESS-{i:02d}", [(f"INT-STRESS-{i:02d}", rid)])
            with lock:
                results.append(b["items"][0]["outcome"])

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(run, range(20)))
        paid = results.count("paid")
        blocked = results.count("insufficient_quota")
        self.assertEqual(paid + blocked, 20, results)
        self.assertEqual(paid, 10, results)
        bal = self.balances()[T]
        self.assertEqual(bal["paid_cents"], 100000)
        self.assertEqual(bal["committed_cents"], 100000)
        self.assertEqual(bal["available_cents"], 0)

    # --------------------------------------------------------- correction flow
    def test_lost_receipt_deducted_then_correction_completes_on_new_subject(self) -> None:
        reg = self.register("INT-X", "resp-1", 10000, T)
        sid = reg["id"]
        self.channel_store.arm_fault("PAY-B1-001", "lose_reply")
        b = self.batch("B1", [("INT-X", "resp-1")])
        item = b["items"][0]
        self.assertEqual(item["outcome"], "awaiting_confirmation")
        p = self.fin.get_payment("PAY-B1-001")
        self.assertEqual(p["state"], "awaiting_confirmation")
        self.assertIsNone(p.get("receipt"))
        # Channel really did debit.
        self.assertEqual(self.channel_store.get("PAY-B1-001")["status"], "deducted")
        # Correction while the old payment is unconfirmed -> pending.
        corr = self.fin.correct_subsidy(sid, approved_total_cents=16000,
                                        subject_code=L, actor_id="fin-1",
                                        note="交通改误工，总额更正")
        self.assertEqual(corr["correction_status"], "pending_confirmation")
        self.assertEqual(corr["current_revision_no"], 1)  # old spec still effective
        self.assertEqual(corr["settlements"][-1]["status"], "pending")
        # Reconcile recovers the receipt and settles the correction.
        rr = self.fin.reconcile_payment("PAY-B1-001", actor_id="fin-1")
        self.assertTrue(rr["resolved"])
        self.assertEqual(rr["channel_status"], "deducted")
        self.assertEqual(rr["settlements"][0]["status"], "completed")
        detail = self.fin.get_subsidy_detail(sid)
        self.assertEqual(detail["current_revision_no"], 2)
        self.assertEqual(detail["approved_total_cents"], 16000)
        self.assertEqual(detail["subject_code"], L)
        self.assertEqual(detail["paid_cents"], 10000)  # locked on old subject
        # Old payment snapshot remains on the original subject.
        old_pay = self.fin.get_payment("PAY-B1-001")
        self.assertEqual(old_pay["subject_code"], T)
        self.assertEqual(old_pay["state"], "paid")
        self.assertIsNotNone(old_pay["channel_receipt_id"])
        # The corrected difference must go through a NEW batch on the new subject.
        b2 = self.batch("B2", [("INT-X", "resp-1")])
        it2 = b2["items"][0]
        self.assertEqual(it2["outcome"], "paid")
        self.assertEqual(it2["amount_cents"], 6000)
        self.assertEqual(it2["subject_code"], L)
        final = self.fin.get_subsidy_detail(sid)
        self.assertEqual(final["paid_cents"], 16000)
        self.assertEqual(final["payable_now_cents"], 0)
        bal = self.balances()
        self.assertEqual(bal[T]["paid_cents"], 10000)   # old money permanently on T
        self.assertEqual(bal[T]["available_cents"], 50000)
        self.assertEqual(bal[L]["paid_cents"], 6000)    # new difference on L
        self.assertEqual(bal[L]["available_cents"], 194000)

    def test_no_channel_record_is_not_void_and_void_settles_full_correction(self) -> None:
        # This scenario uses a 100000-cent traffic quota so the 95000 entry
        # would fit unless the lost 10000 payment still holds quota.
        self.fin.set_quotas(SURVEY, [
            {"subject_code": T, "subject_name": "交通补助", "quota_cents": 100000}])
        reg = self.register("INT-Q", "resp-2", 10000, T)
        sid = reg["id"]
        self.channel_store.arm_fault("PAY-BQ-001", "blackhole")
        b = self.batch("BQ", [("INT-Q", "resp-2")])
        self.assertEqual(b["items"][0]["outcome"], "awaiting_confirmation")
        self.assertIsNone(self.channel_store.get("PAY-BQ-001"))
        # Reconcile against an empty channel keeps the payment reserved.
        rr = self.fin.reconcile_payment("PAY-BQ-001")
        self.assertFalse(rr["resolved"])
        self.assertEqual(rr["reason"], "CHANNEL_NO_RECORD")
        self.assertEqual(self.fin.get_payment("PAY-BQ-001")["state"],
                         "awaiting_confirmation")
        # The awaiting amount still occupies T quota; a 95000 request against
        # the 100000 quota cannot use the 10000 still-possibly-debitable hold.
        self.register("INT-U", "r6", 95000, T)
        bu = self.batch("BU", [("INT-U", "r6")])
        self.assertEqual(bu["items"][0]["outcome"], "insufficient_quota")
        self.assertEqual(bu["items"][0]["detail"]["available_cents"], 90000)
        # Correction to 16000 L is reported pending.
        self.fin.correct_subsidy(sid, approved_total_cents=16000, subject_code=L)
        # Channel-side formal void confirmation (mutex would reject a debit).
        self.channel_store.confirm_void("PAY-BQ-001", "stale sweep confirms void")
        rr2 = self.fin.reconcile_payment("PAY-BQ-001")
        self.assertTrue(rr2["resolved"])
        self.assertEqual(rr2["channel_status"], "void")
        self.assertEqual(rr2["settlements"][0]["status"], "completed")
        detail = self.fin.get_subsidy_detail(sid)
        self.assertEqual(detail["current_revision_no"], 2)
        self.assertEqual(detail["paid_cents"], 0)
        self.assertEqual(detail["voided_cents"], 10000)
        bal = self.balances()
        self.assertEqual(bal[T]["committed_cents"], 0)  # void released the hold
        self.assertEqual(bal[T]["available_cents"], 100000)
        # Now the full corrected amount is payable on the new subject.
        b2 = self.batch("BQ2", [("INT-Q", "resp-2")])
        self.assertEqual(b2["items"][0]["outcome"], "paid")
        self.assertEqual(b2["items"][0]["amount_cents"], 16000)
        self.assertEqual(b2["items"][0]["subject_code"], L)
        bal = self.balances()
        self.assertEqual(bal[L]["paid_cents"], 16000)
        self.assertEqual(bal[T]["paid_cents"], 0)

    def test_correction_below_confirmed_paid_rejected_immediately(self) -> None:
        self.register("INT-Y", "resp-2", 30000, T)
        self.batch("BY", [("INT-Y", "resp-2")])  # fully paid 30000
        sid = self.fin.list_subsidies(SURVEY)[0]["id"]
        with self.assertRaises(ServiceError) as ctx:
            self.fin.correct_subsidy(sid, approved_total_cents=20000, subject_code=T)
        self.assertEqual(ctx.exception.code, "CORRECTED_TOTAL_BELOW_PAID")
        detail = self.fin.get_subsidy_detail(sid)
        self.assertEqual(detail["current_revision_no"], 1)
        self.assertEqual(detail["approved_total_cents"], 30000)

    def test_pending_correction_rejected_when_old_payment_exceeds_new_total(self) -> None:
        reg = self.register("INT-RJ", "resp-3", 10000, T)
        sid = reg["id"]
        self.channel_store.arm_fault("PAY-BR-001", "lose_reply")
        self.batch("BR", [("INT-RJ", "resp-3")])
        # Proposed correction lowers the total below the amount that later
        # turns out to have been debited -- allowed to be *reported* pending.
        corr = self.fin.correct_subsidy(sid, approved_total_cents=5000, subject_code=T)
        self.assertEqual(corr["correction_status"], "pending_confirmation")
        rr = self.fin.reconcile_payment("PAY-BR-001")
        self.assertEqual(rr["settlements"][0]["status"], "rejected")
        detail = self.fin.get_subsidy_detail(sid)
        self.assertEqual(detail["current_revision_no"], 1)  # old spec stays effective
        self.assertEqual(detail["approved_total_cents"], 10000)
        self.assertEqual(detail["settlements"][-1]["status"], "rejected")
        # Finance registers a fresh adequate correction (revision number 3,
        # because v2 was rejected) and then pays the gap.
        corr2 = self.fin.correct_subsidy(sid, approved_total_cents=12000, subject_code=L)
        self.assertEqual(corr2["correction_status"], "completed")
        self.assertEqual(corr2["current_revision_no"], 3)
        b = self.batch("BR2", [("INT-RJ", "resp-3")])
        self.assertEqual(b["items"][0]["outcome"], "paid")
        self.assertEqual(b["items"][0]["amount_cents"], 2000)  # 12000 - 10000 paid
        self.assertEqual(b["items"][0]["subject_code"], L)

    def test_reconcile_channel_unreachable_keeps_awaiting(self) -> None:
        class DeadGateway:
            def submit(self, *a, **k):
                raise ChannelTransportError("connection refused")

            def get_payment(self, no):
                raise ChannelTransportError("connection refused")

        self.fin.channel = DeadGateway()
        self.register("INT-D", "r7", 1000)
        b = self.batch("BD", [("INT-D", "r7")])
        self.assertEqual(b["items"][0]["outcome"], "awaiting_confirmation")
        rr = self.fin.reconcile_payment("PAY-BD-001")
        self.assertFalse(rr["resolved"])
        self.assertEqual(rr["reason"], "CHANNEL_UNREACHABLE")
        self.assertEqual(self.fin.get_payment("PAY-BD-001")["state"],
                         "awaiting_confirmation")

    def test_reconcile_all_sweeps_every_awaiting_payment(self) -> None:
        self.register("INT-RA", "resp-1", 1000, T)
        self.register("INT-RB", "resp-2", 2000, T)
        self.channel_store.arm_fault("PAY-BRA-001", "lose_reply")
        self.channel_store.arm_fault("PAY-BRB-001", "blackhole")
        self.batch("BRA", [("INT-RA", "resp-1")])
        self.batch("BRB", [("INT-RB", "resp-2")])
        sweep = self.fin.reconcile_all()
        self.assertEqual(sweep["scanned"], 2)
        # RA's channel debit is recovered; RB has no channel record and stays.
        self.assertEqual(sweep["resolved"], 1)
        self.assertEqual(sweep["still_unresolved"], 1)
        states = {r["payment"]["payment_no"]: r["payment"]["state"]
                  for r in sweep["results"]}
        self.assertEqual(states["PAY-BRA-001"], "paid")
        self.assertEqual(states["PAY-BRB-001"], "awaiting_confirmation")

    # ------------------------------------------------------------- restart
    def test_finance_and_channel_state_survive_reopen(self) -> None:
        self.register("INT-P", "resp-1", 10000, T)
        self.channel_store.arm_fault("PAY-BP-001", "lose_reply")
        self.batch("BP", [("INT-P", "resp-1")])
        # Simulate restart: reopen both the shared finance DB and channel DB.
        store2 = Store(self.tmp)
        channel2 = ChannelStore(Path(self.tmp) / "channel")
        fin2 = FinanceStore(store2.db_path, DirectChannelGateway(channel2))
        self.assertEqual(len(fin2.list_batches()), 1)
        p = fin2.get_payment("PAY-BP-001")
        self.assertEqual(p["state"], "awaiting_confirmation")
        self.assertEqual(channel2.get("PAY-BP-001")["status"], "deducted")
        rr = fin2.reconcile_payment("PAY-BP-001")
        self.assertTrue(rr["resolved"])
        self.assertEqual(fin2.get_payment("PAY-BP-001")["state"], "paid")
        bal = next(b for b in fin2.balances(SURVEY) if b["subject_code"] == T)
        self.assertEqual(bal["paid_cents"], 10000)


if __name__ == "__main__":
    unittest.main()
