"""HTTP service for resumable attachment uploads and role-scoped access.

Run:
    python -m service.server --data-dir ./data --host 127.0.0.1 --port 8080

Authentication: ``Authorization: Bearer <actor-token>``.  The configured
admin token (``SURVEY_ADMIN_TOKEN``, default ``admin-dev-token``) acts as the
``admin`` role for bootstrapping actors/surveys.

The server is deliberately standard-library only so the demo is rerunnable
offline.  Every download route re-evaluates the current authorization and
preservation state; stable URLs from old public indexes therefore stop working
the moment an attachment is withdrawn, corrected away from public, or purged.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from .ballot import BallotStore
from .channel import ChannelClient
from .errors import ServiceError, forbidden, gone, not_found, unauthorized
from .finance import FinanceStore
from .scheduling import SchedulingStore
from .store import Store, now_iso

MAX_BODY_BYTES = 32 * 1024 * 1024  # demo files are tiny; keep a sane ceiling


class SurveyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, store: Store, admin_token: str,
                 finance: FinanceStore | None = None, ballot: BallotStore | None = None,
                 scheduling: SchedulingStore | None = None):
        super().__init__(server_address, handler_class)
        self.store = store
        self.admin_token = admin_token
        if finance is None:
            channel_url = os.environ.get("SURVEY_CHANNEL_URL", "http://127.0.0.1:18091")
            finance = FinanceStore(store.db_path, ChannelClient(channel_url))
        self.finance = finance
        self.ballot = ballot or BallotStore(store.db_path)
        self.scheduling = scheduling or SchedulingStore(store.db_path)


class Handler(BaseHTTPRequestHandler):
    server: SurveyHTTPServer

    # Quiet-ish logging: go to stderr (the demo redirects it to server.log).
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write(f"[server {self.log_date_time_string()}] {fmt % args}\n")

    # ------------------------------------------------------------- primitives
    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _send_bytes(self, status: int, data: bytes, content_type: str = "application/octet-stream",
                    *, filename: str | None = None, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition",
                             f"attachment; filename=\"{filename}\"; filename*=UTF-8''{quote(filename)}")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _error(self, err: ServiceError) -> None:
        self._send_json(err.status, {"error": err.to_dict()})

    def _bearer_token(self) -> str | None:
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            return header[7:].strip()
        query = parse_qs(urlparse(self.path).query)
        if "access_token" in query:
            return query["access_token"][0]
        return None

    def _actor(self, required_role: str | None = None) -> dict:
        token = self._bearer_token()
        if token and secrets.compare_digest(token, self.server.admin_token):
            actor = {"id": "admin", "role": "admin", "display_name": "bootstrap-admin"}
        else:
            actor = self.server.store.actor_by_token(token) if token else None
            if actor is None:
                raise unauthorized()
        if required_role is not None and actor["role"] != required_role:
            raise forbidden(
                "ROLE_REQUIRED",
                f"this endpoint requires role {required_role!r}, caller has {actor['role']!r}",
                required_role=required_role, actual_role=actor["role"],
            )
        return actor

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length < 0:
            raise ServiceError(400, "BAD_CONTENT_LENGTH", "invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise ServiceError(413, "PAYLOAD_TOO_LARGE",
                               f"body exceeds {MAX_BODY_BYTES} bytes")
        return self.rfile.read(length) if length else b""

    def _json_body(self) -> dict:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError(400, "BAD_JSON", f"request body is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ServiceError(400, "BAD_JSON", "JSON body must be an object")
        return data

    def _path(self) -> str:
        return urlparse(self.path).path

    # --------------------------------------------------------------- routing
    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        path = self._path()
        try:
            handled = self._route(method, path)
            if not handled:
                raise not_found("ROUTE_NOT_FOUND", f"{method} {path} is not an endpoint")
        except ServiceError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001 - never leak a traceback to clients
            traceback.print_exc()
            try:
                self._send_json(500, {"error": {"code": "INTERNAL_ERROR", "message": str(exc)}})
            except Exception:
                pass

    def _route(self, method: str, path: str) -> bool:
        # Exact / parameterized routes.  Each tuple: (method, regex, handler).
        routes = [
            ("GET", r"^/health$", self.h_health),

            ("POST", r"^/admin/actors$", self.h_admin_create_actor),
            ("POST", r"^/admin/surveys$", self.h_admin_create_survey),
            ("POST", r"^/admin/surveys/(?P<sid>[^/]+)/seal$", self.h_admin_seal),

            ("POST", r"^/agent/uploads$", self.h_agent_init),
            ("GET", r"^/agent/uploads/(?P<aid>[^/]+)$", self.h_agent_status),
            ("PUT", r"^/agent/uploads/(?P<aid>[^/]+)/chunks/(?P<seq>\d+)$", self.h_agent_put_chunk),
            ("GET", r"^/agent/uploads/(?P<aid>[^/]+)/chunks/(?P<seq>\d+)$", self.h_agent_get_chunk),
            ("POST", r"^/agent/uploads/(?P<aid>[^/]+)/complete$", self.h_agent_complete),

            ("GET", r"^/respondent/attachments$", self.h_resp_list),
            ("GET", r"^/respondent/attachments/(?P<aid>[^/]+)$", self.h_resp_get),
            ("POST", r"^/respondent/attachments/(?P<aid>[^/]+)/authorization$", self.h_resp_authorize),
            ("POST", r"^/respondent/attachments/(?P<aid>[^/]+)/withdraw$", self.h_resp_withdraw),

            ("POST", r"^/arb/disputes$", self.h_arb_create_dispute),
            ("POST", r"^/arb/preservations$", self.h_arb_create_preservation),
            ("GET", r"^/arb/preservations$", self.h_arb_list_preservations),
            ("POST", r"^/arb/preservations/(?P<pid>[^/]+)/end$", self.h_arb_end_preservation),
            ("GET", r"^/arb/attachments/(?P<aid>[^/]+)/original$", self.h_arb_original),

            ("GET", r"^/public/index$", self.h_public_index),
            ("GET", r"^/public/attachments/(?P<aid>[^/]+)/download$", self.h_public_download),
            ("GET", r"^/public/attachments/(?P<aid>[^/]+)$", self.h_public_meta),

            # ------------------------------------------------------- finance (role)
            ("PUT", r"^/finance/surveys/(?P<sid>[^/]+)/quotas$", self.h_fin_set_quotas),
            ("GET", r"^/finance/surveys/(?P<sid>[^/]+)/quotas$", self.h_fin_quotas),
            ("GET", r"^/finance/surveys/(?P<sid>[^/]+)/balances$", self.h_fin_balances),
            ("POST", r"^/finance/subsidies$", self.h_fin_register_subsidy),
            ("GET", r"^/finance/subsidies$", self.h_fin_list_subsidies),
            ("GET", r"^/finance/subsidies/(?P<subid>[^/]+)$", self.h_fin_get_subsidy),
            ("POST", r"^/finance/subsidies/(?P<subid>[^/]+)/corrections$",
             self.h_fin_correct_subsidy),
            ("POST", r"^/finance/batches$", self.h_fin_submit_batch),
            ("GET", r"^/finance/batches$", self.h_fin_list_batches),
            ("GET", r"^/finance/batches/(?P<bid>[^/]+)$", self.h_fin_get_batch),
            ("GET", r"^/finance/payments$", self.h_fin_list_payments),
            ("GET", r"^/finance/payments/(?P<pno>[^/]+)$", self.h_fin_get_payment),
            ("POST", r"^/finance/payments/(?P<pno>[^/]+)/reconcile$", self.h_fin_reconcile),
            ("POST", r"^/finance/reconcile-all$", self.h_fin_reconcile_all),
            ("GET", r"^/finance/audit$", self.h_fin_audit),

            # ------------------------------------------------------- ballot review
            ("POST", r"^/admin/surveys/(?P<sid>[^/]+)/ballot-questions$",
             self.h_ballot_create_question),
            ("GET", r"^/admin/surveys/(?P<sid>[^/]+)/ballot-questions$",
             self.h_ballot_list_questions),
            ("GET", r"^/admin/surveys/(?P<sid>[^/]+)/ballot-questions/(?P<qid>[^/]+)$",
             self.h_ballot_get_question),
            ("POST", r"^/admin/surveys/(?P<sid>[^/]+)/ballot-questions/(?P<qid>[^/]+)/publications$",
             self.h_ballot_request_publication),
            ("GET", r"^/admin/ballot-publications$", self.h_ballot_admin_list),
            ("GET", r"^/admin/ballot-publications/(?P<pid>[^/]+)$",
             self.h_ballot_admin_get),
            ("POST", r"^/respondent/surveys/(?P<sid>[^/]+)/ballot-questions/(?P<qid>[^/]+)/answer$",
             self.h_ballot_submit),
            ("DELETE", r"^/respondent/surveys/(?P<sid>[^/]+)/ballot-questions/(?P<qid>[^/]+)/answer$",
             self.h_ballot_withdraw),
            ("GET", r"^/respondent/surveys/(?P<sid>[^/]+)/ballot-questions/(?P<qid>[^/]+)/answer$",
             self.h_ballot_my_answer),
            ("GET", r"^/respondent/surveys/(?P<sid>[^/]+)/ballot-questions/(?P<qid>[^/]+)/submissions$",
             self.h_ballot_my_submissions),
            ("GET", r"^/staff/ballot-publications$", self.h_ballot_staff_list),
            ("GET", r"^/staff/ballot-publications/(?P<pid>[^/]+)$",
             self.h_ballot_staff_get),

            # ------------------------------------------------------- scheduling
            ("POST", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/requests$",
             self.h_sched_register_request),
            ("GET", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/requests$",
             self.h_sched_list_requests),
            ("GET", r"^/scheduler/requests/(?P<rid>[^/]+)$", self.h_sched_get_request),
            ("PUT", r"^/scheduler/requests/(?P<rid>[^/]+)$", self.h_sched_update_request),
            ("POST", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/shifts$",
             self.h_sched_register_shift),
            ("GET", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/shifts$",
             self.h_sched_list_shifts),
            ("GET", r"^/scheduler/shifts/(?P<shid>[^/]+)$", self.h_sched_get_shift),
            ("PUT", r"^/scheduler/shifts/(?P<shid>[^/]+)$", self.h_sched_update_shift),
            ("PUT", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/travel$",
             self.h_sched_upsert_travel),
            ("GET", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/travel$",
             self.h_sched_list_travel),
            ("POST", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/itineraries/generate$",
             self.h_sched_generate),
            ("GET", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/itineraries$",
             self.h_sched_list_itineraries),
            ("GET", r"^/scheduler/itineraries/(?P<iid>[^/]+)$", self.h_sched_get_itinerary),
            ("POST", r"^/scheduler/itineraries/(?P<iid>[^/]+)/activate$",
             self.h_sched_activate),
            ("POST", r"^/scheduler/itineraries/(?P<iid>[^/]+)/entries/(?P<rid>[^/]+)/replace-staff$",
             self.h_sched_replace_staff),
            ("GET", r"^/scheduler/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/coordination$",
             self.h_sched_coordination),
            ("GET", r"^/scheduler/surveys/(?P<sid>[^/]+)/confirmed-appointments$",
             self.h_sched_confirmed),
            ("GET", r"^/respondent/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/arrangement$",
             self.h_resp_sched_view),
            ("POST", r"^/respondent/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/confirm$",
             self.h_resp_sched_confirm),
            ("POST", r"^/respondent/surveys/(?P<sid>[^/]+)/days/(?P<d>\d{4}-\d{2}-\d{2})/cancel-confirmation$",
             self.h_resp_sched_cancel),
        ]
        import re
        for route_method, pattern, handler in routes:
            if route_method != method:
                continue
            match = re.match(pattern, path)
            if match:
                handler(**match.groupdict())
                return True
        return False

    # ---------------------------------------------------------------- health
    def h_health(self) -> None:
        self._send_json(200, {"ok": True, "service": "survey-attachment-service",
                              "time": now_iso(), "data_dir": str(self.server.store.root)})

    # ------------------------------------------------------------------ admin
    def h_admin_create_actor(self) -> None:
        self._actor("admin")
        body = self._json_body()
        role = body.get("role")
        display_name = body.get("display_name") or role
        if not role:
            raise ServiceError(400, "BAD_REQUEST", "role is required")
        actor = self.server.store.create_actor(
            role, display_name, actor_id=body.get("id"), token=body.get("token"))
        self._send_json(201, actor)

    def h_admin_create_survey(self) -> None:
        self._actor("admin")
        body = self._json_body()
        title = body.get("title")
        if not title:
            raise ServiceError(400, "BAD_REQUEST", "title is required")
        survey = self.server.store.create_survey(title, survey_id=body.get("id"))
        self._send_json(201, survey)

    def h_admin_seal(self, sid: str) -> None:
        self._actor("admin")
        survey = self.server.store.seal_survey(sid)
        self._send_json(200, survey)

    # ------------------------------------------------------------------ agent
    def h_agent_init(self) -> None:
        actor = self._actor("agent")
        b = self._json_body()
        try:
            status = self.server.store.init_upload(
                survey_id=b["survey_id"], agent_id=actor["id"],
                respondent_id=b["respondent_id"], filename=b["filename"],
                size=int(b["size"]), sha256=b["sha256"], chunk_size=int(b.get("chunk_size", 64 * 1024)))
        except (KeyError, TypeError, ValueError) as exc:
            raise ServiceError(400, "BAD_REQUEST", f"invalid upload initiation: {exc}") from exc
        self._send_json(201, status)

    def _owned_upload(self, aid: str, actor: dict) -> dict:
        att = self.server.store.upload_status(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        if att["agent_id"] != actor["id"]:
            raise forbidden("NOT_YOUR_UPLOAD", "the collecting agent may only access its own uploads")
        return att

    def h_agent_status(self, aid: str) -> None:
        actor = self._actor("agent")
        self._send_json(200, self._owned_upload(aid, actor))

    def h_agent_put_chunk(self, aid: str, seq: str) -> None:
        actor = self._actor("agent")
        self._owned_upload(aid, actor)
        data = self._read_body()
        chunk_sha = self.headers.get("X-Chunk-Sha256")
        result = self.server.store.put_chunk(aid, int(seq), data, chunk_sha)
        self._send_json(200, result)

    def h_agent_get_chunk(self, aid: str, seq: str) -> None:
        actor = self._actor("agent")
        att = self._owned_upload(aid, actor)
        row = self.server.store.get_chunk_row(aid, int(seq))
        if row is None:
            raise not_found("CHUNK_NOT_FOUND", f"chunk {seq} of {aid} was not received")
        if att["withdrawn_at"] is not None and not self.server.store.withdrawal_resume_allowed(att):
            raise ServiceError(410, "ATTACHMENT_WITHDRAWN",
                                "withdrawn content is not available through the upload interface")
        data = self.server.store.read_chunk_bytes(row)
        self._send_bytes(200, data, "application/octet-stream",
                         extra_headers={"X-Chunk-Sha256": row["sha256"] or ""})

    def h_agent_complete(self, aid: str) -> None:
        actor = self._actor("agent")
        self._owned_upload(aid, actor)
        att = self.server.store.complete_upload(aid)
        self._send_json(200, att)

    # -------------------------------------------------------------- respondent
    def h_resp_list(self) -> None:
        actor = self._actor("respondent")
        items = self.server.store.list_attachments(respondent_id=actor["id"])
        self._send_json(200, {"attachments": items, "count": len(items)})

    def h_resp_get(self, aid: str) -> None:
        actor = self._actor("respondent")
        att = self.server.store.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        if att["respondent_id"] != actor["id"]:
            raise forbidden("NOT_YOUR_ATTACHMENT", "respondent may only inspect their own attachments")
        att["authorization_events"] = self.server.store.authorization_events(aid)
        self._send_json(200, att)

    def h_resp_authorize(self, aid: str) -> None:
        actor = self._actor("respondent")
        b = self._json_body()
        scope = b.get("scope")
        if scope not in ("public", "restricted"):
            raise ServiceError(400, "BAD_SCOPE", "scope must be 'public' or 'restricted'")
        result = self.server.store.set_authorization(aid, actor["id"], scope, b.get("note"))
        self._send_json(200, result)

    def h_resp_withdraw(self, aid: str) -> None:
        actor = self._actor("respondent")
        b = self._json_body()
        att = self.server.store.withdraw(aid, actor["id"], b.get("reason"))
        self._send_json(200, att)

    # -------------------------------------------------------------- arbitrator
    def h_arb_create_dispute(self) -> None:
        actor = self._actor("arbitrator")
        b = self._json_body()
        try:
            dispute = self.server.store.create_dispute(
                survey_id=b["survey_id"], title=b["title"],
                target_attachment_id=b["target_attachment_id"], arbitrator_id=actor["id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(201, dispute)

    def h_arb_create_preservation(self) -> None:
        actor = self._actor("arbitrator")
        b = self._json_body()
        try:
            pres = self.server.store.create_preservation(
                attachment_id=b["attachment_id"], dispute_id=b["dispute_id"],
                arbitrator_id=actor["id"], reason=b.get("reason"))
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(201, pres)

    def h_arb_list_preservations(self) -> None:
        self._actor("arbitrator")
        status = parse_qs(urlparse(self.path).query).get("status", [None])[0]
        self._send_json(200, {"preservations": self.server.store.list_preservations(status=status)})

    def h_arb_end_preservation(self, pid: str) -> None:
        actor = self._actor("arbitrator")
        b = self._json_body() if self.headers.get("Content-Length") else {}
        pres = self.server.store.end_preservation(pid, actor["id"], b.get("reason"))
        self._send_json(200, pres)

    def h_arb_original(self, aid: str) -> None:
        self._actor("arbitrator")
        att = self.server.store.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        pres = self.server.store.active_preservation(aid)
        if pres is None:
            raise forbidden("PRESERVATION_REQUIRED",
                            "original evidence is only available to arbitrators under an active preservation")
        rel = att.get("storage_path") or self.server.store.rel_attachment_path(aid)
        path = self.server.store.root / rel
        if att.get("status") != "accepted" or not path.exists():
            raise not_found("EVIDENCE_NOT_AVAILABLE",
                            "the preserved original is not complete or has been purged")
        data = path.read_bytes()
        self._send_bytes(
            200, data,
            content_type="application/octet-stream",
            filename=att["filename"],
            extra_headers={"X-Preservation-Id": pres["id"],
                           "X-Dispute-Id": pres["dispute_id"],
                           "X-Content-Sha256": att.get("sha256") or ""},
        )

    # ----------------------------------------------------------------- public
    def h_public_index(self) -> None:
        self._actor("staff")
        index = self.server.store.public_index()
        self._send_json(200, {"index": index, "count": len(index), "generated_at": now_iso()})

    def _public_attachment_or_deny(self, aid: str) -> tuple[dict, dict | None]:
        att = self.server.store.get_attachment(aid)
        if att is None:
            raise not_found("ATTACHMENT_NOT_FOUND", f"attachment {aid} not found")
        entry = self.server.store.get_public_entry(aid)
        if not Store.publicly_available(att, entry):
            # Known attachment that used to be public: explicit gone so old
            # index URLs are demonstrably dead.
            raise gone(
                "PUBLIC_ACCESS_REVOKED",
                "attachment is no longer authorized and published; old index URLs do not grant access",
                attachment_id=aid,
                state={"status": att.get("status"), "auth_scope": att.get("auth_scope"),
                       "public_indexed": bool(att.get("public_indexed")),
                       "withdrawn_at": att.get("withdrawn_at"),
                       "purged_at": att.get("purged_at")},
            )
        return att, entry  # type: ignore[return-value]

    def h_public_meta(self, aid: str) -> None:
        self._actor("staff")
        att, entry = self._public_attachment_or_deny(aid)
        self._send_json(200, {
            "attachment_id": att["id"], "filename": att["filename"],
            "sha256": att["sha256"], "size": att["byte_size"],
            "download_url": entry["download_path"], "published_at": entry["published_at"],
        })

    def h_public_download(self, aid: str) -> None:
        self._actor("staff")
        att, entry = self._public_attachment_or_deny(aid)
        path = self.server.store.root / att["storage_path"]
        if not path.exists():
            raise not_found("FILE_MISSING", "published attachment bytes are missing")
        data = path.read_bytes()
        self._send_bytes(200, data, content_type="application/octet-stream",
                         filename=att["filename"],
                         extra_headers={"X-Content-Sha256": att.get("sha256") or entry["sha256"]})

    # ---------------------------------------------------------------- finance
    def h_fin_set_quotas(self, sid: str) -> None:
        actor = self._actor("finance")
        b = self._json_body()
        subjects = b.get("subjects")
        if not isinstance(subjects, list):
            raise ServiceError(400, "BAD_REQUEST",
                               "body must contain a 'subjects' list of "
                               "{subject_code, subject_name, quota_cents}")
        result = self.server.finance.set_quotas(
            sid, subjects, actor_id=actor["id"], note=b.get("note"))
        self._send_json(200, result)

    def h_fin_quotas(self, sid: str) -> None:
        self._actor("finance")
        self._send_json(200, {"survey_id": sid, "quotas": self.server.finance.balances(sid)})

    def h_fin_balances(self, sid: str) -> None:
        self._actor("finance")
        self._send_json(200, {"survey_id": sid, "balances": self.server.finance.balances(sid)})

    def h_fin_register_subsidy(self) -> None:
        actor = self._actor("finance")
        b = self._json_body()
        try:
            detail = self.server.finance.register_subsidy(
                survey_id=b["survey_id"], interview_no=b["interview_no"],
                respondent_id=b["respondent_id"],
                approved_total_cents=b["approved_total_cents"],
                subject_code=b["subject_code"], actor_id=actor["id"], note=b.get("note"))
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(201, detail)

    def h_fin_list_subsidies(self) -> None:
        self._actor("finance")
        qs = parse_qs(urlparse(self.path).query)
        survey_id = qs.get("survey_id", [None])[0]
        items = self.server.finance.list_subsidies(survey_id)
        self._send_json(200, {"subsidies": items, "count": len(items)})

    def h_fin_get_subsidy(self, subid: str) -> None:
        self._actor("finance")
        self._send_json(200, self.server.finance.get_subsidy_detail(subid))

    def h_fin_correct_subsidy(self, subid: str) -> None:
        actor = self._actor("finance")
        b = self._json_body()
        try:
            detail = self.server.finance.correct_subsidy(
                subid, approved_total_cents=b["approved_total_cents"],
                subject_code=b["subject_code"], actor_id=actor["id"], note=b.get("note"))
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(200, detail)

    def h_fin_submit_batch(self) -> None:
        actor = self._actor("finance")
        b = self._json_body()
        try:
            result = self.server.finance.submit_batch(
                batch_id=b.get("batch_id"), survey_id=b["survey_id"],
                items=b["items"], actor_id=actor["id"], note=b.get("note"))
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(200, result)

    def h_fin_list_batches(self) -> None:
        self._actor("finance")
        qs = parse_qs(urlparse(self.path).query)
        survey_id = qs.get("survey_id", [None])[0]
        items = self.server.finance.list_batches(survey_id)
        self._send_json(200, {"batches": items, "count": len(items)})

    def h_fin_get_batch(self, bid: str) -> None:
        self._actor("finance")
        self._send_json(200, self.server.finance.get_batch(bid))

    def h_fin_list_payments(self) -> None:
        self._actor("finance")
        qs = parse_qs(urlparse(self.path).query)
        items = self.server.finance.list_payments(
            survey_id=qs.get("survey_id", [None])[0],
            state=qs.get("state", [None])[0],
            subsidy_id=qs.get("subsidy_id", [None])[0])
        self._send_json(200, {"payments": items, "count": len(items)})

    def h_fin_get_payment(self, pno: str) -> None:
        self._actor("finance")
        payment = self.server.finance.get_payment(pno)
        if payment is None:
            raise not_found("PAYMENT_NOT_FOUND", f"payment {pno} not found")
        self._send_json(200, payment)

    def h_fin_reconcile(self, pno: str) -> None:
        actor = self._actor("finance")
        self._send_json(200, self.server.finance.reconcile_payment(pno, actor_id=actor["id"]))

    def h_fin_reconcile_all(self) -> None:
        actor = self._actor("finance")
        self._send_json(200, self.server.finance.reconcile_all(actor_id=actor["id"]))

    def h_fin_audit(self) -> None:
        self._actor("finance")
        qs = parse_qs(urlparse(self.path).query)
        limit = int(qs.get("limit", ["100"])[0])
        self._send_json(200, {"audit": self.server.finance.finance_audit_tail(min(limit, 500))})


    # ------------------------------------------------------------------ ballot
    def h_ballot_create_question(self, sid: str) -> None:
        actor = self._actor("admin")
        b = self._json_body()
        try:
            question = self.server.ballot.create_question(
                survey_id=sid, question_id=b["question_id"],
                question_text=b["question_text"], respondent_ids=b["respondent_ids"],
                actor_id=actor["id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(201, question)

    def h_ballot_list_questions(self, sid: str) -> None:
        self._actor("admin")
        questions = self.server.ballot.list_questions(sid)
        self._send_json(200, {"questions": questions, "count": len(questions)})

    def h_ballot_get_question(self, sid: str, qid: str) -> None:
        self._actor("admin")
        question = self.server.ballot.get_question(sid, qid)
        if question is None:
            raise not_found("QUESTION_NOT_FOUND", f"question {qid} of survey {sid} not found")
        self._send_json(200, question)

    def h_ballot_request_publication(self, sid: str, qid: str) -> None:
        actor = self._actor("admin")
        b = self._json_body()
        try:
            result = self.server.ballot.request_publication(
                survey_id=sid, question_id=qid, publication_id=b["publication_id"],
                member_ids=b["members"], actor_id=actor["id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        status = 200 if result.get("replayed") else 201
        self._send_json(status, result)

    def h_ballot_admin_list(self) -> None:
        self._actor("admin")
        qs = parse_qs(urlparse(self.path).query)
        publications = self.server.ballot.list_publications(
            survey_id=qs.get("survey_id", [None])[0],
            question_id=qs.get("question_id", [None])[0])
        self._send_json(200, {"publications": publications, "count": len(publications)})

    def h_ballot_admin_get(self, pid: str) -> None:
        self._actor("admin")
        publication = self.server.ballot.get_publication(pid)
        if publication is None:
            raise not_found("PUBLICATION_NOT_FOUND", f"publication {pid} not found")
        self._send_json(200, publication)

    def h_ballot_submit(self, sid: str, qid: str) -> None:
        actor = self._actor("respondent")
        b = self._json_body()
        try:
            result = self.server.ballot.submit_answer(
                survey_id=sid, question_id=qid, respondent_id=actor["id"],
                answer=b["answer"], submission_id=b["submission_id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(200 if result.get("replayed") else 201, result)

    def h_ballot_withdraw(self, sid: str, qid: str) -> None:
        actor = self._actor("respondent")
        b = self._json_body() if int(self.headers.get("Content-Length") or 0) else {}
        result = self.server.ballot.withdraw_answer(
            survey_id=sid, question_id=qid, respondent_id=actor["id"],
            reason=b.get("reason"))
        self._send_json(200, result)

    def h_ballot_my_answer(self, sid: str, qid: str) -> None:
        actor = self._actor("respondent")
        result = self.server.ballot.my_answer(
            survey_id=sid, question_id=qid, respondent_id=actor["id"])
        if result is None:
            self._send_json(200, {"survey_id": sid, "question_id": qid,
                                  "respondent_id": actor["id"], "current": None})
        else:
            self._send_json(200, {"survey_id": sid, "question_id": qid,
                                  "respondent_id": actor["id"], "current": result})

    def h_ballot_my_submissions(self, sid: str, qid: str) -> None:
        actor = self._actor("respondent")
        submissions = self.server.ballot.my_submissions(
            survey_id=sid, question_id=qid, respondent_id=actor["id"])
        self._send_json(200, {"submissions": submissions, "count": len(submissions)})

    @staticmethod
    def _public_view(publication: dict) -> dict:
        """Strip anything beyond publication id, version ids and the count."""
        return {
            "publication_id": publication["publication_id"],
            "survey_id": publication["survey_id"],
            "question_id": publication["question_id"],
            "yes_count": publication["yes_count"],
            "no_count": publication["no_count"],
            "member_count": publication["member_count"],
            "created_at": publication["created_at"],
            "members": [
                {"seq": m["seq"], "version_id": m["version_id"]}
                for m in publication["members"]
            ],
        }

    def h_ballot_staff_list(self) -> None:
        self._actor("staff")
        qs = parse_qs(urlparse(self.path).query)
        publications = self.server.ballot.list_publications(
            survey_id=qs.get("survey_id", [None])[0],
            question_id=qs.get("question_id", [None])[0])
        view = [self._public_view(p) for p in publications]
        self._send_json(200, {"publications": view, "count": len(view)})

    def h_ballot_staff_get(self, pid: str) -> None:
        self._actor("staff")
        publication = self.server.ballot.get_publication(pid)
        if publication is None:
            raise not_found("PUBLICATION_NOT_FOUND", f"publication {pid} not found")
        self._send_json(200, self._public_view(publication))

    # --------------------------------------------------------------- scheduling
    def h_sched_register_request(self, sid: str, d: str) -> None:
        actor = self._actor("scheduler")
        b = self._json_body()
        try:
            result = self.server.scheduling.register_request(
                survey_id=sid, plan_date=d, respondent_id=b["respondent_id"],
                area=b["area"], avail_from=int(b["avail_from"]),
                avail_to=int(b["avail_to"]), duration_min=int(b["duration_min"]),
                interpreter_required=bool(b.get("interpreter_required", False)),
                language=b.get("language"), actor_id=actor["id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(201, result)

    def h_sched_list_requests(self, sid: str, d: str) -> None:
        self._actor("scheduler")
        items = self.server.scheduling.list_requests(survey_id=sid, plan_date=d)
        self._send_json(200, {"requests": items, "count": len(items)})

    def h_sched_get_request(self, rid: str) -> None:
        self._actor("scheduler")
        req = self.server.scheduling.get_request(rid)
        if req is None:
            raise not_found("REQUEST_NOT_FOUND", f"request {rid} not found")
        self._send_json(200, req)

    def h_sched_update_request(self, rid: str) -> None:
        actor = self._actor("scheduler")
        b = self._json_body()
        result = self.server.scheduling.update_request(
            rid, area=b.get("area"),
            avail_from=int(b["avail_from"]) if "avail_from" in b else None,
            avail_to=int(b["avail_to"]) if "avail_to" in b else None,
            duration_min=int(b["duration_min"]) if "duration_min" in b else None,
            interpreter_required=b.get("interpreter_required"),
            language=b.get("language"), actor_id=actor["id"])
        self._send_json(200, result)

    def h_sched_register_shift(self, sid: str, d: str) -> None:
        actor = self._actor("scheduler")
        b = self._json_body()
        try:
            result = self.server.scheduling.register_shift(
                survey_id=sid, plan_date=d, person_id=b["person_id"],
                role=b["role"], shift_from=int(b["shift_from"]),
                shift_to=int(b["shift_to"]), start_area=b["start_area"],
                end_area=b["end_area"], languages=b.get("languages"),
                actor_id=actor["id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(201, result)

    def h_sched_list_shifts(self, sid: str, d: str) -> None:
        self._actor("scheduler")
        items = self.server.scheduling.list_shifts(survey_id=sid, plan_date=d)
        self._send_json(200, {"shifts": items, "count": len(items)})

    def h_sched_get_shift(self, shid: str) -> None:
        self._actor("scheduler")
        shift = self.server.scheduling.get_shift(shid)
        if shift is None:
            raise not_found("SHIFT_NOT_FOUND", f"shift {shid} not found")
        self._send_json(200, shift)

    def h_sched_update_shift(self, shid: str) -> None:
        actor = self._actor("scheduler")
        b = self._json_body()
        result = self.server.scheduling.update_shift(
            shid, role=b.get("role"),
            shift_from=int(b["shift_from"]) if "shift_from" in b else None,
            shift_to=int(b["shift_to"]) if "shift_to" in b else None,
            start_area=b.get("start_area"), end_area=b.get("end_area"),
            languages=b.get("languages"), actor_id=actor["id"])
        self._send_json(200, result)

    def h_sched_upsert_travel(self, sid: str, d: str) -> None:
        actor = self._actor("scheduler")
        b = self._json_body()
        try:
            result = self.server.scheduling.upsert_travel(
                survey_id=sid, plan_date=d, from_area=b["from_area"],
                to_area=b["to_area"], travel_min=int(b["travel_min"]),
                actor_id=actor["id"])
        except KeyError as exc:
            raise ServiceError(400, "BAD_REQUEST", f"missing field {exc}") from exc
        self._send_json(200, result)

    def h_sched_list_travel(self, sid: str, d: str) -> None:
        self._actor("scheduler")
        items = self.server.scheduling.list_travel(survey_id=sid, plan_date=d)
        self._send_json(200, {"travel": items, "count": len(items)})

    def h_sched_generate(self, sid: str, d: str) -> None:
        actor = self._actor("scheduler")
        result = self.server.scheduling.generate_itinerary(
            survey_id=sid, plan_date=d, actor_id=actor["id"])
        self._send_json(201, result)

    def h_sched_list_itineraries(self, sid: str, d: str) -> None:
        self._actor("scheduler")
        items = self.server.scheduling.list_itineraries(survey_id=sid, plan_date=d)
        self._send_json(200, {"itineraries": items, "count": len(items)})

    def h_sched_get_itinerary(self, iid: str) -> None:
        self._actor("scheduler")
        itinerary = self.server.scheduling.get_itinerary(iid)
        if itinerary is None:
            raise not_found("ITINERARY_NOT_FOUND", f"itinerary {iid} not found")
        self._send_json(200, itinerary)

    def h_sched_activate(self, iid: str) -> None:
        actor = self._actor("scheduler")
        result = self.server.scheduling.activate_itinerary(iid, actor_id=actor["id"])
        self._send_json(200, result)

    def h_sched_replace_staff(self, iid: str, rid: str) -> None:
        actor = self._actor("scheduler")
        b = self._json_body()
        result = self.server.scheduling.replace_staff(
            iid, rid, interviewer_id=b.get("interviewer_id"),
            interpreter_id=b.get("interpreter_id"), actor_id=actor["id"])
        self._send_json(200, result)

    def h_sched_coordination(self, sid: str, d: str) -> None:
        self._actor("scheduler")
        self._send_json(200, self.server.scheduling.coordination_view(
            survey_id=sid, plan_date=d))

    def h_sched_confirmed(self, sid: str) -> None:
        self._actor("scheduler")
        qs = parse_qs(urlparse(self.path).query)
        plan_date = qs.get("date", [None])[0]
        items = self.server.scheduling.confirmed_appointments(
            survey_id=sid, plan_date=plan_date)
        self._send_json(200, {"appointments": items, "count": len(items)})

    def h_resp_sched_view(self, sid: str, d: str) -> None:
        actor = self._actor("respondent")
        self._send_json(200, self.server.scheduling.respondent_view(
            survey_id=sid, plan_date=d, respondent_id=actor["id"]))

    def h_resp_sched_confirm(self, sid: str, d: str) -> None:
        actor = self._actor("respondent")
        result = self.server.scheduling.confirm(
            survey_id=sid, plan_date=d, respondent_id=actor["id"])
        self._send_json(200, result)

    def h_resp_sched_cancel(self, sid: str, d: str) -> None:
        actor = self._actor("respondent")
        b = self._json_body() if int(self.headers.get("Content-Length") or 0) else {}
        result = self.server.scheduling.cancel_confirmation(
            survey_id=sid, plan_date=d, respondent_id=actor["id"],
            reason=b.get("reason"))
        self._send_json(200, result)


def create_server(store: Store, host: str = "127.0.0.1", port: int = 8080,
                  admin_token: str = "admin-dev-token", *,
                  finance: FinanceStore | None = None,
                  ballot: BallotStore | None = None,
                  scheduling: SchedulingStore | None = None) -> SurveyHTTPServer:
    return SurveyHTTPServer((host, port), Handler, store, admin_token,
                            finance=finance, ballot=ballot, scheduling=scheduling)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Survey attachment upload/access + finance service")
    parser.add_argument("--data-dir", default=os.environ.get("SURVEY_DATA_DIR", "./data"))
    parser.add_argument("--host", default=os.environ.get("SURVEY_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SURVEY_PORT", "8080")))
    parser.add_argument("--admin-token",
                        default=os.environ.get("SURVEY_ADMIN_TOKEN", "admin-dev-token"))
    parser.add_argument("--channel-url",
                        default=os.environ.get("SURVEY_CHANNEL_URL",
                                               "http://127.0.0.1:18091"),
                        help="base URL of the local mock payout channel")
    args = parser.parse_args(argv)

    store = Store(args.data_dir)
    finance = FinanceStore(store.db_path, ChannelClient(args.channel_url))
    scheduling = SchedulingStore(store.db_path)
    httpd = create_server(store, args.host, args.port, args.admin_token,
                          finance=finance, scheduling=scheduling)
    actual_port = httpd.server_address[1]
    print(json.dumps({"event": "listening", "host": args.host, "port": actual_port,
                      "data_dir": str(store.root), "channel_url": args.channel_url},
                     ensure_ascii=False), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
