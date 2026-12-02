"""Binary-question ballot domain with privacy-reviewed grouped publications.

This module is a peer of :mod:`service.finance`: it opens the *same*
``service.sqlite3`` database (reusing surveys / actors / audit_log) and adds
the ballot tables.  It never stores or returns an individual answer through a
publication record -- outside staff only ever see opaque version identifiers
and the exact 赞成 count.

Versioning rules enforced here:

* Every deliberate new submission creates a **new version identifier**, even
  when the answer equals the previous one.  A ``submission_id`` supplied by the
  respondent is an idempotency key: resending the same id with the same answer
  returns the original version, while the same id with a different answer is a
  ``409`` conflict.
* Withdrawing removes the answer from future snapshots but keeps every
  historical submission/version row, because published records reference those
  identifiers permanently.  Re-answering after withdrawal is simply another
  submission (with another new version).
* A publication snapshots each member's *current* version and the exact 赞成
  count under a single ``BEGIN IMMEDIATE`` transaction, runs the bivalence
  review of :mod:`service.privacy` against the full publication history plus
  the candidate, and only then inserts the record.  A refusal inserts nothing.
* The same ``publication_id`` with the same member set replays the stored
  result; the same id with another member set is ``409``.  Nothing is ever
  deleted, so a restart re-derives the review from complete history.
"""

from __future__ import annotations

import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .errors import ServiceError, conflict, forbidden, not_found
from .privacy import Constraint, ReviewTooComplex, review_candidate

BALLOT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")

BALLOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS ballot_questions (
    id TEXT NOT NULL,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    question_text TEXT NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (survey_id, id)
);

CREATE TABLE IF NOT EXISTS ballot_roster (
    survey_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    respondent_id TEXT NOT NULL REFERENCES actors(id),
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (survey_id, question_id, respondent_id)
);

CREATE TABLE IF NOT EXISTS ballot_submissions (
    version_id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    respondent_id TEXT NOT NULL REFERENCES actors(id),
    submission_id TEXT NOT NULL,
    answer INTEGER NOT NULL CHECK (answer IN (0, 1)),
    seq INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','withdrawn')),
    created_at TEXT NOT NULL,
    withdrawn_at TEXT,
    withdraw_reason TEXT,
    UNIQUE (survey_id, question_id, respondent_id, submission_id),
    UNIQUE (survey_id, question_id, respondent_id, seq)
);

CREATE TABLE IF NOT EXISTS ballot_answers (
    survey_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    respondent_id TEXT NOT NULL,
    version_id TEXT NOT NULL UNIQUE REFERENCES ballot_submissions(version_id),
    updated_at TEXT NOT NULL,
    PRIMARY KEY (survey_id, question_id, respondent_id)
);

CREATE TABLE IF NOT EXISTS ballot_publications (
    publication_id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    question_id TEXT NOT NULL,
    member_count INTEGER NOT NULL CHECK (member_count >= 0),
    yes_count INTEGER NOT NULL CHECK (yes_count >= 0 AND yes_count <= member_count),
    status TEXT NOT NULL DEFAULT 'published' CHECK (status IN ('published')),
    request_member_key TEXT NOT NULL,
    review_json TEXT NOT NULL,
    created_by TEXT,
    created_at TEXT NOT NULL,
    replayed_count INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS ballot_publication_versions (
    publication_id TEXT NOT NULL REFERENCES ballot_publications(publication_id),
    seq INTEGER NOT NULL,
    respondent_id TEXT NOT NULL,
    version_id TEXT NOT NULL REFERENCES ballot_submissions(version_id),
    PRIMARY KEY (publication_id, seq)
);

CREATE INDEX IF NOT EXISTS ix_ballot_pub_survey
    ON ballot_publications(survey_id, question_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ballot_sub_respondent
    ON ballot_submissions(survey_id, question_id, respondent_id, seq);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_version_id() -> str:
    return f"ver_{uuid.uuid4().hex}"


def require_ballot_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not BALLOT_ID_RE.match(value):
        raise ServiceError(
            400, "BAD_BALLOT_ID",
            f"{field} must be 1-96 chars of letters, digits, '_', '.', ':', '-'")
    return value


class BallotStore:
    """Ballot questions, versioned answers and reviewed publications."""

    def __init__(self, db_path: str | Path, node_limit: int | None = None):
        self.db_path = Path(db_path)
        self._node_limit = node_limit
        # Serializes mutating ballot operations inside this process; the
        # BEGIN IMMEDIATE write lock additionally serializes other processes.
        self._lock = threading.RLock()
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
            conn.executescript(BALLOT_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _audit(self, conn: sqlite3.Connection, actor_id: str | None, role: str | None,
               action: str, target_type: str | None = None, target_id: str | None = None,
               detail: str | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_log(at, actor_id, role, action, target_type, target_id, detail)"
            " VALUES (?,?,?,?,?,?,?)",
            (now_iso(), actor_id, role or "admin", action, target_type, target_id, detail),
        )

    def _survey_exists(self, conn: sqlite3.Connection, survey_id: str) -> bool:
        return conn.execute(
            "SELECT 1 FROM surveys WHERE id=?", (survey_id,)).fetchone() is not None

    def _question_row(self, conn: sqlite3.Connection, survey_id: str,
                      question_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM ballot_questions WHERE survey_id=? AND id=?",
            (survey_id, question_id)).fetchone()

    # ------------------------------------------------------------------ questions
    def create_question(self, *, survey_id: str, question_id: str, question_text: str,
                        respondent_ids: list[str], actor_id: str | None = None) -> dict:
        require_ballot_id(survey_id, "survey_id")
        require_ballot_id(question_id, "question_id")
        if not isinstance(question_text, str) or not question_text.strip():
            raise ServiceError(400, "BAD_QUESTION_TEXT",
                               "question_text is required and must be a string")
        if not isinstance(respondent_ids, list) or not respondent_ids:
            raise ServiceError(400, "BAD_ROSTER",
                               "respondent_ids must be a non-empty list")
        members: list[str] = []
        seen: set[str] = set()
        for rid in respondent_ids:
            require_ballot_id(rid, "respondent_id")
            if rid in seen:
                raise ServiceError(400, "DUPLICATE_ROSTER_MEMBER",
                                   f"respondent {rid} appears more than once in the roster")
            seen.add(rid)
            members.append(rid)
        ts = now_iso()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._survey_exists(conn, survey_id):
                    raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
                if self._question_row(conn, survey_id, question_id) is not None:
                    raise conflict("QUESTION_EXISTS",
                                   f"question {question_id} already exists in survey {survey_id}")
                for rid in members:
                    row = conn.execute(
                        "SELECT 1 FROM actors WHERE id=? AND role='respondent'", (rid,)
                    ).fetchone()
                    if row is None:
                        raise ServiceError(
                            400, "RESPONDENT_NOT_FOUND",
                            f"respondent actor {rid} does not exist",
                            details={"respondent_id": rid})
                conn.execute(
                    "INSERT INTO ballot_questions(id, survey_id, question_text, created_by, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (question_id, survey_id, question_text.strip(), actor_id, ts))
                for pos, rid in enumerate(members):
                    conn.execute(
                        "INSERT INTO ballot_roster(survey_id, question_id, respondent_id, position, created_at)"
                        " VALUES (?,?,?,?,?)",
                        (survey_id, question_id, rid, pos, ts))
                self._audit(conn, actor_id, "admin", "ballot.question.create",
                            "ballot_question", f"{survey_id}/{question_id}",
                            f"roster={len(members)}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_question(survey_id, question_id)  # type: ignore[return-value]

    def get_question(self, survey_id: str, question_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = self._question_row(conn, survey_id, question_id)
            if row is None:
                return None
            roster = [dict(r) for r in conn.execute(
                "SELECT respondent_id, position FROM ballot_roster"
                " WHERE survey_id=? AND question_id=? ORDER BY position",
                (survey_id, question_id)).fetchall()]
            out = dict(row)
            out["roster"] = [r["respondent_id"] for r in roster]
            return out
        finally:
            conn.close()

    def list_questions(self, survey_id: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM ballot_questions WHERE survey_id=? ORDER BY created_at",
                (survey_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------- answers
    @staticmethod
    def _validate_answer(answer: Any) -> int:
        if isinstance(answer, bool) or not isinstance(answer, int) or answer not in (0, 1):
            raise ServiceError(400, "BAD_ANSWER",
                               "answer must be the integer 0 (反对) or 1 (赞成)")
        return answer

    def _load_question_or_404(self, conn: sqlite3.Connection, survey_id: str,
                              question_id: str) -> sqlite3.Row:
        row = self._question_row(conn, survey_id, question_id)
        if row is None:
            raise not_found("QUESTION_NOT_FOUND",
                            f"question {question_id} of survey {survey_id} not found")
        return row

    def _assert_roster_member(self, conn: sqlite3.Connection, survey_id: str,
                              question_id: str, respondent_id: str) -> None:
        row = conn.execute(
            "SELECT 1 FROM ballot_roster WHERE survey_id=? AND question_id=? AND respondent_id=?",
            (survey_id, question_id, respondent_id)).fetchone()
        if row is None:
            raise forbidden("NOT_YOUR_QUESTION",
                            "this respondent is not on the question's participant list")

    def submit_answer(self, *, survey_id: str, question_id: str, respondent_id: str,
                      answer: int, submission_id: str) -> dict:
        """Submit or update the caller's own answer; returns the version used."""
        require_ballot_id(survey_id, "survey_id")
        require_ballot_id(question_id, "question_id")
        require_ballot_id(submission_id, "submission_id")
        value = self._validate_answer(answer)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._load_question_or_404(conn, survey_id, question_id)
                self._assert_roster_member(conn, survey_id, question_id, respondent_id)

                # Idempotency key: a submission_id permanently names one event.
                prior = conn.execute(
                    "SELECT * FROM ballot_submissions WHERE survey_id=? AND question_id=?"
                    " AND respondent_id=? AND submission_id=?",
                    (survey_id, question_id, respondent_id, submission_id)).fetchone()
                if prior is not None:
                    if prior["answer"] != value:
                        raise conflict(
                            "SUBMISSION_CONFLICT",
                            "submission_id was already used with a different answer; "
                            "a changed answer requires a new submission_id",
                            submission_id=submission_id,
                            original_answer=prior["answer"],
                            conflicting_answer=value,
                            original_version_id=prior["version_id"])
                    current = conn.execute(
                        "SELECT 1 FROM ballot_answers WHERE version_id=?",
                        (prior["version_id"],)).fetchone()
                    out = self._submission_dict(conn, prior, replayed=True)
                    out["is_current"] = current is not None
                    return out

                seq_row = conn.execute(
                    "SELECT COALESCE(MAX(seq), -1) + 1 AS next_seq FROM ballot_submissions"
                    " WHERE survey_id=? AND question_id=? AND respondent_id=?",
                    (survey_id, question_id, respondent_id)).fetchone()
                next_seq = int(seq_row["next_seq"])
                version_id = new_version_id()
                ts = now_iso()
                conn.execute(
                    "INSERT INTO ballot_submissions(version_id, survey_id, question_id,"
                    " respondent_id, submission_id, answer, seq, status, created_at)"
                    " VALUES (?,?,?,?,?,?,?, 'active', ?)",
                    (version_id, survey_id, question_id, respondent_id,
                     submission_id, value, next_seq, ts))
                conn.execute(
                    "INSERT INTO ballot_answers(survey_id, question_id, respondent_id,"
                    " version_id, updated_at) VALUES (?,?,?,?,?)"
                    " ON CONFLICT(survey_id, question_id, respondent_id) DO UPDATE SET"
                    " version_id=excluded.version_id, updated_at=excluded.updated_at",
                    (survey_id, question_id, respondent_id, version_id, ts))
                self._audit(conn, respondent_id, "respondent", "ballot.answer.submit",
                            "ballot_submission", version_id,
                            f"question={question_id} answer={value} seq={next_seq}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            row = self._get_submission(version_id)
            assert row is not None
            return self._submission_dict(None, row, replayed=False)  # type: ignore[arg-type]

    def withdraw_answer(self, *, survey_id: str, question_id: str,
                        respondent_id: str, reason: str | None = None) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._load_question_or_404(conn, survey_id, question_id)
                self._assert_roster_member(conn, survey_id, question_id, respondent_id)
                current = conn.execute(
                    "SELECT * FROM ballot_answers WHERE survey_id=? AND question_id=? AND respondent_id=?",
                    (survey_id, question_id, respondent_id)).fetchone()
                if current is None:
                    # Idempotent withdrawal: nothing active to remove.
                    return {"survey_id": survey_id, "question_id": question_id,
                            "respondent_id": respondent_id, "withdrawn": True,
                            "already_withdrawn": True, "version_id": None}
                version_id = current["version_id"]
                ts = now_iso()
                conn.execute(
                    "UPDATE ballot_submissions SET status='withdrawn', withdrawn_at=?,"
                    " withdraw_reason=? WHERE version_id=?",
                    (ts, reason, version_id))
                conn.execute(
                    "DELETE FROM ballot_answers WHERE survey_id=? AND question_id=? AND respondent_id=?",
                    (survey_id, question_id, respondent_id))
                self._audit(conn, respondent_id, "respondent", "ballot.answer.withdraw",
                            "ballot_submission", version_id, reason or "")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return {"survey_id": survey_id, "question_id": question_id,
                "respondent_id": respondent_id, "withdrawn": True,
                "already_withdrawn": False, "withdrawn_version_id": version_id}

    def _get_submission(self, version_id: str) -> sqlite3.Row | None:
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT * FROM ballot_submissions WHERE version_id=?", (version_id,)).fetchone()
        finally:
            conn.close()

    def _submission_dict(self, conn: sqlite3.Connection | None, row: sqlite3.Row,
                         replayed: bool) -> dict:
        out = dict(row)
        out["replayed"] = replayed
        if conn is not None:
            current = conn.execute(
                "SELECT 1 FROM ballot_answers WHERE version_id=?", (row["version_id"],)
            ).fetchone()
            out["is_current"] = current is not None
        else:
            conn2 = self._connect()
            try:
                current = conn2.execute(
                    "SELECT 1 FROM ballot_answers WHERE version_id=?",
                    (row["version_id"],)).fetchone()
                out["is_current"] = current is not None
            finally:
                conn2.close()
        return out

    def my_answer(self, *, survey_id: str, question_id: str,
                  respondent_id: str) -> dict | None:
        conn = self._connect()
        try:
            self._load_question_or_404(conn, survey_id, question_id)
            row = conn.execute(
                """
                SELECT s.version_id, s.submission_id, s.answer, s.seq, s.status,
                       s.created_at, s.withdrawn_at, 1 AS is_current
                FROM ballot_answers a JOIN ballot_submissions s ON s.version_id = a.version_id
                WHERE a.survey_id=? AND a.question_id=? AND a.respondent_id=?
                """,
                (survey_id, question_id, respondent_id)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def my_submissions(self, *, survey_id: str, question_id: str,
                       respondent_id: str) -> list[dict]:
        conn = self._connect()
        try:
            self._load_question_or_404(conn, survey_id, question_id)
            rows = conn.execute(
                "SELECT * FROM ballot_submissions WHERE survey_id=? AND question_id=?"
                " AND respondent_id=? ORDER BY seq",
                (survey_id, question_id, respondent_id)).fetchall()
            current_ids = {
                r["version_id"] for r in conn.execute(
                    "SELECT version_id FROM ballot_answers WHERE survey_id=? AND question_id=?"
                    " AND respondent_id=?", (survey_id, question_id, respondent_id)).fetchall()
            }
            out = []
            for row in rows:
                d = dict(row)
                d["is_current"] = row["version_id"] in current_ids
                out.append(d)
            return out
        finally:
            conn.close()

    # -------------------------------------------------------------- publications
    def _history_constraints(self, conn: sqlite3.Connection, survey_id: str,
                             question_id: str) -> list[Constraint]:
        pubs = conn.execute(
            "SELECT publication_id FROM ballot_publications WHERE survey_id=? AND question_id=?"
            " ORDER BY created_at", (survey_id, question_id)).fetchall()
        constraints: list[Constraint] = []
        for pub in pubs:
            versions = tuple(
                r["version_id"] for r in conn.execute(
                    "SELECT version_id FROM ballot_publication_versions"
                    " WHERE publication_id=? ORDER BY seq", (pub["publication_id"],)).fetchall()
            )
            count_row = conn.execute(
                "SELECT yes_count FROM ballot_publications WHERE publication_id=?",
                (pub["publication_id"],)).fetchone()
            constraints.append(Constraint(pub["publication_id"], versions,
                                          int(count_row["yes_count"])))
        return constraints

    def _publication_dict(self, conn: sqlite3.Connection, row: sqlite3.Row,
                          replayed: bool = False) -> dict:
        import json
        members = [dict(r) for r in conn.execute(
            "SELECT seq, respondent_id, version_id FROM ballot_publication_versions"
            " WHERE publication_id=? ORDER BY seq", (row["publication_id"],)).fetchall()]
        review = json.loads(row["review_json"])
        return {
            "publication_id": row["publication_id"],
            "survey_id": row["survey_id"],
            "question_id": row["question_id"],
            "status": row["status"],
            "member_count": row["member_count"],
            "yes_count": row["yes_count"],
            "no_count": row["member_count"] - row["yes_count"],
            "created_at": row["created_at"],
            "replayed": replayed,
            "members": members,
            "review": review,
        }

    def request_publication(self, *, survey_id: str, question_id: str,
                            publication_id: str, member_ids: list[str],
                            actor_id: str | None = None) -> dict:
        require_ballot_id(survey_id, "survey_id")
        require_ballot_id(question_id, "question_id")
        require_ballot_id(publication_id, "publication_id")
        if not isinstance(member_ids, list) or not member_ids:
            raise ServiceError(400, "BAD_MEMBER_LIST",
                               "members must be a non-empty list of respondent ids")
        members: list[str] = []
        seen: set[str] = set()
        for rid in member_ids:
            require_ballot_id(rid, "respondent_id")
            if rid in seen:
                raise ServiceError(400, "DUPLICATE_MEMBER",
                                   f"member {rid} appears more than once",
                                   details={"respondent_id": rid})
            seen.add(rid)
            members.append(rid)
        member_key = "|".join(members)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._load_question_or_404(conn, survey_id, question_id)

                existing = conn.execute(
                    "SELECT * FROM ballot_publications WHERE publication_id=?",
                    (publication_id,)).fetchone()
                if existing is not None:
                    if existing["request_member_key"] != member_key:
                        raise conflict(
                            "PUBLICATION_ID_PAYLOAD_MISMATCH",
                            "publication_id already exists with a different member list",
                            publication_id=publication_id,
                            original_members=existing["request_member_key"].split("|"),
                            conflicting_members=members)
                    return self._publication_dict(conn, existing, replayed=True)

                # Snapshot each member's *current* answer version atomically.
                snapshot: list[tuple[int, str, str]] = []
                yes_count = 0
                for pos, rid in enumerate(members):
                    roster = conn.execute(
                        "SELECT 1 FROM ballot_roster WHERE survey_id=? AND question_id=? AND respondent_id=?",
                        (survey_id, question_id, rid)).fetchone()
                    if roster is None:
                        raise ServiceError(
                            409, "MEMBER_NOT_IN_ROSTER",
                            f"member {rid} is not registered on this question's participant list",
                            details={"respondent_id": rid})
                    cur = conn.execute(
                        "SELECT a.version_id, s.answer FROM ballot_answers a"
                        " JOIN ballot_submissions s ON s.version_id=a.version_id"
                        " WHERE a.survey_id=? AND a.question_id=? AND a.respondent_id=?",
                        (survey_id, question_id, rid)).fetchone()
                    if cur is None:
                        raise ServiceError(
                            409, "MEMBER_NO_ACTIVE_ANSWER",
                            f"member {rid} has no unwithdrawn current answer",
                            details={"respondent_id": rid})
                    snapshot.append((pos, rid, cur["version_id"]))
                    yes_count += int(cur["answer"])

                history = self._history_constraints(conn, survey_id, question_id)
                candidate = Constraint(publication_id,
                                       tuple(version_id for _, _, version_id in snapshot),
                                       yes_count)
                try:
                    report = review_candidate(history, candidate,
                                              node_limit=self._node_limit)
                except ReviewTooComplex as exc:
                    raise ServiceError(503, "REVIEW_TOO_COMPLEX", str(exc)) from exc

                import json
                if not report.ok:
                    # The refusal must leave no visible publication behind:
                    # roll the transaction back and hand the admin the reason.
                    self._audit(conn, actor_id, "admin", "ballot.publication.rejected",
                                "ballot_publication", publication_id,
                                json.dumps(report.to_dict(), ensure_ascii=False))
                    conn.rollback()
                    raise ServiceError(
                        422, "PUBLICATION_REVIEW_REJECTED",
                        "privacy review refused the release: at least one answer version would"
                        " be forced to a single value by the published counts",
                        details={"publication_id": publication_id,
                                 "report": report.to_dict()})

                ts = now_iso()
                review_json = json.dumps(report.to_dict(), ensure_ascii=False)
                # Every column gets its own placeholder: an inline literal in
                # VALUES would shift the positional bindings and make the CHECK
                # on yes_count receive the wrong parameter.
                conn.execute(
                    "INSERT INTO ballot_publications(publication_id, survey_id, question_id,"
                    " member_count, yes_count, status, request_member_key, review_json,"
                    " created_by, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (publication_id, survey_id, question_id, len(members), yes_count,
                     "published", member_key, review_json, actor_id, ts))
                for pos, rid, version_id in snapshot:
                    conn.execute(
                        "INSERT INTO ballot_publication_versions(publication_id, seq,"
                        " respondent_id, version_id) VALUES (?,?,?,?)",
                        (publication_id, pos, rid, version_id))
                self._audit(conn, actor_id, "admin", "ballot.publication.create",
                            "ballot_publication", publication_id,
                            f"members={len(members)} yes={yes_count}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM ballot_publications WHERE publication_id=?",
                    (publication_id,)).fetchone()
                return self._publication_dict(conn, row, replayed=False)
            finally:
                conn.close()

    def get_publication(self, publication_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM ballot_publications WHERE publication_id=?",
                (publication_id,)).fetchone()
            if row is None:
                return None
            return self._publication_dict(conn, row)
        finally:
            conn.close()

    def list_publications(self, *, survey_id: str | None = None,
                          question_id: str | None = None) -> list[dict]:
        conn = self._connect()
        try:
            sql = "SELECT * FROM ballot_publications WHERE 1=1"
            params: list[Any] = []
            if survey_id is not None:
                sql += " AND survey_id=?"
                params.append(survey_id)
            if question_id is not None:
                sql += " AND question_id=?"
                params.append(question_id)
            sql += " ORDER BY created_at, publication_id"
            rows = conn.execute(sql, params).fetchall()
            return [self._publication_dict(conn, row) for row in rows]
        finally:
            conn.close()
