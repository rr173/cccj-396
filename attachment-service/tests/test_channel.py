"""Tests for the persistent mock payout channel: idempotent debit, the
deducted/void mutual-exclusion rule, fault injection and reopen persistence."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.channel import ChannelStore  # noqa: E402
from service.errors import ServiceError  # noqa: E402


class ChannelStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="channel-test-")
        self.store = ChannelStore(self.tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_same_payment_no_debits_at_most_once(self) -> None:
        first = self.store.submit("PAY-1", 10000, "survey/I1/r1")
        self.assertEqual(first["status"], "deducted")
        self.assertFalse(first["idempotent"])
        self.assertTrue(first["receipt"]["receipt_id"].startswith("CHR-"))

        # A repeated submit with the same number (e.g. client retry after a
        # lost reply) returns the original record and creates no second row.
        second = self.store.submit("PAY-1", 10000, "survey/I1/r1")
        self.assertEqual(second["status"], "deducted")
        self.assertTrue(second["idempotent"])
        self.assertEqual(second["receipt"]["receipt_id"], first["receipt"]["receipt_id"])
        rows = self.store.list_payments()
        self.assertEqual([r["payment_no"] for r in rows], ["PAY-1"])
        self.assertEqual(rows[0]["amount_cents"], 10000)

        # A repeated submit carrying a different amount is still the same
        # payment number: the channel never debits twice / never re-prices.
        third = self.store.submit("PAY-1", 999, "other-ref")
        self.assertEqual(third["amount_cents"], 10000)
        self.assertEqual(len(self.store.list_payments()), 1)

    def test_deducted_and_void_are_mutually_exclusive(self) -> None:
        self.store.submit("PAY-PAID", 500)
        with self.assertRaises(ServiceError) as ctx:
            self.store.confirm_void("PAY-PAID", "trying to void a debit")
        self.assertEqual(ctx.exception.code, "CHANNEL_ALREADY_DEDUCTED")
        self.assertEqual(self.store.get("PAY-PAID")["status"], "deducted")

    def test_void_confirmation_creates_terminal_void_and_is_idempotent(self) -> None:
        v1 = self.store.confirm_void("PAY-VOID", "channel sweep confirms no debit")
        self.assertEqual(v1["status"], "void")
        self.assertIsNone(v1["amount_cents"])
        self.assertIn("void", v1["receipt"]["status"])
        # Submitting the same number afterwards must not turn into a debit.
        later = self.store.submit("PAY-VOID", 700)
        self.assertEqual(later["status"], "void")
        self.assertTrue(later["idempotent"])
        v2 = self.store.confirm_void("PAY-VOID", "repeat confirmation")
        self.assertTrue(v2["idempotent"])
        self.assertEqual(len(self.store.list_payments()), 1)

    def test_lose_reply_commits_debit_but_reports_drop(self) -> None:
        self.store.arm_fault("PAY-LOST", "lose_reply")
        result = self.store.submit("PAY-LOST", 1234)
        self.assertEqual(result["dropped"], "lose_reply")
        # The debit is durable even though the reply was "lost".
        rec = self.store.get("PAY-LOST")
        self.assertEqual(rec["status"], "deducted")
        self.assertEqual(rec["amount_cents"], 1234)
        # The one-shot arm is consumed; a later submit is a normal idempotent
        # replay of the existing deduction.
        again = self.store.submit("PAY-LOST", 1234)
        self.assertIsNone(again["dropped"])
        self.assertTrue(again["idempotent"])

    def test_blackhole_persists_nothing(self) -> None:
        self.store.arm_fault("PAY-BH", "blackhole")
        result = self.store.submit("PAY-BH", 999)
        self.assertEqual(result["dropped"], "blackhole")
        self.assertIsNone(self.store.get("PAY-BH"))
        self.assertEqual(self.store.list_payments(), [])

    def test_bad_amounts_and_faults_rejected(self) -> None:
        for bad in (0, -1, 1.5, "100", True):
            with self.assertRaises(ServiceError):
                self.store.submit("PAY-BAD", bad)  # type: ignore[arg-type]
        with self.assertRaises(ServiceError) as ctx:
            self.store.arm_fault("PAY-X", "explode")
        self.assertEqual(ctx.exception.code, "BAD_FAULT")

    def test_channel_state_survives_reopen(self) -> None:
        self.store.submit("PAY-PERSIST", 4242)
        self.store.confirm_void("PAY-VPERSIST")
        reopened = ChannelStore(self.tmp)
        self.assertEqual(reopened.get("PAY-PERSIST")["status"], "deducted")
        self.assertEqual(reopened.get("PAY-PERSIST")["amount_cents"], 4242)
        self.assertEqual(reopened.get("PAY-VPERSIST")["status"], "void")
        self.assertEqual(len(reopened.list_payments()), 2)


if __name__ == "__main__":
    unittest.main()
