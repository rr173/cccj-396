"""Persistent storage and domain rules for the community survey attachment service.

Design invariants enforced here (and exercised by the demo/tests):

* Every attachment gets its own row, its own authorization row and its own
  on-disk directory.  Identical bytes are never deduplicated across
  attachments, so two same-content attachments never share authorization or
  storage fate.
* Public visibility is a *current state* question evaluated on every read:
  accepted + authorization scope ``public`` + present in the live public
  index + not withdrawn.  A URL published in an old index snapshot is just a
  stable path; the state check still runs.
* A post-withdrawal completion of a never-complete upload is allowed only when
  a preservation record was created *before* the withdrawal for this exact
  upload and the dispute it belongs to explicitly targeted this upload.
* Cleanup removes bytes for everything that is neither currently public nor
  covered by an active preservation; preserved originals survive cleanup until
  the preservation ends, after which the next cleanup removes them.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .errors import ServiceError, conflict, forbidden, gone, not_found

ROLES = ("agent", "respondent", "arbitrator", "staff", "finance", "scheduler", "admin")
AUTH_SCOPES = ("pending", "public", "restricted", "revoked")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
    id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('agent','respondent','arbitrator','staff','finance','scheduler','admin')),
    display_name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS surveys (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','sealed')),
    created_at TEXT NOT NULL,
    sealed_at TEXT
);

CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    agent_id TEXT NOT NULL REFERENCES actors(id),
    respondent_id TEXT NOT NULL REFERENCES actors(id),
    filename TEXT NOT NULL,
    declared_size INTEGER NOT NULL CHECK (declared_size >= 0),
    declared_sha256 TEXT NOT NULL,
    chunk_size INTEGER NOT NULL CHECK (chunk_size > 0),
    total_chunks INTEGER NOT NULL CHECK (total_chunks > 0),
    status TEXT NOT NULL DEFAULT 'uploading' CHECK (status IN ('uploading','accepted')),
    sha256 TEXT,
    byte_size INTEGER,
    storage_path TEXT,
    created_at TEXT NOT NULL,
    completed_at TEXT,
    withdrawn_at TEXT,
    withdraw_reason TEXT,
    public_indexed INTEGER NOT NULL DEFAULT 0,
    purged_at TEXT,
    purge_reason TEXT
);

CREATE TABLE IF NOT EXISTS authorizations (
    attachment_id TEXT PRIMARY KEY REFERENCES attachments(id),
    respondent_id TEXT NOT NULL REFERENCES actors(id),
    scope TEXT NOT NULL CHECK (scope IN ('pending','public','restricted','revoked')),
    version INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS authorization_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attachment_id TEXT NOT NULL,
    actor_id TEXT,
    event TEXT NOT NULL,
    scope TEXT,
    version INTEGER,
    at TEXT NOT NULL,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS chunks (
    attachment_id TEXT NOT NULL REFERENCES attachments(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT,
    path TEXT NOT NULL,
    received_at TEXT NOT NULL,
    PRIMARY KEY (attachment_id, seq)
);

CREATE TABLE IF NOT EXISTS disputes (
    id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    title TEXT NOT NULL,
    target_attachment_id TEXT NOT NULL REFERENCES attachments(id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS preservations (
    id TEXT PRIMARY KEY,
    attachment_id TEXT NOT NULL REFERENCES attachments(id),
    dispute_id TEXT NOT NULL REFERENCES disputes(id),
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    arbitrator_id TEXT NOT NULL REFERENCES actors(id),
    reason TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','ended')),
    created_at TEXT NOT NULL,
    ended_at TEXT,
    end_reason TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_preservation_active
    ON preservations(attachment_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS public_index (
    attachment_id TEXT PRIMARY KEY REFERENCES attachments(id),
    survey_id TEXT NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    byte_size INTEGER NOT NULL,
    download_path TEXT NOT NULL,
    published_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cleanup_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    report_json TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor_id TEXT,
    role TEXT,
    action TEXT NOT NULL,
    target_type TEXT,
    target_id TEXT,
    detail TEXT
);
"""


class Store:
    """File-backed SQLite repository.  Safe to share across threads."""

    def __init__(self, data_dir: str | os.PathLike[str]):
        self.root = Path(data_dir)
        self.db_path = self.root / "service.sqlite3"
        self.attach_dir = self.root / "attachments"
        self.chunk_dir = self.root / "chunks"
        self.root.mkdir(parents=True, exist_ok=True)
        self.attach_dir.mkdir(parents=True, exist_ok=True)
        self.chunk_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    # ------------------------------------------------------------------ infra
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
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()
        self._migrate_actors_role_check()

    def _migrate_actors_role_check(self) -> None:
        """Rebuild ``actors`` when an older database lacks a newer role.

        SQLite cannot ALTER a CHECK constraint in place; the table rebuild is
        the standard 12-step migration and preserves every actor row/token.
        The finance role was added first, scheduler later; an old database
        missing either role gets rebuilt with the full current role set.
        """
        conn = sqlite3.connect(self.db_path, timeout=15)
        try:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='actors'"
            ).fetchone()
            if row is None or ("finance" in (row[0] or "")
                               and "scheduler" in (row[0] or "")):
                return
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN")
            conn.execute(
                """
                CREATE TABLE actors_new (
                    id TEXT PRIMARY KEY,
                    role TEXT NOT NULL CHECK (role IN
                        ('agent','respondent','arbitrator','staff','finance',
                         'scheduler','admin')),
                    display_name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "INSERT INTO actors_new(id, role, display_name, token_hash, created_at) "
                "SELECT id, role, display_name, token_hash, created_at FROM actors"
            )
            conn.execute("DROP TABLE actors")
            conn.execute("ALTER TABLE actors_new RENAME TO actors")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def rel_attachment_path(self, attachment_id: str) -> str:
        return f"attachments/{attachment_id}/original.bin"

    def abs_attachment_path(self, attachment_id: str) -> Path:
        return self.root / self.rel_attachment_path(attachment_id)

    def chunk_path(self, attachment_id: str, seq: int) -> Path:
        return self.chunk_dir / attachment_id / f"{seq:05d}.part"

    def _audit(self, conn: sqlite3.Connection, actor_id: str | None, role: str | None,
               action: str, target_type: str | None = None, target_id: str | None = None,
               detail: str | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_log(at, actor_id, role, action, target_type, target_id, detail)"
            " VALUES (?,?,?,?,?,?,?)",
            (now_iso(), actor_id, role, action, target_type, target_id, detail),
        )

    # ------------------------------------------------------------------ actors
    def create_actor(self, role: str, display_name: str, *, actor_id: str | None = None,
                     token: str | None = None) -> dict[str, Any]:
        if role not in ROLES:
            raise ServiceError(400, "BAD_ROLE", f"unknown role {role!r}")
        actor_id = actor_id or new_id("actor")
        raw_token = token or secrets.token_urlsafe(24)
        conn = self._connect()
        try:
            try:
                conn.execute(
                    "INSERT INTO actors(id, role, display_name, token_hash, created_at)"
                    " VALUES (?,?,?,?,?)",
                    (actor_id, role, display_name, hash_token(raw_token), now_iso()),
                )
                conn.commit()
            except sqlite3.IntegrityError as exc:
                raise conflict("ACTOR_EXISTS", f"actor {actor_id} already exists") from exc
        finally:
            conn.close()
        return {"id": actor_id, "role": role, "display_name": display_name, "token": raw_token}

    def actor_by_token(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, role, display_name FROM actors WHERE token_hash = ?",
                (hash_token(token),),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_actor(self, actor_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT id, role, display_name FROM actors WHERE id = ?", (actor_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    # ---------------------------------------------------------------- surveys
    def create_survey(self, title: str, survey_id: str | None = None) -> dict[str, Any]:
        sid = survey_id or new_id("survey")
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO surveys(id, title, status, created_at) VALUES (?,?, 'open', ?)",
                (sid, title, now_iso()),
            )
            conn.commit()
        except sqlite3.IntegrityError as exc:
            raise conflict("SURVEY_EXISTS", f"survey {sid} already exists") from exc
        finally:
            conn.close()
        return self.get_survey(sid)  # type: ignore[return-value]

    def get_survey(self, survey_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM surveys WHERE id = ?", (survey_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def seal_survey(self, survey_id: str) -> dict[str, Any]:
        survey = self.get_survey(survey_id)
        if survey is None:
            raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
        if survey["status"] == "sealed":
            return survey
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE surveys SET status='sealed', sealed_at=? WHERE id=?",
                (now_iso(), survey_id),
            )
            self._audit(conn, None, "admin", "survey.seal", "survey", survey_id)
            conn.commit()
        finally:
            conn.close()
        return self.get_survey(survey_id)  # type: ignore[return-value]

    # -------------------------------------------------------------- attachments
    def get_attachment(self, attachment_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT a.*, au.scope AS auth_scope, au.version AS auth_version,
                       au.note AS auth_note
                FROM attachments a
                LEFT JOIN authorizations au ON au.attachment_id = a.id
                WHERE a.id = ?
                """,
                (attachment_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_attachments(self, *, agent_id: str | None = None,
                         respondent_id: str | None = None) -> list[dict[str, Any]]:
        sql = [
            "SELECT a.*, au.scope AS auth_scope, au.version AS auth_version, au.note AS auth_note",
            "FROM attachments a LEFT JOIN authorizations au ON au.attachment_id=a.id WHERE 1=1",
        ]
        params: list[Any] = []
        if agent_id:
            sql.append("AND a.agent_id = ?")
            params.append(agent_id)
        if respondent_id:
            sql.append("AND a.respondent_id = ?")
            params.append(respondent_id)
        sql.append("ORDER BY a.created_at")
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute("\n".join(sql), params).fetchall()]
        finally:
            conn.close()

    def init_upload(self, *, survey_id: str, agent_id: str, respondent_id: str,
                    filename: str, size: int, sha256: str, chunk_size: int) -> dict[str, Any]:
        survey = self.get_survey(survey_id)
        if survey is None:
            raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
        agent = self.get_actor(agent_id)
        if not agent or agent["role"] != "agent":
            raise forbidden("AGENT_REQUIRED", "upload must be initiated by a known agent")
        respondent = self.get_actor(respondent_id)
        if not respondent or respondent["role"] != "respondent":
            raise forbidden("RESPONDENT_REQUIRED", "a valid respondent must be associated")
        if not filename or "/" in filename or "\x00" in filename:
            raise ServiceError(400, "BAD_FILENAME", "filename must be a plain file name")
        if not isinstance(size, int) or size < 0:
            raise ServiceError(400, "BAD_SIZE", "size must be a non-negative integer")
        if not isinstance(chunk_size, int) or chunk_size <= 0:
            raise ServiceError(400, "BAD_CHUNK_SIZE", "chunk_size must be a positive integer")
        if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256.lower()):
            raise ServiceError(400, "BAD_SHA256", "sha256 must be 64 hex characters")
        total_chunks = max(1, (size + chunk_size - 1) // chunk_size) if size > 0 else 1
        aid = new_id("att")
        ts = now_iso()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO attachments(id, survey_id, agent_id, respondent_id, filename,
                    declared_size, declared_sha256, chunk_size, total_chunks, status, created_at)
                VALUES (?,?,?,?,?,?,?,?,?, 'uploading', ?)
                """,
                (aid, survey_id, agent_id, respondent_id, filename, size, sha256.lower(),
                 chunk_size, total_chunks, ts),
            )
            conn.execute(
                "INSERT INTO authorizations(attachment_id, respondent_id, scope, version,"
                " created_at, updated_at) VALUES (?,?, 'pending', 0, ?, ?)",
                (aid, respondent_id, ts, ts),
            )
            conn.execute(
                "INSERT INTO authorization_events(attachment_id, actor_id, event, scope,"
                " version, at, detail) VALUES (?,?, 'created', 'pending', 0, ?, ?)",
                (aid, respondent_id, ts, "upload session started; authorization pending"),
            )
            self._audit(conn, agent_id, "agent", "upload.init", "attachment", aid,
                        f"filename={filename} size={size} chunks={total_chunks}")
            conn.commit()
        finally:
            conn.close()
        return self.upload_status(aid)  # type: ignore[return-value]

    def upload_status(self, aid: str) -> dict[str, Any] | None:
        att = self.get_attachment(aid)
        if att is None:
            return None
        conn = self._connect()
        try:
            seqs = [r[0] for r in conn.execute(
                "SELECT seq FROM chunks WHERE attachment_id=? ORDER BY seq", (aid,)).fetchall()]
        finally:
            conn.close()
        att["received_seqs"] = seqs
        att["received_chunks"] = len(seqs)
        return att

    # ------------------------------------------------------------- chunk i/o
    def expected_chunk_size(self, att: dict[str, Any], seq: int) -> int:
        if seq < att["total_chunks"] - 1:
            return att["chunk_size"]
        return att["declared_size"] - (att["total_chunks"] - 1) * att["chunk_size"]

    def post_withdrawal_completion_allowed(self, conn: sqlite3.Connection,
                                           att: dict[str, Any]) -> bool:
        """The narrow exception from the task:

        after withdrawal a never-complete upload may be finished only if an
        active preservation was recorded *before* the withdrawal and the
        underlying dispute explicitly targeted this exact upload and also
        existed before the withdrawal.
        """
        withdrawn_at = att.get("withdrawn_at")
        if not withdrawn_at:
            return True
        row = conn.execute(
            """
            SELECT 1
            FROM preservations p
            JOIN disputes d ON d.id = p.dispute_id
            WHERE p.attachment_id = ?
              AND p.status = 'active'
              AND p.created_at < ?
              AND d.target_attachment_id = p.attachment_id
              AND d.created_at < ?
            LIMIT 1
            """,
            (att["id"], withdrawn_at, withdrawn_at),
        ).fetchone()
        return row is not None

    def withdrawal_resume_allowed(self, att: dict[str, Any]) -> bool:
        """Public wrapper around the narrow post-withdrawal completion rule."""
        if att.get("withdrawn_at") is None:
            return True
        conn = self._connect()
        try:
            return self.post_withdrawal_completion_allowed(conn, att)
        finally:
            conn.close()

    def assert_write_allowed(self, conn: sqlite3.Connection, att: dict[str, Any]) -> None:
        if att["status"] == "accepted":
            raise conflict("UPLOAD_ALREADY_COMPLETE",
                           "this upload is already complete; chunks are no longer accepted")
        if att["withdrawn_at"] is not None and not self.post_withdrawal_completion_allowed(conn, att):
            raise gone(
                "ATTACHMENT_WITHDRAWN",
                "attachment was withdrawn and no qualifying pre-withdrawal preservation exists",
                attachment_id=att["id"],
            )

    def put_chunk(self, aid: str, seq: int, data: bytes,
                  chunk_sha256: str | None = None) -> dict[str, Any]:
        att = self.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        if not isinstance(seq, int) or seq < 0 or seq >= att["total_chunks"]:
            raise ServiceError(400, "BAD_CHUNK_SEQ",
                               f"seq must be in [0, {att['total_chunks'] - 1}]")
        expected = self.expected_chunk_size(att, seq)
        if len(data) != expected:
            raise ServiceError(
                400, "CHUNK_SIZE_MISMATCH",
                f"chunk {seq} must be {expected} bytes, got {len(data)}",
                details={"expected": expected, "actual": len(data)},
            )
        if chunk_sha256 and chunk_sha256.lower() != sha256_bytes(data):
            raise ServiceError(422, "CHUNK_HASH_MISMATCH", f"chunk {seq} hash mismatch")

        conn = self._connect()
        try:
            self.assert_write_allowed(conn, att)
            dest = self.chunk_path(aid, seq)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".part.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)
            ts = now_iso()
            conn.execute(
                """
                INSERT INTO chunks(attachment_id, seq, size, sha256, path, received_at)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(attachment_id, seq) DO UPDATE SET
                    size=excluded.size, sha256=excluded.sha256, path=excluded.path,
                    received_at=excluded.received_at
                """,
                (aid, seq, len(data), sha256_bytes(data),
                 str(dest.relative_to(self.root)), ts),
            )
            self._audit(conn, att["agent_id"], "agent", "chunk.put", "attachment", aid,
                        f"seq={seq} bytes={len(data)}")
            conn.commit()
        finally:
            conn.close()
        return {"attachment_id": aid, "seq": seq, "size": len(data), "sha256": sha256_bytes(data)}

    def get_chunk_row(self, aid: str, seq: int) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM chunks WHERE attachment_id=? AND seq=?", (aid, seq)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def read_chunk_bytes(self, row: dict[str, Any]) -> bytes:
        return (self.root / row["path"]).read_bytes()

    # -------------------------------------------------------------- completion
    def complete_upload(self, aid: str) -> dict[str, Any]:
        att = self.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        if att["status"] == "accepted":
            return att  # idempotent completion

        conn = self._connect()
        try:
            # Re-check the gate against a fresh snapshot inside the write txn.
            fresh = dict(conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone())
            fresh["auth_scope"] = att["auth_scope"]
            if fresh["withdrawn_at"] is not None and not self.post_withdrawal_completion_allowed(
                conn, fresh
            ):
                raise conflict(
                    "POST_WITHDRAWAL_COMPLETION_DENIED",
                    "upload was never complete and was withdrawn without a preservation "
                    "record that predates the withdrawal and points to this upload",
                    attachment_id=aid,
                )
            rows = conn.execute(
                "SELECT seq, path FROM chunks WHERE attachment_id=? ORDER BY seq", (aid,)
            ).fetchall()
            seqs = [r["seq"] for r in rows]
            expected_seqs = list(range(att["total_chunks"]))
            if seqs != expected_seqs:
                missing = [s for s in expected_seqs if s not in seqs]
                raise conflict("CHUNKS_INCOMPLETE", "not all chunks received",
                               missing=missing, received=seqs)
            assembled = bytearray()
            for r in rows:
                assembled.extend((self.root / r["path"]).read_bytes())
            data = bytes(assembled)
            digest = sha256_bytes(data)
            if digest != att["declared_sha256"]:
                raise ServiceError(
                    422, "FINAL_HASH_MISMATCH",
                    "assembled content does not match declared sha256",
                    details={"expected": att["declared_sha256"], "actual": digest},
                )
            if len(data) != att["declared_size"]:
                raise ServiceError(422, "SIZE_MISMATCH", "assembled size does not match declared size")

            rel = self.rel_attachment_path(aid)
            dest = self.root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name("original.bin.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, dest)

            ts = now_iso()
            conn.execute(
                "UPDATE attachments SET status='accepted', sha256=?, byte_size=?, storage_path=?,"
                " completed_at=? WHERE id=?",
                (digest, len(data), rel, ts, aid),
            )
            # Assembly succeeded: per-chunk files are no longer needed.
            conn.execute("DELETE FROM chunks WHERE attachment_id=?", (aid,))
            shutil.rmtree(self.chunk_dir / aid, ignore_errors=True)

            # Publish only when the current authorization is public and the
            # attachment has not been withdrawn.  A post-withdrawal completion
            # happens with scope 'revoked', so it never reaches the public index.
            auth = conn.execute(
                "SELECT scope FROM authorizations WHERE attachment_id=?", (aid,)
            ).fetchone()
            if auth is not None and auth["scope"] == "public" and fresh["withdrawn_at"] is None:
                self._publish_locked(conn, aid, ts)

            self._audit(conn, att["agent_id"], "agent", "upload.complete", "attachment", aid,
                        f"sha256={digest} bytes={len(data)}")
            conn.commit()
        finally:
            conn.close()
        return self.get_attachment(aid)  # type: ignore[return-value]

    # ------------------------------------------------------------ authorization
    def _publish_locked(self, conn: sqlite3.Connection, aid: str, ts: str) -> None:
        att = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
        if att is None:
            return
        conn.execute(
            """
            INSERT INTO public_index(attachment_id, survey_id, filename, sha256, byte_size,
                download_path, published_at)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(attachment_id) DO UPDATE SET
                survey_id=excluded.survey_id, filename=excluded.filename, sha256=excluded.sha256,
                byte_size=excluded.byte_size, download_path=excluded.download_path,
                published_at=excluded.published_at
            """,
            (aid, att["survey_id"], att["filename"], att["sha256"] or att["declared_sha256"],
             att["byte_size"] if att["byte_size"] is not None else att["declared_size"],
             f"/public/attachments/{aid}/download", ts),
        )
        conn.execute("UPDATE attachments SET public_indexed=1 WHERE id=?", (aid,))

    def _unpublish_locked(self, conn: sqlite3.Connection, aid: str) -> None:
        conn.execute("DELETE FROM public_index WHERE attachment_id=?", (aid,))
        conn.execute("UPDATE attachments SET public_indexed=0 WHERE id=?", (aid,))

    def set_authorization(self, aid: str, actor_id: str, scope: str,
                           note: str | None = None) -> dict[str, Any]:
        if scope not in ("public", "restricted"):
            raise ServiceError(400, "BAD_SCOPE", "scope must be 'public' or 'restricted'")
        att = self.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        if att["respondent_id"] != actor_id:
            raise forbidden("NOT_YOUR_ATTACHMENT", "only the respondent who owns the authorization may change it")
        if att["withdrawn_at"] is not None:
            raise conflict("ATTACHMENT_WITHDRAWN", "withdrawn attachment authorization cannot be corrected")

        conn = self._connect()
        try:
            auth = conn.execute(
                "SELECT * FROM authorizations WHERE attachment_id=?", (aid,)
            ).fetchone()
            old_scope = auth["scope"] if auth else "pending"
            old_version = auth["version"] if auth else 0
            if old_scope == scope and (note is None or (auth and auth["note"] == note)):
                return {"attachment_id": aid, "scope": scope, "version": old_version,
                        "changed": False}
            new_version = old_version + 1
            ts = now_iso()
            event = "granted" if old_scope == "pending" else "corrected"
            conn.execute(
                "UPDATE authorizations SET scope=?, version=?, note=?, updated_at=?"
                " WHERE attachment_id=?",
                (scope, new_version, note, ts, aid),
            )
            conn.execute(
                "INSERT INTO authorization_events(attachment_id, actor_id, event, scope,"
                " version, at, detail) VALUES (?,?,?,?,?,?,?)",
                (aid, actor_id, event, scope, new_version, ts, note or f"{old_scope} -> {scope}"),
            )
            if scope == "public":
                fresh = conn.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
                if fresh["status"] == "accepted":
                    self._publish_locked(conn, aid, ts)
            else:  # restricted: public grant corrected away -> remove from public index now
                self._unpublish_locked(conn, aid)
            self._audit(conn, actor_id, "respondent", f"authorization.{event}",
                        "attachment", aid, f"{old_scope} -> {scope} v{new_version}")
            conn.commit()
        finally:
            conn.close()
        return {"attachment_id": aid, "scope": scope, "version": new_version, "changed": True,
                "previous_scope": old_scope}

    def authorization_events(self, aid: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM authorization_events WHERE attachment_id=? ORDER BY id", (aid,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def withdraw(self, aid: str, actor_id: str, reason: str | None = None) -> dict[str, Any]:
        att = self.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        if att["respondent_id"] != actor_id:
            raise forbidden("NOT_YOUR_ATTACHMENT", "only the respondent may withdraw their attachment")
        if att["withdrawn_at"] is not None:
            return {"attachment_id": aid, "withdrawn": True, "already_withdrawn": True,
                    "withdrawn_at": att["withdrawn_at"]}
        ts = now_iso()
        conn = self._connect()
        try:
            auth = conn.execute(
                "SELECT version FROM authorizations WHERE attachment_id=?", (aid,)
            ).fetchone()
            new_version = (auth["version"] if auth else 0) + 1
            conn.execute(
                "UPDATE attachments SET withdrawn_at=?, withdraw_reason=? WHERE id=?",
                (ts, reason, aid),
            )
            conn.execute(
                "UPDATE authorizations SET scope='revoked', version=?, note=COALESCE(note,?),"
                " updated_at=? WHERE attachment_id=?",
                (new_version, reason or "withdrawn by respondent", ts, aid),
            )
            self._unpublish_locked(conn, aid)
            conn.execute(
                "INSERT INTO authorization_events(attachment_id, actor_id, event, scope,"
                " version, at, detail) VALUES (?,?, 'withdrawn', 'revoked', ?, ?, ?)",
                (aid, actor_id, new_version, ts, reason or "respondent withdrawal"),
            )
            self._audit(conn, actor_id, "respondent", "attachment.withdraw",
                        "attachment", aid, reason or "")
            conn.commit()
        finally:
            conn.close()
        result = self.get_attachment(aid)
        assert result is not None
        result["already_withdrawn"] = False
        return result

    # ----------------------------------------------------------------- disputes
    def create_dispute(self, *, survey_id: str, title: str,
                       target_attachment_id: str,
                       arbitrator_id: str | None = None) -> dict[str, Any]:
        survey = self.get_survey(survey_id)
        if survey is None:
            raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
        target = self.get_attachment(target_attachment_id)
        if target is None:
            raise not_found("ATTACHMENT_NOT_FOUND",
                            f"target upload {target_attachment_id} not found")
        if target["survey_id"] != survey_id:
            raise ServiceError(400, "DISPUTE_SURVEY_MISMATCH",
                               "dispute survey must match the targeted attachment's survey")
        did = new_id("disp")
        ts = now_iso()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO disputes(id, survey_id, title, target_attachment_id, created_at)"
                " VALUES (?,?,?,?,?)",
                (did, survey_id, title, target_attachment_id, ts),
            )
            self._audit(conn, arbitrator_id, "arbitrator", "dispute.create", "dispute", did,
                        f"target={target_attachment_id}")
            conn.commit()
        finally:
            conn.close()
        return self.get_dispute(did)  # type: ignore[return-value]

    def get_dispute(self, dispute_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM disputes WHERE id=?", (dispute_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    # ------------------------------------------------------------- preservation
    def create_preservation(self, *, attachment_id: str, dispute_id: str,
                            arbitrator_id: str, reason: str | None = None) -> dict[str, Any]:
        att = self.get_attachment(attachment_id)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {attachment_id} not found")
        arb = self.get_actor(arbitrator_id)
        if not arb or arb["role"] != "arbitrator":
            raise forbidden("ARBITRATOR_REQUIRED", "only arbitrators may apply preservation")
        survey = self.get_survey(att["survey_id"])
        if survey is None:
            raise not_found("SURVEY_NOT_FOUND", "attachment survey missing")
        if survey["status"] != "open":
            raise conflict("SURVEY_SEALED",
                           "survey is sealed; preservation applications are only accepted before sealing")
        dispute = self.get_dispute(dispute_id)
        if dispute is None:
            raise not_found("DISPUTE_NOT_FOUND", f"dispute {dispute_id} not found")
        if dispute["survey_id"] != att["survey_id"]:
            raise ServiceError(400, "DISPUTE_SURVEY_MISMATCH",
                               "dispute and attachment belong to different surveys")
        if dispute["target_attachment_id"] != attachment_id:
            raise conflict(
                "DISPUTE_TARGET_MISMATCH",
                "the dispute does not point to this exact upload; preservation requires the "
                "dispute to reference the specific evidence",
                dispute_target=dispute["target_attachment_id"], attachment=attachment_id,
            )
        pid = new_id("pres")
        ts = now_iso()
        conn = self._connect()
        try:
            try:
                conn.execute(
                    """
                    INSERT INTO preservations(id, attachment_id, dispute_id, survey_id,
                        arbitrator_id, reason, status, created_at)
                    VALUES (?,?,?,?,?,?, 'active', ?)
                    """,
                    (pid, attachment_id, dispute_id, att["survey_id"], arbitrator_id,
                     reason, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise conflict("PRESERVATION_ALREADY_ACTIVE",
                               "this attachment already has an active preservation") from exc
            self._audit(conn, arbitrator_id, "arbitrator", "preservation.create",
                        "preservation", pid, f"attachment={attachment_id} dispute={dispute_id}")
            conn.commit()
        finally:
            conn.close()
        return self.get_preservation(pid)  # type: ignore[return-value]

    def end_preservation(self, preservation_id: str, arbitrator_id: str,
                         reason: str | None = None) -> dict[str, Any]:
        pres = self.get_preservation(preservation_id)
        if pres is None:
            raise not_found("PRESERVATION_NOT_FOUND", f"preservation {preservation_id} not found")
        if pres["status"] == "ended":
            return pres
        ts = now_iso()
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE preservations SET status='ended', ended_at=?, end_reason=? WHERE id=?",
                (ts, reason or "preservation ended by arbitrator", preservation_id),
            )
            self._audit(conn, arbitrator_id, "arbitrator", "preservation.end",
                        "preservation", preservation_id, reason or "")
            conn.commit()
        finally:
            conn.close()
        return self.get_preservation(preservation_id)  # type: ignore[return-value]

    def get_preservation(self, preservation_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT p.*, a.filename AS attachment_filename, a.survey_id AS attachment_survey
                FROM preservations p JOIN attachments a ON a.id = p.attachment_id
                WHERE p.id = ?
                """,
                (preservation_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def active_preservation(self, attachment_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                """
                SELECT * FROM preservations
                WHERE attachment_id=? AND status='active'
                ORDER BY created_at DESC LIMIT 1
                """,
                (attachment_id,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_preservations(self, *, status: str | None = None) -> list[dict[str, Any]]:
        sql = [
            "SELECT p.*, a.filename AS attachment_filename FROM preservations p",
            "JOIN attachments a ON a.id=p.attachment_id WHERE 1=1",
        ]
        params: list[Any] = []
        if status:
            sql.append("AND p.status=?")
            params.append(status)
        sql.append("ORDER BY p.created_at")
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute("\n".join(sql), params).fetchall()]
        finally:
            conn.close()

    # -------------------------------------------------------------- public side
    def public_index(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM public_index ORDER BY published_at, attachment_id"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_public_entry(self, attachment_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM public_index WHERE attachment_id=?", (attachment_id,)
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    @staticmethod
    def publicly_available(att: dict[str, Any], entry: dict[str, Any] | None) -> bool:
        return (
            att is not None
            and att.get("status") == "accepted"
            and att.get("withdrawn_at") is None
            and att.get("auth_scope") == "public"
            and entry is not None
        )

    # ---------------------------------------------------------------- cleanup
    def cleanup_once(self) -> dict[str, Any]:
        started = now_iso()
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO cleanup_runs(started_at) VALUES (?)", (started,)
            )
            run_id = int(cur.lastrowid)  # type: ignore[arg-type]
            conn.commit()
        finally:
            conn.close()

        report: dict[str, Any] = {
            "run_id": run_id,
            "started_at": started,
            "deleted_originals": [],
            "deleted_chunk_dirs": [],
            "kept_preserved_originals": [],
            "kept_preserved_chunks": [],
            "kept_public_originals": [],
            "kept_active_uploads": [],
            "missing_files": [],
            "orphan_dirs_removed": [],
        }

        conn = self._connect()
        try:
            att_rows = conn.execute("SELECT id FROM attachments ORDER BY created_at").fetchall()
            att_ids = [r["id"] for r in att_rows]
            for aid in att_ids:
                att = self.get_attachment(aid)
                assert att is not None
                pres = self.active_preservation(aid)
                entry = self.get_public_entry(aid)
                orig_rel = att.get("storage_path")
                orig = self.root / orig_rel if orig_rel else self.abs_attachment_path(aid)

                # --- assembled original bytes ---------------------------------
                if att["status"] == "accepted" and orig_rel:
                    if pres is not None:
                        if orig.exists():
                            report["kept_preserved_originals"].append(
                                {"attachment_id": aid, "preservation_id": pres["id"]})
                        else:
                            report["missing_files"].append(
                                {"attachment_id": aid, "path": str(orig)})
                    elif self.publicly_available(att, entry):
                        report["kept_public_originals"].append({"attachment_id": aid})
                    else:
                        if orig.exists():
                            orig.unlink()
                            report["deleted_originals"].append(
                                {"attachment_id": aid, "path": str(orig.relative_to(self.root)),
                                 "reason": "no active preservation and not currently public"})
                        self._remove_empty_parents(orig.parent, self.attach_dir)
                        ts = now_iso()
                        conn.execute(
                            "UPDATE attachments SET purged_at=?, purge_reason=? WHERE id=?",
                            (ts, f"cleanup run {run_id}: original removed (no active preservation)", aid),
                        )

                # --- per-chunk files for upload sessions ----------------------
                cdir = self.chunk_dir / aid
                if att["status"] == "accepted":
                    if cdir.exists():
                        shutil.rmtree(cdir, ignore_errors=True)
                        conn.execute("DELETE FROM chunks WHERE attachment_id=?", (aid,))
                        report["deleted_chunk_dirs"].append({"attachment_id": aid, "stage": "accepted"})
                elif att["withdrawn_at"] is not None:
                    if pres is not None:
                        report["kept_preserved_chunks"].append(
                            {"attachment_id": aid, "preservation_id": pres["id"]})
                    elif cdir.exists():
                        shutil.rmtree(cdir, ignore_errors=True)
                        conn.execute("DELETE FROM chunks WHERE attachment_id=?", (aid,))
                        report["deleted_chunk_dirs"].append(
                            {"attachment_id": aid, "stage": "withdrawn-upload"})
                        conn.execute(
                            "UPDATE attachments SET purged_at=COALESCE(purged_at,?), purge_reason=?"
                            " WHERE id=?",
                            (now_iso(),
                             f"cleanup run {run_id}: partial chunks removed after withdrawal", aid),
                        )
                else:
                    report["kept_active_uploads"].append({"attachment_id": aid})

            # --- orphan directories not referenced by any attachment ---------
            known = set(att_ids)
            for base, key in ((self.chunk_dir, "chunks"), (self.attach_dir, "attachments")):
                if not base.exists():
                    continue
                for child in base.iterdir():
                    if child.is_dir() and child.name not in known:
                        shutil.rmtree(child, ignore_errors=True)
                        report["orphan_dirs_removed"].append({"kind": key, "name": child.name})

            self._audit(conn, None, "system", "cleanup.run", "cleanup_run", str(run_id),
                        json.dumps({k: (len(v) if isinstance(v, list) else v)
                                    for k, v in report.items() if k.endswith(("s",))},
                                   ensure_ascii=False))
            ended = now_iso()
            report["ended_at"] = ended
            conn.execute(
                "UPDATE cleanup_runs SET ended_at=?, report_json=? WHERE id=?",
                (ended, json.dumps(report, ensure_ascii=False), run_id),
            )
            conn.commit()
        finally:
            conn.close()
        return report

    @staticmethod
    def _remove_empty_parents(path: Path, stop: Path) -> None:
        try:
            path.rmdir()
        except OSError:
            return
        parent = path.parent
        while parent != stop and stop in parent.parents:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent

    # ------------------------------------------------------------- misc helpers
    def audit_tail(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def cleanup_history(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, started_at, ended_at, report_json FROM cleanup_runs ORDER BY id"
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                if d.get("report_json"):
                    d["report"] = json.loads(d.pop("report_json"))
                out.append(d)
            return out
        finally:
            conn.close()
