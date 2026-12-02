"""Finance disbursement domain for the community survey service.

All money is integer **cents** (never float).  The module shares the existing
``service.sqlite3`` database (surveys / actors / audit) and adds the finance
tables.  The payout channel is behind the small gateway interface implemented
by :class:`service.channel.ChannelClient` (HTTP to the independently started
mock channel) or :class:`service.channel.DirectChannelGateway` (in-process
tests).

Core invariants enforced here (and exercised by ``tests/test_finance_*`` and
``service/finance_demo.py``):

* A subsidy is identified by the triple ``(survey_id, interview_no,
  respondent_id)`` -- the same survey/interview/respondent is the same补助.
  Attachment upload/authorization state is never consulted.
* A batch pays only the gap still uncovered for the *currently effective*
  approved revision.  Before every payment an atomic ``BEGIN IMMEDIATE`` claim
  computes the gap against ``paid`` + ``awaiting_confirmation`` payments and
  reserves subject quota in the same transaction, so concurrent batches and
  duplicate submissions can never double-pay or double-occupy quota.
* Subject available quota is
  ``quota - SUM(payments on subject with state paid|awaiting_confirmation)``:
  both already-debited money and money that may still be debited stay charged.
  Voided payments are released.
* Batch items are processed in submission order; an item that cannot get quota
  (or is not registered / has no payable balance) gets its own result and the
  rest of the batch still runs.  A client-supplied ``batch_id`` is an
  idempotency key: replaying it returns the stored original result.
* Corrections keep history.  Confirmed paid amounts are permanently locked to
  their original subject snapshots.  A correction that arrives while an old
  payment is still unconfirmed is recorded as *pending settlement*; it only
  becomes effective after reconciliation determines the old payment was
  deducted (then the new total must be >= confirmed paid, otherwise the
  correction is explicitly rejected) or voided (then the old charge is
  released).  The corrected difference is always paid through a **new** batch.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .channel import ChannelTransportError
from .errors import ServiceError, conflict, forbidden, not_found

BATCH_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SUBJECT_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

PAYMENT_AWAITING = "awaiting_confirmation"
PAYMENT_PAID = "paid"
PAYMENT_VOIDED = "voided"
ACTIVE_PAYMENT_STATES = (PAYMENT_PAID, PAYMENT_AWAITING)

ITEM_OUTCOMES = (
    "paid", "awaiting_confirmation", "voided",
    "insufficient_quota", "no_payable_balance", "not_registered", "error",
)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def as_cents(value: Any, field: str = "amount") -> int:
    """Strict integer-cents validation (bools and floats are rejected)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServiceError(400, "BAD_AMOUNT_CENTS",
                           f"{field} must be an integer number of cents")
    if value < 0:
        raise ServiceError(400, "BAD_AMOUNT_CENTS", f"{field} must be non-negative")
    return value


def require_text(value: Any, field: str, *, max_len: int = 128) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ServiceError(400, "BAD_REQUEST", f"{field} is required and must be a string")
    text = value.strip()
    if len(text) > max_len:
        raise ServiceError(400, "BAD_REQUEST", f"{field} is too long (max {max_len})")
    return text


FINANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS subject_quotas (
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    subject_code TEXT NOT NULL,
    subject_name TEXT NOT NULL,
    quota_cents INTEGER NOT NULL CHECK (quota_cents >= 0),
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (survey_id, subject_code)
);

CREATE TABLE IF NOT EXISTS quota_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    survey_id TEXT NOT NULL,
    subject_code TEXT NOT NULL,
    quota_cents INTEGER NOT NULL CHECK (quota_cents >= 0),
    version INTEGER NOT NULL,
    actor_id TEXT,
    note TEXT,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subsidies (
    id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    interview_no TEXT NOT NULL,
    respondent_id TEXT NOT NULL REFERENCES actors(id),
    current_revision_no INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (survey_id, interview_no, respondent_id)
);

CREATE TABLE IF NOT EXISTS subsidy_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subsidy_id TEXT NOT NULL REFERENCES subsidies(id),
    revision_no INTEGER NOT NULL,
    approved_total_cents INTEGER NOT NULL CHECK (approved_total_cents >= 0),
    subject_code TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('effective','pending','rejected','superseded')),
    settlement_status TEXT NOT NULL DEFAULT 'none'
        CHECK (settlement_status IN ('none','pending','completed','rejected')),
    reason TEXT,
    actor_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (subsidy_id, revision_no)
);

CREATE TABLE IF NOT EXISTS correction_settlements (
    id TEXT PRIMARY KEY,
    subsidy_id TEXT NOT NULL REFERENCES subsidies(id),
    revision_no INTEGER NOT NULL,
    payment_nos_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending','completed','rejected')),
    reason TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    result_json TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    batch_id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    actor_id TEXT,
    note TEXT,
    request_hash TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'processing'
        CHECK (status IN ('processing','completed','failed')),
    result_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    subsidy_id TEXT,
    survey_id TEXT NOT NULL,
    interview_no TEXT NOT NULL,
    respondent_id TEXT NOT NULL,
    requested_cents INTEGER,
    subject_code TEXT,
    outcome TEXT NOT NULL CHECK (outcome IN
        ('processing','paid','awaiting_confirmation','voided','insufficient_quota',
         'no_payable_balance','not_registered','error')),
    payment_no TEXT,
    payment_state TEXT,
    detail_json TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (batch_id, seq)
);

CREATE TABLE IF NOT EXISTS payments (
    payment_no TEXT PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    batch_id TEXT NOT NULL REFERENCES batches(batch_id),
    batch_seq INTEGER NOT NULL,
    subsidy_id TEXT NOT NULL REFERENCES subsidies(id),
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    interview_no TEXT NOT NULL,
    respondent_id TEXT NOT NULL,
    revision_no INTEGER NOT NULL,
    subject_code TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    state TEXT NOT NULL CHECK (state IN
        ('awaiting_confirmation','paid','voided')),
    channel_status TEXT,
    receipt_json TEXT,
    channel_receipt_id TEXT,
    resolve_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    confirmed_at TEXT,
    voided_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_payments_subsidy ON payments(subsidy_id);
CREATE INDEX IF NOT EXISTS ix_payments_state ON payments(state);
CREATE INDEX IF NOT EXISTS ix_payments_survey_subject
    ON payments(survey_id, subject_code, state);
CREATE INDEX IF NOT EXISTS ix_batch_items_batch ON batch_items(batch_id);
CREATE INDEX IF NOT EXISTS ix_revisions_subsidy ON subsidy_revisions(subsidy_id);
"""


class FinanceStore:
    """Finance ledger against the shared survey SQLite database."""

    def __init__(self, db_path: str | Path, channel: Any):
        self.db_path = Path(db_path)
        self.channel = channel
        self._init_schema()

    # ------------------------------------------------------------- infrastructure
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(FINANCE_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _audit(self, conn: sqlite3.Connection, actor_id: str | None, role: str | None,
               action: str, target_type: str | None = None, target_id: str | None = None,
               detail: str | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_log(at, actor_id, role, action, target_type, target_id, detail)"
            " VALUES (?,?,?,?,?,?,?)",
            (now_iso(), actor_id, role or "finance", action, target_type, target_id, detail),
        )

    def _survey(self, conn: sqlite3.Connection, survey_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM surveys WHERE id=?", (survey_id,)).fetchone()

    def _respondent(self, conn: sqlite3.Connection, respondent_id: str) -> sqlite3.Row | None:
        return conn.execute("SELECT * FROM actors WHERE id=?", (respondent_id,)).fetchone()

    # ------------------------------------------------------------------ quotas
    def set_quotas(self, survey_id: str, subjects: list[dict[str, Any]],
                   actor_id: str | None = None, note: str | None = None) -> dict[str, Any]:
        survey_id = require_text(survey_id, "survey_id")
        if not isinstance(subjects, list) or not subjects:
            raise ServiceError(400, "BAD_QUOTAS", "subjects must be a non-empty list")
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw in subjects:
            if not isinstance(raw, dict):
                raise ServiceError(400, "BAD_QUOTAS", "each subject must be an object")
            code = require_text(raw.get("subject_code"), "subject_code", max_len=32)
            if not SUBJECT_CODE_RE.match(code):
                raise ServiceError(400, "BAD_SUBJECT_CODE",
                                   "subject_code may only contain letters, digits, '_' and '-'")
            name = require_text(raw.get("subject_name"), "subject_name", max_len=64)
            quota = as_cents(raw.get("quota_cents"), "quota_cents")
            if code in seen:
                raise ServiceError(400, "DUP_SUBJECT", f"duplicate subject_code {code}")
            seen.add(code)
            normalized.append({"code": code, "name": name, "quota_cents": quota})

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if self._survey(conn, survey_id) is None:
                raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
            ts = now_iso()
            for s in normalized:
                row = conn.execute(
                    "SELECT * FROM subject_quotas WHERE survey_id=? AND subject_code=?",
                    (survey_id, s["code"]),
                ).fetchone()
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO subject_quotas(survey_id, subject_code, subject_name,
                            quota_cents, version, updated_by, created_at, updated_at)
                        VALUES (?,?,?,?,1,?,?,?)
                        """,
                        (survey_id, s["code"], s["name"], s["quota_cents"],
                         actor_id, ts, ts),
                    )
                    version = 1
                    changed = True
                else:
                    changed = row["quota_cents"] != s["quota_cents"] or row["subject_name"] != s["name"]
                    version = row["version"] + 1 if changed else row["version"]
                    conn.execute(
                        """
                        UPDATE subject_quotas SET subject_name=?, quota_cents=?,
                            version=?, updated_by=?, updated_at=?
                        WHERE survey_id=? AND subject_code=?
                        """,
                        (s["name"], s["quota_cents"], version, actor_id, ts,
                         survey_id, s["code"]),
                    )
                if changed:
                    conn.execute(
                        """
                        INSERT INTO quota_events(survey_id, subject_code, quota_cents, version,
                            actor_id, note, at) VALUES (?,?,?,?,?,?,?)
                        """,
                        (survey_id, s["code"], s["quota_cents"], version,
                         actor_id, note, ts),
                    )
            self._audit(conn, actor_id, "finance", "finance.quota.set", "survey", survey_id,
                        json.dumps([{k: s[k] for k in ("code", "quota_cents")}
                                    for s in normalized], ensure_ascii=False))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return {"survey_id": survey_id, "quotas": self.balances(survey_id)}

    def _subject_usage(self, conn: sqlite3.Connection, survey_id: str,
                        subject_code: str) -> dict[str, int]:
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN state='paid' THEN amount_cents ELSE 0 END), 0) AS paid,
              COALESCE(SUM(CASE WHEN state='awaiting_confirmation' THEN amount_cents ELSE 0 END), 0) AS awaiting
            FROM payments
            WHERE survey_id=? AND subject_code=? AND state IN ('paid','awaiting_confirmation')
            """,
            (survey_id, subject_code),
        ).fetchone()
        paid = int(row["paid"])
        awaiting = int(row["awaiting"])
        return {"paid_cents": paid, "awaiting_cents": awaiting,
                "committed_cents": paid + awaiting}

    def balances(self, survey_id: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM subject_quotas WHERE survey_id=? ORDER BY created_at, subject_code",
                (survey_id,),
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                q = dict(r)
                usage = self._subject_usage(conn, survey_id, q["subject_code"])
                quota = int(q["quota_cents"])
                out.append({
                    "survey_id": survey_id,
                    "subject_code": q["subject_code"],
                    "subject_name": q["subject_name"],
                    "quota_cents": quota,
                    "version": q["version"],
                    "paid_cents": usage["paid_cents"],
                    "awaiting_confirmation_cents": usage["awaiting_cents"],
                    "committed_cents": usage["committed_cents"],
                    "available_cents": quota - usage["committed_cents"],
                    "updated_at": q["updated_at"],
                })
            return out
        finally:
            conn.close()

    def quota_map(self, conn: sqlite3.Connection, survey_id: str) -> dict[str, sqlite3.Row]:
        rows = conn.execute(
            "SELECT * FROM subject_quotas WHERE survey_id=?", (survey_id,)
        ).fetchall()
        return {r["subject_code"]: r for r in rows}

    # --------------------------------------------------------------- subsidies
    def register_subsidy(self, *, survey_id: str, interview_no: str, respondent_id: str,
                         approved_total_cents: Any, subject_code: str,
                         actor_id: str | None = None, note: str | None = None) -> dict[str, Any]:
        """Register a newly approved subsidy, or correct the same identity.

        The identity triple is the stable key.  Re-submitting the exact same
        total/subject is a no-op; a changed spec creates a new revision and
        follows the correction/settlement rules.
        """
        survey_id = require_text(survey_id, "survey_id")
        interview_no = require_text(interview_no, "interview_no", max_len=64)
        respondent_id = require_text(respondent_id, "respondent_id")
        subject_code = require_text(subject_code, "subject_code", max_len=32)
        if not SUBJECT_CODE_RE.match(subject_code):
            raise ServiceError(400, "BAD_SUBJECT_CODE",
                               "subject_code may only contain letters, digits, '_' and '-'")
        total = as_cents(approved_total_cents, "approved_total_cents")
        if total <= 0:
            raise ServiceError(400, "BAD_AMOUNT",
                               "approved_total_cents must be a positive integer of cents")

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if self._survey(conn, survey_id) is None:
                raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
            resp = self._respondent(conn, respondent_id)
            if resp is None:
                raise not_found("RESPONDENT_NOT_FOUND",
                                f"respondent {respondent_id} does not exist")
            if resp["role"] != "respondent":
                raise forbidden("RESPONDENT_REQUIRED",
                                "subsidy must be tied to an existing respondent actor")
            quotas = self.quota_map(conn, survey_id)
            if subject_code not in quotas:
                raise conflict(
                    "SUBJECT_QUOTA_NOT_FOUND",
                    f"subject {subject_code!r} has no quota set for survey {survey_id}; "
                    "finance must set per-subject quotas first",
                    subject_code=subject_code,
                    configured=sorted(quotas.keys()),
                )

            sub = conn.execute(
                "SELECT * FROM subsidies WHERE survey_id=? AND interview_no=? AND respondent_id=?",
                (survey_id, interview_no, respondent_id),
            ).fetchone()
            ts = now_iso()

            if sub is None:
                sid = new_id("sub")
                conn.execute(
                    """
                    INSERT INTO subsidies(id, survey_id, interview_no, respondent_id,
                        current_revision_no, created_by, created_at, updated_at)
                    VALUES (?,?,?,?,1,?,?,?)
                    """,
                    (sid, survey_id, interview_no, respondent_id, actor_id, ts, ts),
                )
                conn.execute(
                    """
                    INSERT INTO subsidy_revisions(subsidy_id, revision_no, approved_total_cents,
                        subject_code, status, settlement_status, reason, actor_id, created_at)
                    VALUES (?,1,?,?, 'effective','none', ?, ?, ?)
                    """,
                    (sid, total, subject_code, note or "initial approval registration",
                     actor_id, ts),
                )
                self._audit(conn, actor_id, "finance", "finance.subsidy.register",
                            "subsidy", sid,
                            f"interview={interview_no} respondent={respondent_id} "
                            f"total={total} subject={subject_code}")
                conn.commit()
                return self.get_subsidy_detail(sid, changed=True, correction_status="effective")

            sid = sub["id"]
            current = conn.execute(
                "SELECT * FROM subsidy_revisions WHERE subsidy_id=? AND revision_no=?",
                (sid, sub["current_revision_no"]),
            ).fetchone()
            assert current is not None
            if current["approved_total_cents"] == total and current["subject_code"] == subject_code:
                conn.commit()
                return self.get_subsidy_detail(sid, changed=False,
                                               correction_status="unchanged")

            paid_row = conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) AS s FROM payments "
                "WHERE subsidy_id=? AND state='paid'", (sid,),
            ).fetchone()
            confirmed_paid = int(paid_row["s"])
            if total < confirmed_paid:
                raise conflict(
                    "CORRECTED_TOTAL_BELOW_PAID",
                    "corrected approved total cannot be lower than the amount already "
                    "confirmed as paid; paid amounts are permanently charged",
                    corrected_total_cents=total, confirmed_paid_cents=confirmed_paid,
                )

            awaiting = conn.execute(
                "SELECT payment_no FROM payments WHERE subsidy_id=? "
                "AND state='awaiting_confirmation' ORDER BY created_at, payment_no",
                (sid,),
            ).fetchall()
            # Revision numbers are monotonic per subsidy even when an earlier
            # proposed revision was rejected and the effective pointer stayed
            # on an older revision.
            max_rev = conn.execute(
                "SELECT COALESCE(MAX(revision_no), 0) AS m FROM subsidy_revisions "
                "WHERE subsidy_id=?", (sid,)).fetchone()["m"]
            new_no = int(max_rev) + 1

            if not awaiting:
                conn.execute(
                    """
                    INSERT INTO subsidy_revisions(subsidy_id, revision_no, approved_total_cents,
                        subject_code, status, settlement_status, reason, actor_id, created_at)
                    VALUES (?,?,?,?, 'effective','completed', ?, ?, ?)
                    """,
                    (sid, new_no, total, subject_code,
                     note or f"correction v{new_no}: {current['approved_total_cents']}"
                             f"{current['subject_code']} -> {total}{subject_code}",
                     actor_id, ts),
                )
                conn.execute(
                    "UPDATE subsidy_revisions SET status='superseded' "
                    "WHERE subsidy_id=? AND revision_no=?",
                    (sid, current["revision_no"]),
                )
                conn.execute(
                    "UPDATE subsidies SET current_revision_no=?, updated_at=? WHERE id=?",
                    (new_no, ts, sid),
                )
                self._audit(conn, actor_id, "finance", "finance.subsidy.correct",
                            "subsidy", sid,
                            f"v{current['revision_no']}->v{new_no} "
                            f"{current['approved_total_cents']}{current['subject_code']} "
                            f"->{total}{subject_code}")
                conn.commit()
                return self.get_subsidy_detail(sid, changed=True,
                                               correction_status="completed")

            # An old payment may still debit: record the correction as pending
            # and keep the previous effective revision until settlement.
            nos = [r["payment_no"] for r in awaiting]
            cs_id = new_id("cs")
            conn.execute(
                """
                INSERT INTO subsidy_revisions(subsidy_id, revision_no, approved_total_cents,
                    subject_code, status, settlement_status, reason, actor_id, created_at)
                VALUES (?,?,?,?, 'pending','pending', ?, ?, ?)
                """,
                (sid, new_no, total, subject_code,
                 note or f"correction v{new_no} pending settlement of {','.join(nos)}",
                 actor_id, ts),
            )
            conn.execute(
                """
                INSERT INTO correction_settlements(id, subsidy_id, revision_no,
                    payment_nos_json, status, reason, created_at)
                VALUES (?,?,?, ?, 'pending', ?, ?)
                """,
                (cs_id, sid, new_no, json.dumps(nos, ensure_ascii=False),
                 "waiting for channel confirmation of old payment(s)", ts),
            )
            conn.execute("UPDATE subsidies SET updated_at=? WHERE id=?", (ts, sid))
            self._audit(conn, actor_id, "finance", "finance.subsidy.correction_pending",
                        "subsidy", sid,
                        f"v{new_no} {total}{subject_code}; linked={','.join(nos)}")
            conn.commit()
            return self.get_subsidy_detail(sid, changed=True,
                                           correction_status="pending_confirmation")
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def correct_subsidy(self, subsidy_id: str, *, approved_total_cents: Any,
                        subject_code: str, actor_id: str | None = None,
                        note: str | None = None) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM subsidies WHERE id=?", (subsidy_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            raise not_found("SUBSIDY_NOT_FOUND", f"subsidy {subsidy_id} not found")
        return self.register_subsidy(
            survey_id=row["survey_id"], interview_no=row["interview_no"],
            respondent_id=row["respondent_id"],
            approved_total_cents=approved_total_cents, subject_code=subject_code,
            actor_id=actor_id, note=note)

    def _subsidy_aggregates(self, conn: sqlite3.Connection, sid: str) -> dict[str, int]:
        row = conn.execute(
            """
            SELECT
              COALESCE(SUM(CASE WHEN state='paid' THEN amount_cents ELSE 0 END),0) AS paid,
              COALESCE(SUM(CASE WHEN state='awaiting_confirmation' THEN amount_cents ELSE 0 END),0) AS awaiting,
              COALESCE(SUM(CASE WHEN state='voided' THEN amount_cents ELSE 0 END),0) AS voided
            FROM payments WHERE subsidy_id=?
            """,
            (sid,),
        ).fetchone()
        return {"paid_cents": int(row["paid"]),
                "awaiting_confirmation_cents": int(row["awaiting"]),
                "voided_cents": int(row["voided"])}

    def get_subsidy_detail(self, subsidy_id: str, *, changed: bool | None = None,
                           correction_status: str | None = None) -> dict[str, Any]:
        conn = self._connect()
        try:
            sub = conn.execute("SELECT * FROM subsidies WHERE id=?", (subsidy_id,)).fetchone()
            if sub is None:
                raise not_found("SUBSIDY_NOT_FOUND", f"subsidy {subsidy_id} not found")
            sub_d = dict(sub)
            revisions = [dict(r) for r in conn.execute(
                "SELECT * FROM subsidy_revisions WHERE subsidy_id=? ORDER BY revision_no",
                (subsidy_id,)).fetchall()]
            payments = []
            for r in conn.execute(
                "SELECT * FROM payments WHERE subsidy_id=? ORDER BY created_at, payment_no",
                (subsidy_id,),
            ).fetchall():
                p = dict(r)
                if p.get("receipt_json"):
                    p["receipt"] = json.loads(p.pop("receipt_json"))
                else:
                    p.pop("receipt_json", None)
                payments.append(p)
            settlements = [dict(r) for r in conn.execute(
                "SELECT * FROM correction_settlements WHERE subsidy_id=? ORDER BY created_at",
                (subsidy_id,)).fetchall()]
            for cs in settlements:
                cs["payment_nos"] = json.loads(cs.pop("payment_nos_json"))
                if cs.get("result_json"):
                    cs["result"] = json.loads(cs.pop("result_json"))
                else:
                    cs.pop("result_json", None)
            agg = self._subsidy_aggregates(conn, subsidy_id)
            current = next((r for r in revisions
                            if r["revision_no"] == sub_d["current_revision_no"]), None)
        finally:
            conn.close()
        current_total = int(current["approved_total_cents"]) if current else 0
        current_subject = current["subject_code"] if current else None
        detail: dict[str, Any] = {
            **sub_d,
            "current_revision": current,
            "approved_total_cents": current_total,
            "subject_code": current_subject,
            **agg,
            # Literal unpaid gap vs confirmed actual payment.
            "unpaid_difference_cents": max(0, current_total - agg["paid_cents"]),
            # Amount a new batch may claim now without double-covering an
            # in-flight payment.
            "payable_now_cents": max(
                0, current_total - agg["paid_cents"] - agg["awaiting_confirmation_cents"]),
            "revisions": revisions,
            "settlements": settlements,
            "payments": payments,
        }
        if changed is not None:
            detail["changed"] = changed
        if correction_status is not None:
            detail["correction_status"] = correction_status
        return detail

    def list_subsidies(self, survey_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            sql = [
                "SELECT s.*, r.approved_total_cents AS approved_total_cents,",
                "       r.subject_code AS subject_code, r.status AS revision_status",
                "FROM subsidies s",
                "JOIN subsidy_revisions r ON r.subsidy_id=s.id",
                "  AND r.revision_no=s.current_revision_no",
            ]
            params: list[Any] = []
            if survey_id:
                sql.append("WHERE s.survey_id=?")
                params.append(survey_id)
            sql.append("ORDER BY s.created_at, s.id")
            rows = conn.execute("\n".join(sql), params).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                agg = self._subsidy_aggregates(conn, d["id"])
                d.update(agg)
                d["unpaid_difference_cents"] = max(
                    0, int(d["approved_total_cents"]) - agg["paid_cents"])
                d["payable_now_cents"] = max(
                    0, int(d["approved_total_cents"])
                    - agg["paid_cents"] - agg["awaiting_confirmation_cents"])
                out.append(d)
            return out
        finally:
            conn.close()

    # ------------------------------------------------------------------ batches
    def _request_hash(self, survey_id: str, items: list[dict[str, str]]) -> str:
        canonical = json.dumps(
            {"survey_id": survey_id,
             "items": [{"interview_no": i["interview_no"],
                        "respondent_id": i["respondent_id"]} for i in items]},
            ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def submit_batch(self, *, batch_id: str | None, survey_id: str,
                      items: list[dict[str, Any]], actor_id: str | None = None,
                      note: str | None = None) -> dict[str, Any]:
        survey_id = require_text(survey_id, "survey_id")
        if not isinstance(items, list) or not items:
            raise ServiceError(400, "BAD_BATCH", "items must be a non-empty list")
        if len(items) > 500:
            raise ServiceError(400, "BAD_BATCH", "at most 500 items per batch")
        normalized: list[dict[str, str]] = []
        for idx, raw in enumerate(items, start=1):
            if not isinstance(raw, dict):
                raise ServiceError(400, "BAD_BATCH_ITEM", f"item {idx} must be an object")
            ino = require_text(raw.get("interview_no"), f"item[{idx}].interview_no", max_len=64)
            rid = require_text(raw.get("respondent_id"), f"item[{idx}].respondent_id")
            normalized.append({"interview_no": ino, "respondent_id": rid})

        if batch_id is None:
            batch_id = "batch_" + uuid.uuid4().hex[:16]
        batch_id = require_text(batch_id, "batch_id", max_len=64)
        if not BATCH_ID_RE.match(batch_id):
            raise ServiceError(400, "BAD_BATCH_ID",
                               "batch_id may only contain letters, digits, '_' and '-'")
        request_hash = self._request_hash(survey_id, normalized)
        submitted_at = now_iso()

        conn = self._connect()
        try:
            try:
                conn.execute(
                    """
                    INSERT INTO batches(batch_id, survey_id, actor_id, note, request_hash,
                        status, result_json, created_at)
                    VALUES (?,?,?,?,?, 'processing','{}',?)
                    """,
                    (batch_id, survey_id, actor_id, note, request_hash, submitted_at),
                )
                self._audit(conn, actor_id, "finance", "finance.batch.submit",
                            "batch", batch_id, f"items={len(normalized)}")
                conn.commit()
            except sqlite3.IntegrityError:
                # Concurrent replay of the same client batch id.
                conn.rollback()
                row = conn.execute("SELECT * FROM batches WHERE batch_id=?",
                                   (batch_id,)).fetchone()
                if row is None:  # pragma: no cover - race impossible after integrity error
                    raise
                if row["request_hash"] != request_hash:
                    raise conflict("BATCH_ID_PAYLOAD_MISMATCH",
                                  "batch_id was already used with a different item set",
                                  batch_id=batch_id)
                if row["status"] != "completed":
                    raise conflict(
                        "BATCH_ID_IN_PROGRESS",
                        "a batch with this id is still being processed; query its "
                        "result at GET /finance/batches/{batch_id} before resending",
                        batch_id=batch_id, status=row["status"])
                stored = json.loads(row["result_json"])
                stored["replayed"] = True
                return stored
        finally:
            conn.close()

        results: list[dict[str, Any]] = []
        counts = {k: 0 for k in ITEM_OUTCOMES}
        for seq, item in enumerate(normalized, start=1):
            r = self._process_batch_item(batch_id=batch_id, seq=seq,
                                          survey_id=survey_id, item=item,
                                          actor_id=actor_id)
            results.append(r)
            counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1

        result = {
            "batch_id": batch_id,
            "survey_id": survey_id,
            "status": "completed",
            "replayed": False,
            "submitted_at": submitted_at,
            "completed_at": now_iso(),
            "note": note,
            "summary": {"items": len(results), **counts},
            "items": results,
        }
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE batches SET status='completed', result_json=?, completed_at=? "
                "WHERE batch_id=?",
                (json.dumps(result, ensure_ascii=False), result["completed_at"], batch_id),
            )
            self._audit(conn, actor_id, "finance", "finance.batch.complete",
                        "batch", batch_id, json.dumps(counts, ensure_ascii=False))
            conn.commit()
        finally:
            conn.close()
        return result

    def _insert_item_row(self, conn: sqlite3.Connection, *, batch_id: str, seq: int,
                         subsidy_id: str | None, survey_id: str, interview_no: str,
                         respondent_id: str, requested_cents: int | None,
                         subject_code: str | None, outcome: str,
                         payment_no: str | None, payment_state: str | None,
                         detail: dict[str, Any] | None) -> None:
        conn.execute(
            """
            INSERT INTO batch_items(batch_id, seq, subsidy_id, survey_id, interview_no,
                respondent_id, requested_cents, subject_code, outcome, payment_no,
                payment_state, detail_json, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(batch_id, seq) DO UPDATE SET
                subsidy_id=excluded.subsidy_id, requested_cents=excluded.requested_cents,
                subject_code=excluded.subject_code, outcome=excluded.outcome,
                payment_no=excluded.payment_no, payment_state=excluded.payment_state,
                detail_json=excluded.detail_json
            """,
            (batch_id, seq, subsidy_id, survey_id, interview_no, respondent_id,
             requested_cents, subject_code, outcome, payment_no, payment_state,
             json.dumps(detail or {}, ensure_ascii=False), now_iso()),
        )

    def _update_item_after_channel(self, conn: sqlite3.Connection, *, batch_id: str, seq: int,
                                   outcome: str, payment_state: str,
                                   detail: dict[str, Any]) -> None:
        conn.execute(
            "UPDATE batch_items SET outcome=?, payment_state=?, detail_json=? "
            "WHERE batch_id=? AND seq=?",
            (outcome, payment_state, json.dumps(detail, ensure_ascii=False), batch_id, seq),
        )

    def _process_batch_item(self, *, batch_id: str, seq: int, survey_id: str,
                            item: dict[str, str], actor_id: str | None) -> dict[str, Any]:
        interview_no = item["interview_no"]
        respondent_id = item["respondent_id"]
        base: dict[str, Any] = {
            "seq": seq, "survey_id": survey_id,
            "interview_no": interview_no, "respondent_id": respondent_id,
        }
        sub_id: str | None = None
        subject_code: str | None = None
        amount: int | None = None
        payment_no = f"PAY-{batch_id}-{seq:03d}"

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            sub = conn.execute(
                "SELECT * FROM subsidies WHERE survey_id=? AND interview_no=? AND respondent_id=?",
                (survey_id, interview_no, respondent_id),
            ).fetchone()
            if sub is None:
                detail = {"reason": "subsidy identity (survey, interview_no, respondent_id) "
                                    "has not been registered by finance"}
                self._insert_item_row(conn, batch_id=batch_id, seq=seq, subsidy_id=None,
                                      survey_id=survey_id, interview_no=interview_no,
                                      respondent_id=respondent_id, requested_cents=None,
                                      subject_code=None, outcome="not_registered",
                                      payment_no=None, payment_state=None, detail=detail)
                conn.commit()
                return {**base, "subsidy_id": None, "outcome": "not_registered",
                        "amount_cents": None, "subject_code": None,
                        "payment_no": None, "payment_state": None, "detail": detail}

            sub_id = sub["id"]
            rev = conn.execute(
                "SELECT * FROM subsidy_revisions WHERE subsidy_id=? AND revision_no=?",
                (sub_id, sub["current_revision_no"]),
            ).fetchone()
            assert rev is not None and rev["status"] == "effective"
            subject_code = rev["subject_code"]

            agg = self._subsidy_aggregates(conn, sub_id)
            amount = int(rev["approved_total_cents"]) - agg["paid_cents"] \
                - agg["awaiting_confirmation_cents"]
            if amount <= 0:
                detail = {
                    "reason": "no payable balance: approved total is already covered by "
                             "paid and/or in-flight payments",
                    "approved_total_cents": int(rev["approved_total_cents"]),
                    **agg, "subject_code": subject_code,
                }
                self._insert_item_row(conn, batch_id=batch_id, seq=seq, subsidy_id=sub_id,
                                      survey_id=survey_id, interview_no=interview_no,
                                      respondent_id=respondent_id, requested_cents=0,
                                      subject_code=subject_code,
                                      outcome="no_payable_balance",
                                      payment_no=None, payment_state=None, detail=detail)
                conn.commit()
                return {**base, "subsidy_id": sub_id,
                        "outcome": "no_payable_balance", "amount_cents": 0,
                        "subject_code": subject_code,
                        "payment_no": None, "payment_state": None, "detail": detail}

            quota_row = conn.execute(
                "SELECT * FROM subject_quotas WHERE survey_id=? AND subject_code=?",
                (survey_id, subject_code),
            ).fetchone()
            if quota_row is None:  # defensive; registration enforces this
                raise conflict("SUBJECT_QUOTA_NOT_FOUND",
                               f"subject {subject_code!r} has no quota",
                               subject_code=subject_code)
            usage = self._subject_usage(conn, survey_id, subject_code)
            quota = int(quota_row["quota_cents"])
            available = quota - usage["committed_cents"]
            if amount > available:
                detail = {
                    "reason": "subject quota insufficient in submission order",
                    "subject_code": subject_code,
                    "quota_cents": quota,
                    "paid_cents": usage["paid_cents"],
                    "awaiting_confirmation_cents": usage["awaiting_cents"],
                    "committed_cents": usage["committed_cents"],
                    "available_cents": available,
                    "requested_cents": amount,
                }
                self._insert_item_row(conn, batch_id=batch_id, seq=seq, subsidy_id=sub_id,
                                      survey_id=survey_id, interview_no=interview_no,
                                      respondent_id=respondent_id, requested_cents=amount,
                                      subject_code=subject_code,
                                      outcome="insufficient_quota",
                                      payment_no=None, payment_state=None, detail=detail)
                self._audit(conn, actor_id, "finance", "finance.batch.item_blocked",
                            "batch_item", f"{batch_id}#{seq}",
                            f"insufficient quota {subject_code}: need {amount} "
                            f"available {available}")
                conn.commit()
                return {**base, "subsidy_id": sub_id, "outcome": "insufficient_quota",
                        "amount_cents": amount, "subject_code": subject_code,
                        "payment_no": None, "payment_state": None, "detail": detail}

            existing = conn.execute(
                "SELECT * FROM payments WHERE payment_no=?", (payment_no,)).fetchone()
            if existing is not None:
                # Same deterministic payment number already reserved (only possible
                # if this exact batch item was processed before).  Do not re-call.
                self._insert_item_row(
                    conn, batch_id=batch_id, seq=seq, subsidy_id=sub_id,
                    survey_id=survey_id, interview_no=interview_no,
                    respondent_id=respondent_id, requested_cents=existing["amount_cents"],
                    subject_code=existing["subject_code"],
                    outcome=("paid" if existing["state"] == PAYMENT_PAID
                             else "voided" if existing["state"] == PAYMENT_VOIDED
                             else "awaiting_confirmation"),
                    payment_no=payment_no, payment_state=existing["state"],
                    detail={"reason": "payment number already exists; not re-issued"})
                conn.commit()
                return {**base, "subsidy_id": sub_id,
                        "outcome": ("paid" if existing["state"] == PAYMENT_PAID
                                    else "voided" if existing["state"] == PAYMENT_VOIDED
                                    else "awaiting_confirmation"),
                        "amount_cents": existing["amount_cents"],
                        "subject_code": existing["subject_code"],
                        "payment_no": payment_no, "payment_state": existing["state"]}

            pay_id = new_id("pay")
            ts = now_iso()
            conn.execute(
                """
                INSERT INTO payments(payment_no, id, batch_id, batch_seq, subsidy_id,
                    survey_id, interview_no, respondent_id, revision_no, subject_code,
                    amount_cents, state, created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?, 'awaiting_confirmation', ?,?)
                """,
                (payment_no, pay_id, batch_id, seq, sub_id, survey_id, interview_no,
                 respondent_id, int(rev["revision_no"]), subject_code, amount, ts, ts),
            )
            self._insert_item_row(conn, batch_id=batch_id, seq=seq, subsidy_id=sub_id,
                                  survey_id=survey_id, interview_no=interview_no,
                                  respondent_id=respondent_id, requested_cents=amount,
                                  subject_code=subject_code, outcome="processing",
                                  payment_no=payment_no,
                                  payment_state=PAYMENT_AWAITING,
                                  detail={"reserved": True})
            self._audit(conn, actor_id, "finance", "finance.payment.reserve",
                        "payment", payment_no,
                        f"amount={amount} subject={subject_code} revision=v{rev['revision_no']}")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        # The channel call happens outside the DB write transaction so a slow
        # channel never holds the SQLite write lock.  The reservation row is
        # already committed, which is what makes the quota/concurrency
        # guarantees hold even if this call loses its reply.
        payee_ref = f"{survey_id}/{interview_no}/{respondent_id}"
        try:
            ch_result = self.channel.submit(payment_no, amount, payee_ref=payee_ref)
        except ChannelTransportError as exc:
            note = f"channel reply lost / unreachable: {exc}"[:500]
            self._mark_transport_unknown(payment_no, note)
            detail = {"channel_error": note}
            self._update_item_simple(batch_id, seq, outcome="awaiting_confirmation",
                                      payment_state=PAYMENT_AWAITING, detail=detail)
            return {**base, "subsidy_id": sub_id, "outcome": "awaiting_confirmation",
                    "amount_cents": amount, "subject_code": subject_code,
                    "payment_no": payment_no, "payment_state": PAYMENT_AWAITING,
                    "detail": detail}

        if ch_result.get("status") == "deducted":
            receipt = ch_result.get("receipt") or {}
            settlements = self._apply_channel_terminal(
                payment_no, PAYMENT_PAID, ch_result, actor_id=actor_id)
            detail = {"receipt_id": receipt.get("receipt_id"),
                      "deducted_at": receipt.get("deducted_at"),
                      "channel": receipt.get("channel")}
            self._update_item_simple(batch_id, seq, outcome="paid",
                                      payment_state=PAYMENT_PAID, detail=detail)
            return {**base, "subsidy_id": sub_id, "outcome": "paid",
                    "amount_cents": amount, "subject_code": subject_code,
                    "payment_no": payment_no, "payment_state": PAYMENT_PAID,
                    "receipt": receipt, "settlements": settlements, "detail": detail}

        # The channel answered with a void record (or a non-deducted terminal).
        settlements = self._apply_channel_terminal(
            payment_no, PAYMENT_VOIDED, ch_result, actor_id=actor_id)
        detail = {"channel_status": "void", "receipt": ch_result.get("receipt")}
        self._update_item_simple(batch_id, seq, outcome="voided",
                                 payment_state=PAYMENT_VOIDED, detail=detail)
        return {**base, "subsidy_id": sub_id, "outcome": "voided",
                "amount_cents": amount, "subject_code": subject_code,
                "payment_no": payment_no, "payment_state": PAYMENT_VOIDED,
                "receipt": ch_result.get("receipt"), "settlements": settlements,
                "detail": detail}

    def _update_item_simple(self, batch_id: str, seq: int, *, outcome: str,
                            payment_state: str, detail: dict[str, Any]) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE batch_items SET outcome=?, payment_state=?, detail_json=? "
                "WHERE batch_id=? AND seq=?",
                (outcome, payment_state, json.dumps(detail, ensure_ascii=False),
                 batch_id, seq),
            )
            conn.commit()
        finally:
            conn.close()

    def _mark_transport_unknown(self, payment_no: str, note: str) -> None:
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE payments SET resolve_note=?, updated_at=? WHERE payment_no=?",
                (note, now_iso(), payment_no),
            )
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------- reconciliation
    def _apply_channel_terminal(self, payment_no: str, state: str,
                                 channel_record: dict[str, Any], *,
                                 actor_id: str | None = None) -> list[dict[str, Any]]:
        """Mark a payment terminal from a channel answer and settle corrections."""
        receipt = channel_record.get("receipt") or channel_record
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            p = conn.execute("SELECT * FROM payments WHERE payment_no=?",
                            (payment_no,)).fetchone()
            if p is None:
                raise not_found("PAYMENT_NOT_FOUND", f"payment {payment_no} not found")
            ts = now_iso()
            if state == PAYMENT_PAID:
                ch_amount = channel_record.get("amount_cents")
                if ch_amount is not None and int(ch_amount) != int(p["amount_cents"]):
                    raise conflict(
                        "CHANNEL_AMOUNT_MISMATCH",
                        "channel deduction amount does not match the finance payment",
                        payment_no=payment_no, finance_cents=p["amount_cents"],
                        channel_cents=ch_amount)
                conn.execute(
                    """
                    UPDATE payments SET state='paid', channel_status='deducted',
                        receipt_json=?, channel_receipt_id=?, confirmed_at=?,
                        updated_at=?, resolve_note=NULL WHERE payment_no=?
                    """,
                    (json.dumps(receipt, ensure_ascii=False),
                     receipt.get("receipt_id"), ts, ts, payment_no),
                )
            else:
                conn.execute(
                    """
                    UPDATE payments SET state='voided', channel_status='void',
                        receipt_json=?, voided_at=?, updated_at=? WHERE payment_no=?
                    """,
                    (json.dumps(receipt, ensure_ascii=False), ts, ts, payment_no),
                )
            conn.execute(
                "UPDATE batch_items SET outcome=?, payment_state=? WHERE payment_no=?",
                ("paid" if state == PAYMENT_PAID else "voided", state, payment_no),
            )
            self._audit(conn, actor_id, "finance",
                        "finance.payment.confirmed" if state == PAYMENT_PAID
                        else "finance.payment.voided",
                        "payment", payment_no,
                        f"channel terminal state={state}")
            settlements = self._resolve_settlements_locked(conn, payment_no, actor_id)
            conn.commit()
            return settlements
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _resolve_settlements_locked(self, conn: sqlite3.Connection, payment_no: str,
                                     actor_id: str | None = None) -> list[dict[str, Any]]:
        """Settle every pending correction whose linked payments are all terminal."""
        out: list[dict[str, Any]] = []
        pending = conn.execute(
            "SELECT * FROM correction_settlements WHERE status='pending'").fetchall()
        for cs_row in pending:
            cs = dict(cs_row)
            nos = json.loads(cs["payment_nos_json"])
            if payment_no not in nos:
                continue
            placeholders = ",".join("?" * len(nos))
            state_rows = conn.execute(
                f"SELECT payment_no, state FROM payments WHERE payment_no IN ({placeholders})",
                nos,
            ).fetchall()
            states = {r["payment_no"]: r["state"] for r in state_rows}
            # All linked old payments must have reached a terminal state
            # (paid or voided); an awaiting one keeps the correction pending.
            if any(n not in states or states[n] == PAYMENT_AWAITING for n in nos):
                continue
            rev = conn.execute(
                "SELECT * FROM subsidy_revisions WHERE subsidy_id=? AND revision_no=?",
                (cs["subsidy_id"], cs["revision_no"])).fetchone()
            paid_sum = int(conn.execute(
                "SELECT COALESCE(SUM(amount_cents),0) AS s FROM payments "
                "WHERE subsidy_id=? AND state='paid'", (cs["subsidy_id"],)).fetchone()["s"])
            ts = now_iso()
            if paid_sum <= int(rev["approved_total_cents"]):
                result = {"settlement": "completed", "paid_cents": paid_sum,
                          "corrected_total_cents": int(rev["approved_total_cents"]),
                          "new_subject_code": rev["subject_code"]}
                conn.execute(
                    "UPDATE correction_settlements SET status='completed', resolved_at=?, "
                    "result_json=? WHERE id=?",
                    (ts, json.dumps(result, ensure_ascii=False), cs["id"]))
                conn.execute(
                    "UPDATE subsidy_revisions SET status='superseded' "
                    "WHERE subsidy_id=? AND status='effective' AND revision_no<?",
                    (cs["subsidy_id"], cs["revision_no"]))
                conn.execute(
                    "UPDATE subsidy_revisions SET status='effective', settlement_status='completed' "
                    "WHERE subsidy_id=? AND revision_no=?",
                    (cs["subsidy_id"], cs["revision_no"]))
                conn.execute(
                    "UPDATE subsidies SET current_revision_no=?, updated_at=? WHERE id=?",
                    (cs["revision_no"], ts, cs["subsidy_id"]))
                self._audit(conn, actor_id, "finance", "finance.correction.completed",
                            "correction_settlement", cs["id"],
                            json.dumps(result, ensure_ascii=False))
                out.append({"settlement_id": cs["id"], "status": "completed", **result})
            else:
                reason = (f"corrected total {rev['approved_total_cents']} cents is below "
                          f"confirmed paid {paid_sum} cents")
                result = {"settlement": "rejected", "reason": reason,
                          "paid_cents": paid_sum,
                          "corrected_total_cents": int(rev["approved_total_cents"])}
                conn.execute(
                    "UPDATE correction_settlements SET status='rejected', resolved_at=?, "
                    "reason=?, result_json=? WHERE id=?",
                    (ts, reason, json.dumps(result, ensure_ascii=False), cs["id"]))
                conn.execute(
                    "UPDATE subsidy_revisions SET status='rejected', settlement_status='rejected' "
                    "WHERE subsidy_id=? AND revision_no=?",
                    (cs["subsidy_id"], cs["revision_no"]))
                # The previous effective revision remains current; finance must
                # register a new correction that is >= confirmed paid.
                self._audit(conn, actor_id, "finance", "finance.correction.rejected",
                            "correction_settlement", cs["id"], reason)
                out.append({"settlement_id": cs["id"], "status": "rejected", **result})
        return out

    def reconcile_payment(self, payment_no: str, *, actor_id: str | None = None) -> dict[str, Any]:
        p = self.get_payment(payment_no)
        if p is None:
            raise not_found("PAYMENT_NOT_FOUND", f"payment {payment_no} not found")
        if p["state"] in (PAYMENT_PAID, PAYMENT_VOIDED):
            return {"payment": p, "resolved": True, "changed": False,
                    "settlements": []}
        try:
            record = self.channel.get_payment(payment_no)
        except ChannelTransportError as exc:
            return {"payment": self.get_payment(payment_no), "resolved": False,
                    "reason": "CHANNEL_UNREACHABLE", "detail": str(exc)}
        if record is None:
            # Explicitly NOT a void: the channel having no record today does
            # not mean the request will never arrive.
            return {"payment": self.get_payment(payment_no), "resolved": False,
                    "reason": "CHANNEL_NO_RECORD",
                    "message": "channel has no record; absence is not proof of void; "
                              "the amount stays reserved against subject quota"}
        if record.get("status") == "deducted":
            settlements = self._apply_channel_terminal(
                payment_no, PAYMENT_PAID, record, actor_id=actor_id)
            return {"payment": self.get_payment(payment_no), "resolved": True,
                    "channel_status": "deducted", "settlements": settlements}
        if record.get("status") == "void":
            settlements = self._apply_channel_terminal(
                payment_no, PAYMENT_VOIDED, record, actor_id=actor_id)
            return {"payment": self.get_payment(payment_no), "resolved": True,
                    "channel_status": "void", "settlements": settlements}
        return {"payment": self.get_payment(payment_no), "resolved": False,
                "reason": "CHANNEL_UNKNOWN_STATUS", "channel_record": record}

    def reconcile_all(self, *, actor_id: str | None = None) -> dict[str, Any]:
        conn = self._connect()
        try:
            nos = [r["payment_no"] for r in conn.execute(
                "SELECT payment_no FROM payments WHERE state='awaiting_confirmation' "
                "ORDER BY created_at, payment_no").fetchall()]
        finally:
            conn.close()
        results = [self.reconcile_payment(no, actor_id=actor_id) for no in nos]
        resolved = sum(1 for r in results if r.get("resolved"))
        return {"scanned": len(nos), "resolved": resolved,
                "still_unresolved": len(nos) - resolved, "results": results}

    # ------------------------------------------------------------------ queries
    def get_batch(self, batch_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM batches WHERE batch_id=?",
                               (batch_id,)).fetchone()
            if row is None:
                raise not_found("BATCH_NOT_FOUND", f"batch {batch_id} not found")
            d = dict(row)
            d["result"] = json.loads(d.pop("result_json") or "{}")
            items = [dict(r) for r in conn.execute(
                "SELECT * FROM batch_items WHERE batch_id=? ORDER BY seq", (batch_id,)).fetchall()]
            for it in items:
                if it.get("detail_json"):
                    it["detail"] = json.loads(it.pop("detail_json"))
                else:
                    it.pop("detail_json", None)
            d["items"] = items
            return d
        finally:
            conn.close()

    def list_batches(self, survey_id: str | None = None) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            if survey_id:
                rows = conn.execute(
                    "SELECT batch_id, survey_id, actor_id, note, status, created_at, "
                    "completed_at FROM batches WHERE survey_id=? ORDER BY created_at",
                    (survey_id,)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT batch_id, survey_id, actor_id, note, status, created_at, "
                    "completed_at FROM batches ORDER BY created_at").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_payment(self, payment_no: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM payments WHERE payment_no=?",
                               (payment_no,)).fetchone()
            if row is None:
                return None
            d = dict(row)
            if d.get("receipt_json"):
                d["receipt"] = json.loads(d.pop("receipt_json"))
            else:
                d.pop("receipt_json", None)
            return d
        finally:
            conn.close()

    def list_payments(self, *, survey_id: str | None = None, state: str | None = None,
                      subsidy_id: str | None = None) -> list[dict[str, Any]]:
        sql = ["SELECT * FROM payments WHERE 1=1"]
        params: list[Any] = []
        if survey_id:
            sql.append("AND survey_id=?")
            params.append(survey_id)
        if state:
            if state not in (PAYMENT_AWAITING, PAYMENT_PAID, PAYMENT_VOIDED):
                raise ServiceError(400, "BAD_STATE", f"unknown payment state {state}")
            sql.append("AND state=?")
            params.append(state)
        if subsidy_id:
            sql.append("AND subsidy_id=?")
            params.append(subsidy_id)
        sql.append("ORDER BY created_at, payment_no")
        conn = self._connect()
        try:
            out = []
            for r in conn.execute("\n".join(sql), params).fetchall():
                d = dict(r)
                if d.get("receipt_json"):
                    d["receipt"] = json.loads(d.pop("receipt_json"))
                else:
                    d.pop("receipt_json", None)
                out.append(d)
            return out
        finally:
            conn.close()

    def finance_audit_tail(self, limit: int = 100) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM audit_log WHERE action LIKE 'finance.%' "
                "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
