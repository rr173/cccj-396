"""Repository-level invariant tests for retention, authorization and the
post-withdrawal completion exception matrix."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.errors import ServiceError  # noqa: E402
from service.store import Store, sha256_bytes  # noqa: E402
from tests.world import (  # noqa: E402
    CORRECTION_CONTENT,
    IDENTICAL_CONTENT,
    bootstrap_world,
    original_path,
    preserve_before_withdrawal,
    upload_chunks,
)


class StoreInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="survey-store-test-")
        self.store = Store(self.tmp)
        self.tokens = bootstrap_world(self.store)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------ isolation
    def test_identical_content_keeps_separate_authorization_and_storage(self) -> None:
        a = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                          content=IDENTICAL_CONTENT, filename="A.txt")
        b = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-2",
                          content=IDENTICAL_CONTENT, filename="B.txt")
        self.store.set_authorization(a, "resp-1", "public")
        self.store.set_authorization(b, "resp-2", "public")

        pa, pb = original_path(self.store, a), original_path(self.store, b)
        self.assertTrue(pa.exists() and pb.exists())
        self.assertNotEqual(pa, pb)
        self.assertNotEqual(pa.stat().st_ino, pb.stat().st_ino)
        self.assertEqual(pa.read_bytes(), IDENTICAL_CONTENT)
        self.assertEqual(pb.read_bytes(), IDENTICAL_CONTENT)

        # Withdraw only A.  B must remain public and byte-identical in its own
        # directory; there is no content-addressed shared blob to break.
        self.store.withdraw(a, "resp-1", "withdraw A")
        att_a = self.store.get_attachment(a)
        att_b = self.store.get_attachment(b)
        self.assertIsNotNone(att_a["withdrawn_at"])
        self.assertEqual(att_a["auth_scope"], "revoked")
        self.assertEqual(att_a["public_indexed"], 0)
        self.assertIsNone(att_b["withdrawn_at"])
        self.assertEqual(att_b["auth_scope"], "public")
        self.assertEqual(att_b["public_indexed"], 1)
        self.assertTrue(self.store.publicly_available(att_b, self.store.get_public_entry(b)))
        self.assertFalse(self.store.publicly_available(att_a, self.store.get_public_entry(a)))

        report = self.store.cleanup_once()
        self.assertFalse(pa.exists(), "withdrawn unpreserved A is purged by one cleanup")
        self.assertTrue(pb.exists(), "still-public B is kept")
        self.assertEqual(pb.read_bytes(), IDENTICAL_CONTENT)
        self.assertIn(a, [x["attachment_id"] for x in report["deleted_originals"]])

    # --------------------------------------------- post-withdrawal completion
    def test_preserved_before_withdrawal_allows_late_completion_into_arb_view(self) -> None:
        a = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                          content=IDENTICAL_CONTENT, only_seqs=[0], complete=False)
        _, pres_id = preserve_before_withdrawal(self.store, aid=a)
        self.store.withdraw(a, "resp-1")

        # Same agent finishes the missing chunks after withdrawal.
        att = self.store.get_attachment(a)
        n = att["total_chunks"]
        for seq in range(1, n):
            start = seq * 48
            self.store.put_chunk(a, seq, IDENTICAL_CONTENT[start:start + 48])
        completed = self.store.complete_upload(a)
        self.assertEqual(completed["status"], "accepted")
        self.assertEqual(completed["sha256"], sha256_bytes(IDENTICAL_CONTENT))
        # Revoked authorization means it never reaches the public index.
        self.assertEqual(completed["public_indexed"], 0)
        self.assertIsNone(self.store.get_public_entry(a))
        pres = self.store.active_preservation(a)
        self.assertIsNotNone(pres) and self.assertEqual(pres["id"], pres_id)
        self.assertEqual(original_path(self.store, a).read_bytes(), IDENTICAL_CONTENT)

    def test_no_preservation_blocks_post_withdrawal_completion(self) -> None:
        b = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-2",
                          content=IDENTICAL_CONTENT, only_seqs=[0], complete=False)
        self.store.withdraw(b, "resp-2")
        with self.assertRaises(ServiceError) as cm:
            self.store.put_chunk(b, 1, IDENTICAL_CONTENT[48:96])
        self.assertEqual(cm.exception.status, 410)
        self.assertEqual(cm.exception.code, "ATTACHMENT_WITHDRAWN")
        with self.assertRaises(ServiceError) as cm2:
            self.store.complete_upload(b)
        self.assertEqual(cm2.exception.status, 409)
        self.assertEqual(cm2.exception.code, "POST_WITHDRAWAL_COMPLETION_DENIED")
        self.assertFalse(original_path(self.store, b).exists())

    def test_preservation_after_withdrawal_does_not_unlock_completion(self) -> None:
        x = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-3",
                          content=IDENTICAL_CONTENT, only_seqs=[0], complete=False)
        self.store.withdraw(x, "resp-3")
        # A dispute + preservation recorded AFTER withdrawal is legally valid
        # (survey still open) but must not satisfy the timing condition.
        dispute = self.store.create_dispute(survey_id="survey-1", title="late dispute",
                                            target_attachment_id=x, arbitrator_id="arb-1")
        self.store.create_preservation(attachment_id=x, dispute_id=dispute["id"],
                                       arbitrator_id="arb-1")
        with self.assertRaises(ServiceError) as cm:
            self.store.complete_upload(x)
        self.assertEqual(cm.exception.code, "POST_WITHDRAWAL_COMPLETION_DENIED")

    def test_preservation_requires_dispute_targeting_this_upload(self) -> None:
        a = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                          content=IDENTICAL_CONTENT)
        b = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-2",
                          content=IDENTICAL_CONTENT)
        dispute = self.store.create_dispute(survey_id="survey-1", title="about B",
                                            target_attachment_id=b, arbitrator_id="arb-1")
        with self.assertRaises(ServiceError) as cm:
            self.store.create_preservation(attachment_id=a, dispute_id=dispute["id"],
                                           arbitrator_id="arb-1")
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(cm.exception.code, "DISPUTE_TARGET_MISMATCH")

    # ------------------------------------------------------------ retention
    def test_cleanup_keeps_active_preservation_then_purges_after_end(self) -> None:
        kept = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                             content=IDENTICAL_CONTENT, filename="kept.txt")
        gone = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-2",
                             content=IDENTICAL_CONTENT, filename="gone.txt")
        corrected = upload_chunks(self.store, agent_id="agent-2", respondent_id="resp-3",
                                  content=CORRECTION_CONTENT, filename="corrected.txt")
        _, pres_id = preserve_before_withdrawal(self.store, aid=kept)
        self.store.withdraw(gone, "resp-2")
        self.store.set_authorization(corrected, "resp-3", "public")
        self.store.set_authorization(corrected, "resp-3", "restricted", note="corrected")

        report = self.store.cleanup_once()
        self.assertTrue(original_path(self.store, kept).exists())
        self.assertFalse(original_path(self.store, gone).exists())
        self.assertFalse(original_path(self.store, corrected).exists())
        kept_ids = {x["attachment_id"] for x in report["kept_preserved_originals"]}
        self.assertIn(kept, kept_ids)

        self.store.end_preservation(pres_id, "arb-1", "done")
        report2 = self.store.cleanup_once()
        self.assertFalse(original_path(self.store, kept).exists())
        self.assertIn(kept, [x["attachment_id"] for x in report2["deleted_originals"]])
        # Idempotent third pass deletes nothing new.
        report3 = self.store.cleanup_once()
        self.assertEqual(report3["deleted_originals"], [])

    def test_cleanup_removes_withdrawn_partial_chunks(self) -> None:
        b = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-2",
                          content=IDENTICAL_CONTENT, only_seqs=[0], complete=False)
        chunk_file = self.store.chunk_path(b, 0)
        self.assertTrue(chunk_file.exists())
        self.store.withdraw(b, "resp-2")
        self.store.cleanup_once()
        self.assertFalse((self.store.chunk_dir / b).exists())

    # ------------------------------------------------------------- restart
    def test_reopen_store_after_restart_preserves_judgements(self) -> None:
        a = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                          content=IDENTICAL_CONTENT, only_seqs=[0], complete=False)
        _, pres_id = preserve_before_withdrawal(self.store, aid=a)
        self.store.withdraw(a, "resp-1")
        # Simulate a process restart: brand-new Store over the same directory.
        reopened = Store(self.tmp)
        att = reopened.get_attachment(a)
        self.assertIsNotNone(att["withdrawn_at"])
        self.assertEqual(att["auth_scope"], "revoked")
        self.assertTrue(reopened.withdrawal_resume_allowed(att))
        pres = reopened.active_preservation(a)
        self.assertEqual(pres["id"], pres_id)
        # Completion works through the reopened store and cleanup keeps it.
        n = att["total_chunks"]
        for seq in range(1, n):
            start = seq * 48
            reopened.put_chunk(a, seq, IDENTICAL_CONTENT[start:start + 48])
        reopened.complete_upload(a)
        reopened.cleanup_once()
        self.assertTrue(original_path(reopened, a).exists())
        self.assertEqual(original_path(reopened, a).read_bytes(), IDENTICAL_CONTENT)

    def test_sealed_survey_rejects_new_preservation(self) -> None:
        a = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                          content=IDENTICAL_CONTENT)
        dispute = self.store.create_dispute(survey_id="survey-1", title="d",
                                            target_attachment_id=a, arbitrator_id="arb-1")
        self.store.seal_survey("survey-1")
        with self.assertRaises(ServiceError) as cm:
            self.store.create_preservation(attachment_id=a, dispute_id=dispute["id"],
                                           arbitrator_id="arb-1")
        self.assertEqual(cm.exception.code, "SURVEY_SEALED")

    def test_chunk_reupload_is_idempotent_and_hash_checked(self) -> None:
        a = upload_chunks(self.store, agent_id="agent-1", respondent_id="resp-1",
                          content=IDENTICAL_CONTENT, only_seqs=[0], complete=False)
        chunk = IDENTICAL_CONTENT[:48]
        first = self.store.put_chunk(a, 0, chunk)
        second = self.store.put_chunk(a, 0, chunk)  # retry of same chunk
        self.assertEqual(first["sha256"], second["sha256"])
        with self.assertRaises(ServiceError) as cm:
            self.store.put_chunk(a, 0, chunk, chunk_sha256="0" * 64)
        self.assertEqual(cm.exception.code, "CHUNK_HASH_MISMATCH")


if __name__ == "__main__":
    unittest.main()
