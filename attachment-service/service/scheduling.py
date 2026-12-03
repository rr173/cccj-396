"""Daily interview scheduling domain for the community survey service.

This module is a peer of :mod:`service.finance` / :mod:`service.ballot`: it
opens the same ``service.sqlite3`` database (reusing ``surveys`` /
``actors`` / ``audit_log``) and adds the ``sched_*`` tables.

Domain rules enforced here:

* Dispatchers register interview **requests** (one per respondent per survey
  per day), person **shifts** (at most one per person per day) and
  directional **travel times** between areas; the two directions may differ.
* A generated itinerary is a full snapshot plan from :mod:`service.planner`.
  Only one itinerary per survey/day may be ``active``; the dispatcher enables
  a generated itinerary, and every change to a shift, a travel leg or a
  pending (unconfirmed) request invalidates the active itinerary.  Confirmed
  appointments remain visible forever.
* Respondents see their own current arrangement and confirm the start time
  of *that visible itinerary*.  Once confirmed, the request is only scheduled
  again as a pending request after the respondent themselves cancels the
  confirmation.  An invalid (superseded) itinerary cannot accept new
  confirmations.
* Re-planning is lexicographic: keep as many confirmed appointments as
  possible at their original time, then staff as many pending requests as
  possible.  Confirmed appointments that cannot be staffed keep their time
  and are reported as ``understaffed``; pending requests that cannot be
  placed are ``unscheduled``.
* Dispatchers may replace attending staff on a generated itinerary without
  re-running the global optimization, as long as every hard rule still
  holds (shift bounds, language, travel legs, no overlapping attendance).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from .errors import ServiceError, conflict, forbidden, not_found
from .planner import (
    DEFAULT_NODE_LIMIT,
    Assignment,
    Plan,
    Request,
    SchedulingTooComplex,
    Shift,
    TravelIndex,
    missing_roles,
    plan_confirmed_only,
    plan_day,
)

ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ROLE_INTERVIEWER = "interviewer"
ROLE_INTERPRETER = "interpreter"
SHIFT_ROLES = (ROLE_INTERVIEWER, ROLE_INTERPRETER)

ITIN_DRAFT = "draft"
ITIN_ACTIVE = "active"
ITIN_INVALID = "invalid"

SCHED_SCHEMA = """
CREATE TABLE IF NOT EXISTS sched_requests (
    id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    plan_date TEXT NOT NULL,
    respondent_id TEXT NOT NULL REFERENCES actors(id),
    area TEXT NOT NULL,
    avail_from INTEGER NOT NULL CHECK (avail_from >= 0 AND avail_from < 1440),
    avail_to INTEGER NOT NULL CHECK (avail_to > 0 AND avail_to <= 1440),
    duration_min INTEGER NOT NULL CHECK (duration_min > 0),
    interpreter_required INTEGER NOT NULL DEFAULT 0 CHECK (interpreter_required IN (0,1)),
    language TEXT,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','confirmed')),
    confirmed_start INTEGER,
    confirmed_itinerary_id TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    seq INTEGER NOT NULL DEFAULT 0,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (survey_id, plan_date, respondent_id),
    CHECK (avail_to > avail_from),
    CHECK (avail_to - avail_from >= duration_min),
    CHECK ((interpreter_required = 0) OR (language IS NOT NULL AND language <> ''))
);

CREATE TABLE IF NOT EXISTS sched_shifts (
    id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    plan_date TEXT NOT NULL,
    person_id TEXT NOT NULL REFERENCES actors(id),
    role TEXT NOT NULL CHECK (role IN ('interviewer','interpreter')),
    shift_from INTEGER NOT NULL CHECK (shift_from >= 0 AND shift_from < 1440),
    shift_to INTEGER NOT NULL CHECK (shift_to > 0 AND shift_to <= 1440),
    start_area TEXT NOT NULL,
    end_area TEXT NOT NULL,
    languages_json TEXT NOT NULL DEFAULT '[]',
    version INTEGER NOT NULL DEFAULT 1,
    created_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (survey_id, plan_date, person_id),
    CHECK (shift_to > shift_from)
);

CREATE TABLE IF NOT EXISTS sched_travel (
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    plan_date TEXT NOT NULL,
    from_area TEXT NOT NULL,
    to_area TEXT NOT NULL,
    travel_min INTEGER NOT NULL CHECK (travel_min >= 0),
    version INTEGER NOT NULL DEFAULT 1,
    updated_by TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (survey_id, plan_date, from_area, to_area),
    CHECK (from_area <> to_area)
);

CREATE TABLE IF NOT EXISTS sched_itineraries (
    id TEXT PRIMARY KEY,
    survey_id TEXT NOT NULL REFERENCES surveys(id),
    plan_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('draft','active','invalid')),
    plan_json TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 1,
    superseded_by TEXT,
    invalidated_reason TEXT,
    created_by TEXT,
    created_at TEXT NOT NULL,
    activated_at TEXT,
    invalidated_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_sched_itinerary_day
    ON sched_itineraries(survey_id, plan_date, created_at);

CREATE TABLE IF NOT EXISTS sched_itinerary_entries (
    itinerary_id TEXT NOT NULL REFERENCES sched_itineraries(id),
    request_id TEXT NOT NULL REFERENCES sched_requests(id),
    seq INTEGER NOT NULL,
    start_min INTEGER NOT NULL,
    end_min INTEGER NOT NULL,
    interviewer_id TEXT NOT NULL,
    interpreter_id TEXT,
    PRIMARY KEY (itinerary_id, request_id)
);

CREATE INDEX IF NOT EXISTS ix_sched_entry_person
    ON sched_itinerary_entries(itinerary_id, interviewer_id);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def require_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ServiceError(
            400, "BAD_SCHED_ID",
            f"{field} must be 1-96 chars of letters, digits, '_', '.', ':', '-'")
    return value


def require_date(value: Any) -> str:
    if not isinstance(value, str) or not DATE_RE.match(value):
        raise ServiceError(400, "BAD_PLAN_DATE",
                           "plan_date must be a calendar date in YYYY-MM-DD form")
    return value


def require_minute(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServiceError(400, "BAD_MINUTE", f"{field} must be an integer minute count")
    if not 0 <= value <= 1440:
        raise ServiceError(400, "BAD_MINUTE", f"{field} must be within [0, 1440]")
    return value


class SchedulingStore:
    """Requests, shifts, travel legs, itineraries and confirmations."""

    def __init__(self, db_path: str | Path, node_limit: int | None = None):
        self.db_path = Path(db_path)
        self._node_limit = node_limit or DEFAULT_NODE_LIMIT
        # Process-wide serialization of mutating operations; BEGIN IMMEDIATE
        # additionally serializes writers in other processes.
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
            conn.executescript(SCHED_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    def _audit(self, conn: sqlite3.Connection, actor_id: str | None, role: str | None,
               action: str, target_type: str | None = None, target_id: str | None = None,
               detail: str | None = None) -> None:
        conn.execute(
            "INSERT INTO audit_log(at, actor_id, role, action, target_type, target_id, detail)"
            " VALUES (?,?,?,?,?,?,?)",
            (now_iso(), actor_id, role or "scheduler", action, target_type, target_id, detail),
        )

    def _survey_exists(self, conn: sqlite3.Connection, survey_id: str) -> bool:
        return conn.execute("SELECT 1 FROM surveys WHERE id=?", (survey_id,)).fetchone() is not None

    def _assert_actor_role(self, conn: sqlite3.Connection, actor_id: str,
                           roles: tuple[str, ...]) -> None:
        row = conn.execute("SELECT role FROM actors WHERE id=?", (actor_id,)).fetchone()
        if row is None:
            raise not_found("ACTOR_NOT_FOUND", f"actor {actor_id} does not exist")
        if row["role"] not in roles:
            raise ServiceError(
                400, "ACTOR_ROLE_UNSUITABLE",
                f"actor {actor_id} has role {row['role']!r}; expected one of {roles}",
                details={"actor_id": actor_id, "actual_role": row["role"],
                         "expected_roles": list(roles)})

    def _active_itinerary(self, conn: sqlite3.Connection, survey_id: str,
                          plan_date: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM sched_itineraries WHERE survey_id=? AND plan_date=?"
            " AND status='active' ORDER BY created_at DESC LIMIT 1",
            (survey_id, plan_date)).fetchone()

    def _invalidate_active_locked(self, conn: sqlite3.Connection, survey_id: str,
                                  plan_date: str, reason: str,
                                  actor_id: str | None = None) -> str | None:
        """Mark the current active itinerary invalid; return its id or None."""
        row = self._active_itinerary(conn, survey_id, plan_date)
        if row is None:
            return None
        ts = now_iso()
        conn.execute(
            "UPDATE sched_itineraries SET status='invalid', invalidated_reason=?,"
            " invalidated_at=? WHERE id=?",
            (reason, ts, row["id"]))
        self._audit(conn, actor_id, "scheduler", "sched.itinerary.invalidate",
                    "sched_itinerary", row["id"], reason)
        return row["id"]

    # ------------------------------------------------------------------ requests
    def register_request(self, *, survey_id: str, plan_date: str, respondent_id: str,
                         area: str, avail_from: int, avail_to: int, duration_min: int,
                         interpreter_required: bool, language: str | None,
                         actor_id: str | None = None) -> dict:
        require_id(survey_id, "survey_id")
        require_date(plan_date)
        require_id(respondent_id, "respondent_id")
        if not isinstance(area, str) or not area.strip():
            raise ServiceError(400, "BAD_AREA", "area is required")
        area = area.strip()
        avail_from = require_minute(avail_from, "avail_from")
        avail_to = require_minute(avail_to, "avail_to")
        if isinstance(duration_min, bool) or not isinstance(duration_min, int) \
                or duration_min <= 0:
            raise ServiceError(400, "BAD_DURATION",
                               "duration_min must be a positive integer number of minutes")
        if avail_to <= avail_from or avail_to - avail_from < duration_min:
            raise ServiceError(400, "BAD_AVAILABILITY",
                               "availability window must contain the interview duration")
        if interpreter_required:
            if not isinstance(language, str) or not language.strip():
                raise ServiceError(400, "BAD_LANGUAGE",
                                   "an interpreter-required request must name a language")
            language = language.strip()
        else:
            language = None

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._survey_exists(conn, survey_id):
                    raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
                self._assert_actor_role(conn, respondent_id, ("respondent",))
                existing = conn.execute(
                    "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?"
                    " AND respondent_id=?",
                    (survey_id, plan_date, respondent_id)).fetchone()
                ts = now_iso()
                if existing is not None:
                    raise conflict(
                        "REQUEST_EXISTS",
                        "this respondent already has a request for that survey/day; "
                        "cancel the confirmation or update the request instead",
                        request_id=existing["id"], status=existing["status"])
                rid = new_id("req")
                ts = now_iso()
                next_seq = conn.execute(
                    "SELECT COALESCE(MAX(seq), -1) + 1 AS next_seq"
                    " FROM sched_requests WHERE survey_id=? AND plan_date=?",
                    (survey_id, plan_date)).fetchone()["next_seq"]
                conn.execute(
                    "INSERT INTO sched_requests(id, survey_id, plan_date, respondent_id,"
                    " area, avail_from, avail_to, duration_min, interpreter_required,"
                    " language, status, version, seq, created_by, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,'pending',1,?,?,?,?)",
                    (rid, survey_id, plan_date, respondent_id, area, avail_from, avail_to,
                     duration_min, 1 if interpreter_required else 0, language,
                     next_seq, actor_id, ts, ts))
                # A new pending request invalidates any itinerary built without it.
                self._invalidate_active_locked(
                    conn, survey_id, plan_date,
                    f"request {rid} registered after itinerary generation", actor_id)
                self._audit(conn, actor_id, "scheduler", "sched.request.register",
                            "sched_request", rid,
                            f"date={plan_date} respondent={respondent_id} area={area}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_request(rid)  # type: ignore[return-value]

    def update_request(self, request_id: str, *, area: str | None = None,
                       avail_from: int | None = None, avail_to: int | None = None,
                       duration_min: int | None = None,
                       interpreter_required: bool | None = None,
                       language: str | None = None,
                       actor_id: str | None = None) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM sched_requests WHERE id=?", (request_id,)).fetchone()
                if row is None:
                    raise not_found("REQUEST_NOT_FOUND",
                                    f"request {request_id} not found")
                if row["status"] == "confirmed":
                    raise conflict(
                        "REQUEST_CONFIRMED_LOCKED",
                        "a confirmed request cannot be edited; the respondent must cancel"
                        " the confirmation first so it returns to the pending pool")
                new = dict(row)
                if area is not None:
                    if not isinstance(area, str) or not area.strip():
                        raise ServiceError(400, "BAD_AREA", "area is required")
                    new["area"] = area.strip()
                if avail_from is not None:
                    new["avail_from"] = require_minute(avail_from, "avail_from")
                if avail_to is not None:
                    new["avail_to"] = require_minute(avail_to, "avail_to")
                if duration_min is not None:
                    if isinstance(duration_min, bool) or not isinstance(duration_min, int) \
                            or duration_min <= 0:
                        raise ServiceError(400, "BAD_DURATION",
                                           "duration_min must be a positive integer")
                    new["duration_min"] = duration_min
                if interpreter_required is not None:
                    new["interpreter_required"] = 1 if interpreter_required else 0
                if language is not None:
                    new["language"] = language.strip() or None
                if new["interpreter_required"] == 1 and not new["language"]:
                    raise ServiceError(400, "BAD_LANGUAGE",
                                       "an interpreter-required request must name a language")
                if new["interpreter_required"] == 0:
                    new["language"] = None
                if new["avail_to"] <= new["avail_from"] \
                        or new["avail_to"] - new["avail_from"] < new["duration_min"]:
                    raise ServiceError(400, "BAD_AVAILABILITY",
                                       "availability window must contain the interview duration")
                ts = now_iso()
                conn.execute(
                    "UPDATE sched_requests SET area=?, avail_from=?, avail_to=?,"
                    " duration_min=?, interpreter_required=?, language=?, version=version+1,"
                    " updated_at=? WHERE id=?",
                    (new["area"], new["avail_from"], new["avail_to"], new["duration_min"],
                     new["interpreter_required"], new["language"], ts, request_id))
                self._invalidate_active_locked(
                    conn, row["survey_id"], row["plan_date"],
                    f"pending request {request_id} changed", actor_id)
                self._audit(conn, actor_id, "scheduler", "sched.request.update",
                            "sched_request", request_id, "pending request edited")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_request(request_id)  # type: ignore[return-value]

    def get_request(self, request_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sched_requests WHERE id=?", (request_id,)).fetchone()
            return self._request_dict(row) if row else None
        finally:
            conn.close()

    def list_requests(self, *, survey_id: str, plan_date: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?"
                " ORDER BY seq, id", (survey_id, plan_date)).fetchall()
            return [self._request_dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _request_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["interpreter_required"] = bool(d["interpreter_required"])
        return d

    # -------------------------------------------------------------------- shifts
    def register_shift(self, *, survey_id: str, plan_date: str, person_id: str, role: str,
                       shift_from: int, shift_to: int, start_area: str, end_area: str,
                       languages: list[str] | None = None,
                       actor_id: str | None = None) -> dict:
        require_id(survey_id, "survey_id")
        require_date(plan_date)
        require_id(person_id, "person_id")
        if role not in SHIFT_ROLES:
            raise ServiceError(400, "BAD_SHIFT_ROLE",
                               f"role must be one of {SHIFT_ROLES}")
        shift_from = require_minute(shift_from, "shift_from")
        shift_to = require_minute(shift_to, "shift_to")
        if shift_to <= shift_from:
            raise ServiceError(400, "BAD_SHIFT_WINDOW", "shift_to must be after shift_from")
        if not isinstance(start_area, str) or not start_area.strip():
            raise ServiceError(400, "BAD_AREA", "start_area is required")
        if not isinstance(end_area, str) or not end_area.strip():
            raise ServiceError(400, "BAD_AREA", "end_area is required")
        start_area, end_area = start_area.strip(), end_area.strip()
        langs = self._validate_languages(role, languages)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._survey_exists(conn, survey_id):
                    raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
                self._assert_actor_role(conn, person_id, ("agent", "staff"))
                existing = conn.execute(
                    "SELECT * FROM sched_shifts WHERE survey_id=? AND plan_date=?"
                    " AND person_id=?", (survey_id, plan_date, person_id)).fetchone()
                if existing is not None:
                    raise conflict("SHIFT_EXISTS",
                                   "this person already has a shift that day; update it instead",
                                   shift_id=existing["id"])
                sid = new_id("shift")
                ts = now_iso()
                conn.execute(
                    "INSERT INTO sched_shifts(id, survey_id, plan_date, person_id, role,"
                    " shift_from, shift_to, start_area, end_area, languages_json,"
                    " version, created_by, created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?,?)",
                    (sid, survey_id, plan_date, person_id, role, shift_from, shift_to,
                     start_area, end_area, json.dumps(sorted(langs), ensure_ascii=False),
                     actor_id, ts, ts))
                self._invalidate_active_locked(
                    conn, survey_id, plan_date,
                    f"shift {sid} registered after itinerary generation", actor_id)
                self._audit(conn, actor_id, "scheduler", "sched.shift.register",
                            "sched_shift", sid,
                            f"date={plan_date} person={person_id} role={role}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_shift(sid)  # type: ignore[return-value]

    def update_shift(self, shift_id: str, *, role: str | None = None,
                     shift_from: int | None = None, shift_to: int | None = None,
                     start_area: str | None = None, end_area: str | None = None,
                     languages: list[str] | None = None,
                     actor_id: str | None = None) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM sched_shifts WHERE id=?", (shift_id,)).fetchone()
                if row is None:
                    raise not_found("SHIFT_NOT_FOUND", f"shift {shift_id} not found")
                new = dict(row)
                new["languages"] = json.loads(row["languages_json"])
                if role is not None:
                    if role not in SHIFT_ROLES:
                        raise ServiceError(400, "BAD_SHIFT_ROLE",
                                           f"role must be one of {SHIFT_ROLES}")
                    new["role"] = role
                if shift_from is not None:
                    new["shift_from"] = require_minute(shift_from, "shift_from")
                if shift_to is not None:
                    new["shift_to"] = require_minute(shift_to, "shift_to")
                if start_area is not None:
                    if not start_area.strip():
                        raise ServiceError(400, "BAD_AREA", "start_area is required")
                    new["start_area"] = start_area.strip()
                if end_area is not None:
                    if not end_area.strip():
                        raise ServiceError(400, "BAD_AREA", "end_area is required")
                    new["end_area"] = end_area.strip()
                if languages is not None:
                    new["languages"] = self._validate_languages(new["role"], languages)
                if new["shift_to"] <= new["shift_from"]:
                    raise ServiceError(400, "BAD_SHIFT_WINDOW",
                                       "shift_to must be after shift_from")
                ts = now_iso()
                conn.execute(
                    "UPDATE sched_shifts SET role=?, shift_from=?, shift_to=?,"
                    " start_area=?, end_area=?, languages_json=?, version=version+1,"
                    " updated_at=? WHERE id=?",
                    (new["role"], new["shift_from"], new["shift_to"], new["start_area"],
                     new["end_area"], json.dumps(sorted(new["languages"]), ensure_ascii=False),
                     ts, shift_id))
                self._invalidate_active_locked(
                    conn, row["survey_id"], row["plan_date"],
                    f"shift {shift_id} changed", actor_id)
                self._audit(conn, actor_id, "scheduler", "sched.shift.update",
                            "sched_shift", shift_id,
                            f"person={row['person_id']} shift changed")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_shift(shift_id)  # type: ignore[return-value]

    @staticmethod
    def _validate_languages(role: str, languages: list[str] | None) -> list[str]:
        if role == ROLE_INTERPRETER:
            if not isinstance(languages, list) or not languages \
                    or not all(isinstance(x, str) and x.strip() for x in languages):
                raise ServiceError(400, "BAD_LANGUAGES",
                                   "an interpreter shift must list at least one language")
            return sorted({x.strip() for x in languages})
        if languages:
            raise ServiceError(400, "BAD_LANGUAGES",
                               "only interpreter shifts carry service languages")
        return []

    def get_shift(self, shift_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM sched_shifts WHERE id=?",
                               (shift_id,)).fetchone()
            return self._shift_dict(row) if row else None
        finally:
            conn.close()

    def list_shifts(self, *, survey_id: str, plan_date: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM sched_shifts WHERE survey_id=? AND plan_date=?"
                " ORDER BY person_id", (survey_id, plan_date)).fetchall()
            return [self._shift_dict(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _shift_dict(row: sqlite3.Row) -> dict:
        d = dict(row)
        d["languages"] = json.loads(d.pop("languages_json"))
        return d

    # ------------------------------------------------------------------- travel
    def upsert_travel(self, *, survey_id: str, plan_date: str, from_area: str,
                      to_area: str, travel_min: int,
                      actor_id: str | None = None) -> dict:
        require_id(survey_id, "survey_id")
        require_date(plan_date)
        if not isinstance(from_area, str) or not from_area.strip():
            raise ServiceError(400, "BAD_AREA", "from_area is required")
        if not isinstance(to_area, str) or not to_area.strip():
            raise ServiceError(400, "BAD_AREA", "to_area is required")
        from_area, to_area = from_area.strip(), to_area.strip()
        if from_area == to_area:
            raise ServiceError(400, "BAD_AREA_PAIR",
                               "same-area travel is always zero and is not registered")
        if isinstance(travel_min, bool) or not isinstance(travel_min, int) \
                or travel_min < 0:
            raise ServiceError(400, "BAD_TRAVEL_MIN",
                               "travel_min must be a non-negative integer")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._survey_exists(conn, survey_id):
                    raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
                ts = now_iso()
                conn.execute(
                    "INSERT INTO sched_travel(survey_id, plan_date, from_area, to_area,"
                    " travel_min, version, updated_by, updated_at)"
                    " VALUES (?,?,?,?,?,1,?,?)"
                    " ON CONFLICT(survey_id, plan_date, from_area, to_area) DO UPDATE SET"
                    " travel_min=excluded.travel_min, version=sched_travel.version+1,"
                    " updated_by=excluded.updated_by, updated_at=excluded.updated_at",
                    (survey_id, plan_date, from_area, to_area, travel_min, actor_id, ts))
                self._invalidate_active_locked(
                    conn, survey_id, plan_date,
                    f"travel leg {from_area}->{to_area} changed", actor_id)
                self._audit(conn, actor_id, "scheduler", "sched.travel.upsert",
                            "sched_travel", f"{survey_id}/{plan_date}/{from_area}->{to_area}",
                            f"minutes={travel_min}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_travel(survey_id, plan_date, from_area, to_area)  # type: ignore[return-value]

    def get_travel(self, survey_id: str, plan_date: str,
                   from_area: str, to_area: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sched_travel WHERE survey_id=? AND plan_date=?"
                " AND from_area=? AND to_area=?",
                (survey_id, plan_date, from_area, to_area)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def list_travel(self, *, survey_id: str, plan_date: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM sched_travel WHERE survey_id=? AND plan_date=?"
                " ORDER BY from_area, to_area", (survey_id, plan_date)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------- planning inputs
    def _load_inputs(self, conn: sqlite3.Connection, survey_id: str,
                     plan_date: str) -> tuple[list[Request], list[Shift], TravelIndex]:
        req_rows = conn.execute(
            "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?"
            " ORDER BY seq, id",
            (survey_id, plan_date)).fetchall()
        requests: list[Request] = []
        for r in req_rows:
            confirmed = r["status"] == "confirmed"
            requests.append(Request(
                id=r["id"], respondent_id=r["respondent_id"], area=r["area"],
                avail_from=r["avail_from"], avail_to=r["avail_to"],
                duration=r["duration_min"],
                language=r["language"] if r["interpreter_required"] else None,
                confirmed=confirmed,
                locked_start=r["confirmed_start"] if confirmed else None,
                order_index=r["seq"]))
        shift_rows = conn.execute(
            "SELECT * FROM sched_shifts WHERE survey_id=? AND plan_date=?"
            " ORDER BY person_id",
            (survey_id, plan_date)).fetchall()
        shifts = [
            Shift(person_id=s["person_id"], role=s["role"],
                  shift_from=s["shift_from"], shift_to=s["shift_to"],
                  start_area=s["start_area"], end_area=s["end_area"],
                  languages=frozenset(json.loads(s["languages_json"])))
            for s in shift_rows
        ]
        legs = {(t["from_area"], t["to_area"]): t["travel_min"]
                for t in conn.execute(
                    "SELECT * FROM sched_travel WHERE survey_id=? AND plan_date=?"
                    " ORDER BY from_area, to_area",
                    (survey_id, plan_date)).fetchall()}
        return requests, shifts, TravelIndex(legs)

    # -------------------------------------------------------------- generate plan
    def generate_itinerary(self, *, survey_id: str, plan_date: str,
                           actor_id: str | None = None) -> dict:
        require_id(survey_id, "survey_id")
        require_date(plan_date)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not self._survey_exists(conn, survey_id):
                    raise not_found("SURVEY_NOT_FOUND", f"survey {survey_id} not found")
                requests, shifts, travel = self._load_inputs(conn, survey_id, plan_date)
                try:
                    plan = plan_day(requests, shifts, travel,
                                    node_limit=self._node_limit)
                    # Diagnostic companion plan: confirmed visits alone.  It
                    # lets the payload distinguish "no shift can do this" from
                    # "shifts exist but confirmed visits compete for them".
                    confirmed_only = plan_confirmed_only(
                        requests, shifts, travel, node_limit=self._node_limit)
                except SchedulingTooComplex as exc:
                    raise ServiceError(503, "SCHEDULING_TOO_COMPLEX", str(exc)) from exc
                iid = new_id("itin")
                ts = now_iso()
                conn.execute(
                    "INSERT INTO sched_itineraries(id, survey_id, plan_date, status,"
                    " plan_json, generation, created_by, created_at)"
                    " VALUES (?,?,?, 'draft', ?, 1, ?, ?)",
                    (iid, survey_id, plan_date,
                     json.dumps(self._plan_payload(plan, conn, survey_id, plan_date,
                                                   confirmed_only),
                                ensure_ascii=False),
                     actor_id, ts))
                self._write_entries_locked(conn, iid, plan)
                self._audit(conn, actor_id, "scheduler", "sched.itinerary.generate",
                            "sched_itinerary", iid,
                            json.dumps(plan.summary(), ensure_ascii=False))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_itinerary(iid)  # type: ignore[return-value]

    def _write_entries_locked(self, conn: sqlite3.Connection, itinerary_id: str,
                              plan: Plan) -> None:
        for seq, assignment in enumerate(sorted(
                plan.assignments.values(),
                key=lambda a: (a.start, a.request_id))):
            conn.execute(
                "INSERT INTO sched_itinerary_entries(itinerary_id, request_id, seq,"
                " start_min, end_min, interviewer_id, interpreter_id)"
                " VALUES (?,?,?,?,?,?,?)",
                (itinerary_id, assignment.request_id, seq, assignment.start,
                 assignment.end, assignment.interviewer_id, assignment.interpreter_id))

    def _plan_payload(self, plan: Plan, conn: sqlite3.Connection,
                      survey_id: str, plan_date: str,
                      confirmed_only_plan: Plan | None = None) -> dict:
        req_rows = {r["id"]: dict(r) for r in conn.execute(
            "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?",
            (survey_id, plan_date)).fetchall()}
        assignments = []
        for a in sorted(plan.assignments.values(), key=lambda x: (x.start, x.request_id)):
            r = req_rows[a.request_id]
            assignments.append({
                "request_id": a.request_id, "respondent_id": r["respondent_id"],
                "area": r["area"], "start_min": a.start, "end_min": a.end,
                "duration_min": r["duration_min"],
                "interpreter_required": bool(r["interpreter_required"]),
                "language": r["language"], "confirmed": r["status"] == "confirmed",
                "interviewer_id": a.interviewer_id,
                "interpreter_id": a.interpreter_id,
            })
        person_itineraries = []
        for person_id, events in sorted(plan.person_orders.items()):
            person_itineraries.append({
                "person_id": person_id,
                "order": [
                    {"seq": i, "request_id": a.request_id,
                     "start_min": a.start, "end_min": a.end}
                    for i, a in enumerate(events)],
            })
        return {
            "summary": plan.summary(),
            "assignments": assignments,
            "person_itineraries": person_itineraries,
            "unstaffed_confirmed": [
                self._unstaffed_view(conn, rid, confirmed_only_plan)
                for rid in plan.unstaffed_confirmed],
            "unscheduled_pending": [
                self._unscheduled_view(conn, rid) for rid in plan.unscheduled_pending],
        }

    def _unstaffed_view(self, conn: sqlite3.Connection, request_id: str,
                        confirmed_only_plan: Plan | None = None) -> dict:
        r = conn.execute("SELECT * FROM sched_requests WHERE id=?",
                         (request_id,)).fetchone()
        _, shifts, travel = self._load_inputs(conn, r["survey_id"], r["plan_date"])
        request = Request(
            id=r["id"], respondent_id=r["respondent_id"], area=r["area"],
            avail_from=r["avail_from"], avail_to=r["avail_to"],
            duration=r["duration_min"],
            language=r["language"] if r["interpreter_required"] else None,
            confirmed=True, locked_start=r["confirmed_start"])
        roles = missing_roles(request, shifts, travel)
        if roles:
            reason = "missing_qualified_shift"
        elif confirmed_only_plan is not None and request_id in \
                confirmed_only_plan.assignments:
            # Feasible when confirmed visits are planned alone, yet the full
            # plan dropped it: another confirmed visit contests the same
            # person/time window.
            reason = "resource_contention"
        else:
            reason = "infeasible_with_current_shifts"
        return {
            "request_id": r["id"], "respondent_id": r["respondent_id"],
            "area": r["area"], "start_min": r["confirmed_start"],
            "end_min": r["confirmed_start"] + r["duration_min"],
            "duration_min": r["duration_min"], "language": r["language"],
            "interpreter_required": bool(r["interpreter_required"]),
            "reason": reason, "missing_roles": roles,
        }

    def _unscheduled_view(self, conn: sqlite3.Connection, request_id: str) -> dict:
        r = conn.execute("SELECT * FROM sched_requests WHERE id=?",
                         (request_id,)).fetchone()
        return {
            "request_id": r["id"], "respondent_id": r["respondent_id"],
            "area": r["area"], "avail_from": r["avail_from"],
            "avail_to": r["avail_to"], "duration_min": r["duration_min"],
            "interpreter_required": bool(r["interpreter_required"]),
            "language": r["language"],
        }

    # --------------------------------------------------------------- activate etc
    def activate_itinerary(self, itinerary_id: str, *,
                           actor_id: str | None = None) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM sched_itineraries WHERE id=?",
                    (itinerary_id,)).fetchone()
                if row is None:
                    raise not_found("ITINERARY_NOT_FOUND",
                                    f"itinerary {itinerary_id} not found")
                if row["status"] == ITIN_INVALID:
                    raise conflict(
                        "ITINERARY_INVALID",
                        "this itinerary was invalidated by a shift/travel/request change"
                        " and cannot be activated; generate a new one")
                current = self._active_itinerary(conn, row["survey_id"], row["plan_date"])
                ts = now_iso()
                if current is not None and current["id"] != itinerary_id:
                    conn.execute(
                        "UPDATE sched_itineraries SET status='invalid',"
                        " invalidated_reason='superseded by activation of another itinerary',"
                        " superseded_by=?, invalidated_at=? WHERE id=?",
                        (itinerary_id, ts, current["id"]))
                conn.execute(
                    "UPDATE sched_itineraries SET status='active', activated_at=?,"
                    " invalidated_reason=NULL, invalidated_at=NULL WHERE id=?",
                    (ts, itinerary_id))
                self._audit(conn, actor_id, "scheduler", "sched.itinerary.activate",
                            "sched_itinerary", itinerary_id,
                            f"date={row['plan_date']}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_itinerary(itinerary_id)  # type: ignore[return-value]

    def get_itinerary(self, itinerary_id: str) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM sched_itineraries WHERE id=?",
                (itinerary_id,)).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["plan"] = json.loads(out.pop("plan_json"))
            out["entries"] = [dict(e) for e in conn.execute(
                "SELECT * FROM sched_itinerary_entries WHERE itinerary_id=?"
                " ORDER BY seq", (itinerary_id,)).fetchall()]
            return out
        finally:
            conn.close()

    def list_itineraries(self, *, survey_id: str, plan_date: str) -> list[dict]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT id, survey_id, plan_date, status, generation,"
                " superseded_by, invalidated_reason, created_by, created_at,"
                " activated_at, invalidated_at FROM sched_itineraries"
                " WHERE survey_id=? AND plan_date=? ORDER BY created_at",
                (survey_id, plan_date)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def active_itinerary_id(self, survey_id: str, plan_date: str) -> str | None:
        conn = self._connect()
        try:
            row = self._active_itinerary(conn, survey_id, plan_date)
            return row["id"] if row else None
        finally:
            conn.close()

    # -------------------------------------------------------------- confirmations
    def confirm(self, *, survey_id: str, plan_date: str, respondent_id: str) -> dict:
        """Respondent confirms the start time shown on the *active* itinerary."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                req = conn.execute(
                    "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?"
                    " AND respondent_id=?",
                    (survey_id, plan_date, respondent_id)).fetchone()
                if req is None:
                    raise not_found("REQUEST_NOT_FOUND",
                                    "no request for this respondent/survey/day")
                active = self._active_itinerary(conn, survey_id, plan_date)
                if active is None:
                    raise conflict("NO_ACTIVE_ITINERARY",
                                   "there is no active itinerary to confirm")
                entry = conn.execute(
                    "SELECT * FROM sched_itinerary_entries WHERE itinerary_id=?"
                    " AND request_id=?", (active["id"], req["id"])).fetchone()
                if entry is None:
                    raise conflict(
                        "REQUEST_NOT_IN_ITINERARY",
                        "the active itinerary does not staff this request; nothing to confirm")
                if req["status"] == "confirmed":
                    # Idempotent re-confirmation of the same visible time.
                    return self.get_request(req["id"])  # type: ignore[return-value]
                ts = now_iso()
                conn.execute(
                    "UPDATE sched_requests SET status='confirmed', confirmed_start=?,"
                    " confirmed_itinerary_id=?, version=version+1, updated_at=?"
                    " WHERE id=?",
                    (entry["start_min"], active["id"], ts, req["id"]))
                self._audit(conn, respondent_id, "respondent",
                            "sched.request.confirm", "sched_request", req["id"],
                            f"start_min={entry['start_min']} itinerary={active['id']}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_request(req["id"])  # type: ignore[return-value]

    def cancel_confirmation(self, *, survey_id: str, plan_date: str,
                            respondent_id: str, reason: str | None = None) -> dict:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                req = conn.execute(
                    "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?"
                    " AND respondent_id=?",
                    (survey_id, plan_date, respondent_id)).fetchone()
                if req is None:
                    raise not_found("REQUEST_NOT_FOUND",
                                    "no request for this respondent/survey/day")
                if req["status"] != "confirmed":
                    return {"request_id": req["id"], "already_pending": True}
                ts = now_iso()
                conn.execute(
                    "UPDATE sched_requests SET status='pending', confirmed_start=NULL,"
                    " confirmed_itinerary_id=NULL, version=version+1, updated_at=?"
                    " WHERE id=?", (ts, req["id"]))
                # The request rejoining the pending pool invalidates the plan
                # that still shows its old confirmed slot.
                self._invalidate_active_locked(
                    conn, survey_id, plan_date,
                    f"request {req['id']} confirmation cancelled", respondent_id)
                self._audit(conn, respondent_id, "respondent",
                            "sched.request.confirm_cancel", "sched_request", req["id"],
                            reason or "")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_request(req["id"])  # type: ignore[return-value]

    def respondent_view(self, *, survey_id: str, plan_date: str,
                        respondent_id: str) -> dict:
        """What the respondent currently sees: active arrangement + status."""
        conn = self._connect()
        try:
            req = conn.execute(
                "SELECT * FROM sched_requests WHERE survey_id=? AND plan_date=?"
                " AND respondent_id=?",
                (survey_id, plan_date, respondent_id)).fetchone()
            if req is None:
                return {"survey_id": survey_id, "plan_date": plan_date,
                        "respondent_id": respondent_id, "request": None,
                        "active_itinerary_id": None, "arrangement": None}
            active = self._active_itinerary(conn, survey_id, plan_date)
            arrangement = None
            if active is not None:
                entry = conn.execute(
                    "SELECT * FROM sched_itinerary_entries WHERE itinerary_id=?"
                    " AND request_id=?", (active["id"], req["id"])).fetchone()
                if entry is not None:
                    arrangement = dict(entry)
            return {
                "survey_id": survey_id, "plan_date": plan_date,
                "respondent_id": respondent_id,
                "request": self._request_dict(req),
                "active_itinerary_id": active["id"] if active else None,
                "arrangement": arrangement,
            }
        finally:
            conn.close()

    # --------------------------------------------------------- staff replacement
    def replace_staff(self, itinerary_id: str, request_id: str, *,
                      interviewer_id: Optional[str] = None,
                      interpreter_id: Optional[str] = None,
                      actor_id: str | None = None) -> dict:
        """Replace attending staff on one entry, re-checking every hard rule."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                itin = conn.execute(
                    "SELECT * FROM sched_itineraries WHERE id=?",
                    (itinerary_id,)).fetchone()
                if itin is None:
                    raise not_found("ITINERARY_NOT_FOUND",
                                    f"itinerary {itinerary_id} not found")
                if itin["status"] == ITIN_INVALID:
                    raise conflict("ITINERARY_INVALID",
                                   "cannot edit an invalidated itinerary")
                entry = conn.execute(
                    "SELECT * FROM sched_itinerary_entries WHERE itinerary_id=?"
                    " AND request_id=?", (itinerary_id, request_id)).fetchone()
                if entry is None:
                    raise not_found("ENTRY_NOT_FOUND",
                                    "this request is not staffed in that itinerary")
                req = conn.execute(
                    "SELECT * FROM sched_requests WHERE id=?", (request_id,)).fetchone()
                if req is None:
                    raise not_found("REQUEST_NOT_FOUND", f"request {request_id} not found")
                new_iv = interviewer_id or entry["interviewer_id"]
                new_ip = interpreter_id if interpreter_id is not None else entry["interpreter_id"]
                shifts = {s["person_id"]: s for s in conn.execute(
                    "SELECT * FROM sched_shifts WHERE survey_id=? AND plan_date=?",
                    (itin["survey_id"], itin["plan_date"])).fetchall()}
                travel_rows = conn.execute(
                    "SELECT * FROM sched_travel WHERE survey_id=? AND plan_date=?",
                    (itin["survey_id"], itin["plan_date"])).fetchall()
                legs = {(t["from_area"], t["to_area"]): t["travel_min"]
                        for t in travel_rows}

                def trip(a: str, b: str) -> Optional[int]:
                    return 0 if a == b else legs.get((a, b))

                def validate_person(person_id: str, needed_role: str) -> None:
                    s = shifts.get(person_id)
                    if s is None:
                        raise ServiceError(
                            400, "NO_SHIFT",
                            f"person {person_id} has no shift that survey/day",
                            details={"person_id": person_id})
                    if s["role"] != needed_role:
                        raise ServiceError(
                            400, "ROLE_MISMATCH",
                            f"person {person_id} is an {s['role']}, needed {needed_role}")
                    if needed_role == ROLE_INTERPRETER:
                        langs = json.loads(s["languages_json"])
                        if req["interpreter_required"] and req["language"] not in langs:
                            raise ServiceError(
                                400, "LANGUAGE_UNSUPPORTED",
                                f"interpreter {person_id} does not serve {req['language']}",
                                details={"person_id": person_id,
                                         "served_languages": langs,
                                         "needed": req["language"]})
                    start, end = entry["start_min"], entry["end_min"]
                    out = trip(s["start_area"], req["area"])
                    back = trip(req["area"], s["end_area"])
                    if out is None or back is None:
                        raise ServiceError(
                            409, "TRAVEL_DIRECTION_MISSING",
                            f"no registered travel direction for person {person_id}",
                            details={"person_id": person_id,
                                     "out": [s["start_area"], req["area"]],
                                     "back": [req["area"], s["end_area"]]})
                    if start < s["shift_from"] + out or end > s["shift_to"] \
                            or end + back > s["shift_to"]:
                        raise conflict(
                            "SHIFT_CANNOT_COVER",
                            f"person {person_id}'s shift cannot cover this interview"
                            " including both travel legs",
                            person_id=person_id)
                    # No overlap with this person's other entries in the plan.
                    for other in conn.execute(
                            "SELECT * FROM sched_itinerary_entries WHERE itinerary_id=?"
                            " AND request_id<>?", (itinerary_id, request_id)).fetchall():
                        if other["interviewer_id"] != person_id \
                                and other["interpreter_id"] != person_id:
                            continue
                        if start < other["end_min"] and other["start_min"] < end:
                            raise conflict(
                                "PERSON_ALREADY_BOOKED",
                                f"person {person_id} already attends another interview then",
                                person_id=person_id,
                                conflicting_request_id=other["request_id"])

                validate_person(new_iv, ROLE_INTERVIEWER)
                if req["interpreter_required"]:
                    if not new_ip:
                        raise ServiceError(400, "INTERPRETER_REQUIRED",
                                           "this request requires an interpreter")
                    validate_person(new_ip, ROLE_INTERPRETER)
                elif new_ip is not None:
                    validate_person(new_ip, ROLE_INTERPRETER)
                if new_ip is not None and new_ip == new_iv:
                    raise ServiceError(400, "SAME_PERSON_TWO_ROLES",
                                       "interviewer and interpreter must be different people")

                conn.execute(
                    "UPDATE sched_itinerary_entries SET interviewer_id=?,"
                    " interpreter_id=? WHERE itinerary_id=? AND request_id=?",
                    (new_iv, new_ip, itinerary_id, request_id))
                # Rebuild the stored plan JSON so reads never diverge from rows.
                rebuilt = self._rebuild_plan_json_locked(conn, itin)
                conn.execute(
                    "UPDATE sched_itineraries SET plan_json=? WHERE id=?",
                    (json.dumps(rebuilt, ensure_ascii=False), itinerary_id))
                self._audit(conn, actor_id, "scheduler", "sched.itinerary.replace_staff",
                            "sched_itinerary", itinerary_id,
                            f"request={request_id} iv={new_iv} ip={new_ip}")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return self.get_itinerary(itinerary_id)  # type: ignore[return-value]

    def _rebuild_plan_json_locked(self, conn: sqlite3.Connection,
                                  itin: sqlite3.Row) -> dict:
        entries = conn.execute(
            "SELECT * FROM sched_itinerary_entries WHERE itinerary_id=? ORDER BY seq",
            (itin["id"],)).fetchall()
        assignments = []
        person_events: dict[str, list[dict]] = {}
        for e in entries:
            r = conn.execute("SELECT * FROM sched_requests WHERE id=?",
                             (e["request_id"],)).fetchone()
            assignments.append({
                "request_id": r["id"], "respondent_id": r["respondent_id"],
                "area": r["area"], "start_min": e["start_min"],
                "end_min": e["end_min"], "duration_min": r["duration_min"],
                "interpreter_required": bool(r["interpreter_required"]),
                "language": r["language"],
                "confirmed": r["status"] == "confirmed",
                "interviewer_id": e["interviewer_id"],
                "interpreter_id": e["interpreter_id"],
            })
            person_events.setdefault(e["interviewer_id"], []).append(
                {"request_id": r["id"], "start_min": e["start_min"],
                 "end_min": e["end_min"]})
            if e["interpreter_id"]:
                person_events.setdefault(e["interpreter_id"], []).append(
                    {"request_id": r["id"], "start_min": e["start_min"],
                     "end_min": e["end_min"]})
        old = json.loads(itin["plan_json"])
        person_itineraries = [
            {"person_id": pid,
             "order": [{"seq": i, **ev} for i, ev in
                       sorted(enumerate(events), key=lambda kv: kv[1]["start_min"])]}
            for pid, events in sorted(person_events.items())]
        return {**old, "assignments": assignments,
                "person_itineraries": person_itineraries}

    # ------------------------------------------------------------ coordination
    def coordination_view(self, *, survey_id: str, plan_date: str) -> dict:
        """What still needs coordination after leave/shift changes.

        Confirmed appointments remain queryable even when their itinerary is
        invalid; understaffed confirmed ones are listed with the locked time
        and the roles no shift can currently cover.
        """
        conn = self._connect()
        try:
            requests, shifts, travel = self._load_inputs(conn, survey_id, plan_date)
            active = self._active_itinerary(conn, survey_id, plan_date)
            staffed: set[str] = set()
            if active is not None:
                staffed = {e["request_id"] for e in conn.execute(
                    "SELECT request_id FROM sched_itinerary_entries WHERE itinerary_id=?",
                    (active["id"],)).fetchall()}
            confirmed_only = plan_confirmed_only(
                requests, shifts, travel, node_limit=self._node_limit)
            understaffed = []
            unscheduled = []
            for r in requests:
                if r.confirmed and r.id not in staffed:
                    understaffed.append(
                        self._unstaffed_view(conn, r.id, confirmed_only))
                elif not r.confirmed and r.id not in staffed:
                    unscheduled.append(self._unscheduled_view(conn, r.id))
            return {
                "survey_id": survey_id, "plan_date": plan_date,
                "active_itinerary_id": active["id"] if active else None,
                "active": active is not None,
                "understaffed_confirmed": understaffed,
                "unscheduled_pending": unscheduled,
            }
        finally:
            conn.close()

    def confirmed_appointments(self, *, survey_id: str,
                               plan_date: str | None = None) -> list[dict]:
        """All confirmed appointments, including ones on invalid itineraries."""
        conn = self._connect()
        try:
            sql = ["SELECT * FROM sched_requests WHERE status='confirmed'"]
            params: list[Any] = []
            if survey_id is not None:
                sql.append("AND survey_id=?")
                params.append(survey_id)
            if plan_date is not None:
                sql.append("AND plan_date=?")
                params.append(plan_date)
            sql.append("ORDER BY confirmed_start, id")
            out = []
            for r in conn.execute("\n".join(sql), params).fetchall():
                d = self._request_dict(r)
                itin = None
                if r["confirmed_itinerary_id"]:
                    row = conn.execute(
                        "SELECT id, status FROM sched_itineraries WHERE id=?",
                        (r["confirmed_itinerary_id"],)).fetchone()
                    itin = dict(row) if row else None
                d["confirmed_on_itinerary"] = itin
                out.append(d)
            return out
        finally:
            conn.close()
