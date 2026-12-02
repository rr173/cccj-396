"""Persistent local mock payout channel (Python 3.10+ standard library only).

This replaces a real bank/payment channel for the community-survey finance
workflow.  It is an *independently startable* process with its own SQLite
database, so the finance service can be restarted without losing channel-side
facts:

    python -m service.channel --data-dir runs/finance-demo/channel --port 18091

Channel guarantees (the ones the finance layer relies on):

* ``POST /channel/payments`` with the same ``payment_no`` is idempotent: the
  channel debits at most once and returns the original terminal record.
* Every payment number ends in exactly one of two mutually exclusive states:
  ``deducted`` (a real simulated debit with a receipt/凭据) or ``void``
  (a formal confirmation that no debit will happen).
* ``GET /channel/payments/{no}`` returns the deducted receipt or the void
  confirmation, or 404 when the channel has never seen the number.  A 404 is
  *not* a void: the request may still arrive later, which is why the finance
  layer keeps such payments reserved as "possibly still deductible".
* Simulation-only fault controls under ``/control`` reproduce the headline
  incident: a debit commits but the HTTP reply is lost (``lose_reply``), or
  the request never reaches the channel at all (``blackhole``).  Both make the
  calling client see a dropped connection; the channel state afterwards
  differs exactly as in the real world.

The module also provides :class:`ChannelClient` (the HTTP gateway used by
:class:`service.finance.FinanceStore`) and :class:`DirectChannelGateway` (an
in-process adapter for fast unit tests that drives the same
:class:`ChannelStore`).
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import secrets
import socket
import sqlite3
import sys
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .errors import ServiceError, conflict, not_found

CHANNEL_SERVICE_NAME = "local-mock-payout-channel"
FAULT_MODES = ("lose_reply", "blackhole")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_receipt_id() -> str:
    return f"CHR-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(6)}"


class ChannelTransportError(Exception):
    """The channel could not be reached or the reply was lost."""


class ChannelHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_class, store: "ChannelStore"):
        super().__init__(server_address, handler_class)
        self.store = store


CHANNEL_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_payments (
    payment_no TEXT PRIMARY KEY,
    amount_cents INTEGER,
    payee_ref TEXT,
    status TEXT NOT NULL CHECK (status IN ('deducted','void')),
    receipt_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    settled_at TEXT,
    CHECK (status = 'void' OR (amount_cents IS NOT NULL AND amount_cents > 0))
);

CREATE TABLE IF NOT EXISTS channel_fault_arms (
    payment_no TEXT PRIMARY KEY,
    fault TEXT NOT NULL CHECK (fault IN ('lose_reply','blackhole')),
    armed_at TEXT NOT NULL,
    consumed INTEGER NOT NULL DEFAULT 0
);
"""


class ChannelStore:
    """SQLite-backed channel ledger.  Safe to share across threads."""

    def __init__(self, data_dir: str | os.PathLike[str]):
        self.root = Path(data_dir)
        self.root.mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "channel.sqlite3"
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(CHANNEL_SCHEMA)
            conn.commit()
        finally:
            conn.close()

    # ---------------------------------------------------------------- faults
    def arm_fault(self, payment_no: str, fault: str) -> dict[str, Any]:
        if fault not in FAULT_MODES:
            raise ServiceError(400, "BAD_FAULT",
                               f"fault must be one of {FAULT_MODES}",
                               details={"fault": fault, "allowed": list(FAULT_MODES)})
        if not payment_no or not isinstance(payment_no, str):
            raise ServiceError(400, "BAD_PAYMENT_NO", "payment_no is required")
        ts = now_iso()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO channel_fault_arms(payment_no, fault, armed_at, consumed)
                VALUES (?, ?, ?, 0)
                ON CONFLICT(payment_no) DO UPDATE SET fault=excluded.fault,
                    armed_at=excluded.armed_at, consumed=0
                """,
                (payment_no, fault, ts),
            )
            conn.commit()
        finally:
            conn.close()
        return {"payment_no": payment_no, "fault": fault, "armed_at": ts, "consumed": False}

    def _take_fault_locked(self, conn: sqlite3.Connection, payment_no: str) -> str | None:
        row = conn.execute(
            "SELECT fault FROM channel_fault_arms WHERE payment_no=? AND consumed=0",
            (payment_no,),
        ).fetchone()
        if row is None:
            return None
        conn.execute("UPDATE channel_fault_arms SET consumed=1 WHERE payment_no=?",
                     (payment_no,))
        return row["fault"]

    # ------------------------------------------------------------- payments
    @staticmethod
    def _validate_amount(amount_cents: Any) -> int:
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int):
            raise ServiceError(400, "BAD_AMOUNT_CENTS",
                               "amount_cents must be an integer number of cents")
        if amount_cents <= 0:
            raise ServiceError(400, "BAD_AMOUNT_CENTS",
                               "amount_cents must be positive")
        return amount_cents

    @staticmethod
    def _record_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["receipt"] = json.loads(d.pop("receipt_json"))
        return d

    def get(self, payment_no: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM channel_payments WHERE payment_no=?", (payment_no,)
            ).fetchone()
            return self._record_dict(row) if row else None
        finally:
            conn.close()

    def list_payments(self) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM channel_payments ORDER BY created_at, payment_no"
            ).fetchall()
            return [self._record_dict(r) for r in rows]
        finally:
            conn.close()

    def submit(self, payment_no: str, amount_cents: Any,
               payee_ref: str | None = None) -> dict[str, Any]:
        """Idempotent submit.

        Returns the terminal record plus ``dropped`` when a simulation fault
        asks the HTTP layer to lose the reply.  For ``blackhole`` nothing is
        persisted; for ``lose_reply`` the debit is committed first.
        """
        amount = self._validate_amount(amount_cents)
        if not payment_no or not isinstance(payment_no, str):
            raise ServiceError(400, "BAD_PAYMENT_NO", "payment_no is required")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM channel_payments WHERE payment_no=?", (payment_no,)
            ).fetchone()
            if existing is not None:
                # Same number again: at most one debit; return the settled fact.
                conn.commit()
                rec = self._record_dict(existing)
                rec["idempotent"] = True
                rec["dropped"] = None
                return rec

            fault = self._take_fault_locked(conn, payment_no)
            ts = now_iso()
            if fault == "blackhole":
                # The request vanishes before/at processing: no channel record.
                conn.commit()
                return {"payment_no": payment_no, "amount_cents": amount,
                        "payee_ref": payee_ref, "status": None, "receipt": None,
                        "created_at": ts, "settled_at": None,
                        "idempotent": False, "dropped": "blackhole"}

            receipt_id = new_receipt_id()
            receipt = {
                "channel": CHANNEL_SERVICE_NAME,
                "receipt_id": receipt_id,
                "payment_no": payment_no,
                "status": "deducted",
                "amount_cents": amount,
                "currency": "CNY-cent",
                "payee_ref": payee_ref,
                "deducted_at": ts,
                "note": "mock channel immediate simulated debit",
            }
            conn.execute(
                """
                INSERT INTO channel_payments(payment_no, amount_cents, payee_ref, status,
                    receipt_json, created_at, settled_at)
                VALUES (?, ?, ?, 'deducted', ?, ?, ?)
                """,
                (payment_no, amount, payee_ref,
                 json.dumps(receipt, ensure_ascii=False), ts, ts),
            )
            conn.commit()
            return {"payment_no": payment_no, "amount_cents": amount,
                    "payee_ref": payee_ref, "status": "deducted", "receipt": receipt,
                    "created_at": ts, "settled_at": ts, "idempotent": False,
                    "dropped": "lose_reply" if fault == "lose_reply" else None}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def confirm_void(self, payment_no: str, reason: str | None = None) -> dict[str, Any]:
        """Record a formal void confirmation.  Mutually exclusive with debit."""
        if not payment_no or not isinstance(payment_no, str):
            raise ServiceError(400, "BAD_PAYMENT_NO", "payment_no is required")
        ts = now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT * FROM channel_payments WHERE payment_no=?", (payment_no,)
            ).fetchone()
            if existing is not None:
                if existing["status"] == "deducted":
                    raise conflict(
                        "CHANNEL_ALREADY_DEDUCTED",
                        "this payment number was already deducted; deducted and void "
                        "are mutually exclusive",
                        payment_no=payment_no,
                        receipt=json.loads(existing["receipt_json"]),
                    )
                conn.commit()
                rec = self._record_dict(existing)
                rec["idempotent"] = True
                return rec
            receipt = {
                "channel": CHANNEL_SERVICE_NAME,
                "status": "void",
                "payment_no": payment_no,
                "voided_at": ts,
                "reason": reason or "confirmed void by mock channel control",
            }
            conn.execute(
                """
                INSERT INTO channel_payments(payment_no, amount_cents, payee_ref, status,
                    receipt_json, created_at, settled_at)
                VALUES (?, NULL, NULL, 'void', ?, ?, ?)
                """,
                (payment_no, json.dumps(receipt, ensure_ascii=False), ts, ts),
            )
            conn.commit()
            rec = self.get(payment_no)
            assert rec is not None
            rec["idempotent"] = False
            return rec
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


class ChannelHandler(BaseHTTPRequestHandler):
    server: ChannelHTTPServer

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write(f"[channel {self.log_date_time_string()}] {fmt % args}\n")

    def _send_json(self, status: int, payload: Any) -> None:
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

    def _error(self, err: ServiceError) -> None:
        self._send_json(err.status, {"error": err.to_dict()})

    def _json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length > 1_000_000:
            raise ServiceError(413, "PAYLOAD_TOO_LARGE", "body too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ServiceError(400, "BAD_JSON", f"invalid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ServiceError(400, "BAD_JSON", "JSON body must be an object")
        return data

    def _drop_reply(self) -> None:
        """Simulate a lost receipt: the debit (if any) is already committed."""
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p != ""]
        try:
            if path == "/health" and method == "GET":
                self._send_json(200, {"ok": True, "service": CHANNEL_SERVICE_NAME,
                                      "time": now_iso(), "data_dir": str(self.server.store.root)})
                return
            if path == "/channel/payments" and method == "POST":
                b = self._json_body()
                result = self.server.store.submit(
                    b.get("payment_no"), b.get("amount_cents"), b.get("payee_ref"))
                if result.get("dropped"):
                    self._drop_reply()
                    return
                self._send_json(200, result)
                return
            if path == "/channel/payments" and method == "GET":
                self._send_json(200, {"payments": self.server.store.list_payments()})
                return
            if len(parts) == 3 and parts[0] == "channel" and parts[1] == "payments" \
                    and method == "GET":
                rec = self.server.store.get(parts[2])
                if rec is None:
                    raise not_found("CHANNEL_PAYMENT_NOT_FOUND",
                                    f"channel has no record of payment {parts[2]}",
                                    payment_no=parts[2])
                self._send_json(200, rec)
                return
            if path == "/control/arm" and method == "POST":
                b = self._json_body()
                self._send_json(200, self.server.store.arm_fault(
                    b.get("payment_no"), b.get("fault")))
                return
            if len(parts) == 4 and parts[0] == "control" and parts[1] == "payments" \
                    and parts[3] == "void" and method == "POST":
                b = self._json_body() if self.headers.get("Content-Length") else {}
                self._send_json(200, self.server.store.confirm_void(
                    parts[2], b.get("reason")))
                return
            if path == "/control/payments" and method == "GET":
                self._send_json(200, {"payments": self.server.store.list_payments()})
                return
            raise not_found("ROUTE_NOT_FOUND", f"{method} {path} is not a channel endpoint")
        except ServiceError as exc:
            self._error(exc)
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._send_json(500, {"error": {"code": "CHANNEL_INTERNAL_ERROR",
                                                "message": str(exc)}})
            except Exception:
                pass


def create_channel_server(store: ChannelStore, host: str = "127.0.0.1",
                          port: int = 18091) -> ChannelHTTPServer:
    return ChannelHTTPServer((host, port), ChannelHandler, store)


class ChannelClient:
    """HTTP gateway used by the finance service."""

    def __init__(self, base_url: str, *, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict | None = None) -> Any:
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base_url + path, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
                err = payload.get("error", {})
                raise ServiceError(exc.code, err.get("code", "CHANNEL_ERROR"),
                                   err.get("message", raw),
                                   details=err.get("details")) from exc
            except (json.JSONDecodeError, AttributeError):
                raise ChannelTransportError(f"channel HTTP {exc.code}: {raw[:200]}") from exc
        except (urllib.error.URLError, OSError, TimeoutError,
                http.client.RemoteDisconnected) as exc:
            raise ChannelTransportError(f"channel transport failure: {exc}") from exc

    def submit(self, payment_no: str, amount_cents: int,
               payee_ref: str | None = None) -> dict[str, Any]:
        return self._request("POST", "/channel/payments", {
            "payment_no": payment_no, "amount_cents": amount_cents,
            "payee_ref": payee_ref})

    def get_payment(self, payment_no: str) -> dict[str, Any] | None:
        try:
            return self._request("GET", f"/channel/payments/{payment_no}")
        except ServiceError as exc:
            if exc.code == "CHANNEL_PAYMENT_NOT_FOUND":
                return None
            raise

    def arm_fault(self, payment_no: str, fault: str) -> dict[str, Any]:
        return self._request("POST", "/control/arm",
                             {"payment_no": payment_no, "fault": fault})

    def confirm_void(self, payment_no: str, reason: str | None = None) -> dict[str, Any]:
        return self._request("POST", f"/control/payments/{payment_no}/void",
                             {"reason": reason})

    def list_payments(self) -> list[dict[str, Any]]:
        return self._request("GET", "/channel/payments")["payments"]


class DirectChannelGateway:
    """In-process gateway over :class:`ChannelStore` for fast unit tests."""

    def __init__(self, store: ChannelStore):
        self.store = store

    def submit(self, payment_no: str, amount_cents: int,
               payee_ref: str | None = None) -> dict[str, Any]:
        result = self.store.submit(payment_no, amount_cents, payee_ref)
        if result.get("dropped"):
            raise ChannelTransportError(
                f"simulated lost reply for {payment_no} (fault={result['dropped']})")
        return result

    def get_payment(self, payment_no: str) -> dict[str, Any] | None:
        return self.store.get(payment_no)

    def confirm_void(self, payment_no: str, reason: str | None = None) -> dict[str, Any]:
        return self.store.confirm_void(payment_no, reason)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Persistent local mock payout channel")
    parser.add_argument("--data-dir", default=os.environ.get("CHANNEL_DATA_DIR", "./channel-data"))
    parser.add_argument("--host", default=os.environ.get("CHANNEL_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("CHANNEL_PORT", "18091")))
    args = parser.parse_args(argv)

    store = ChannelStore(args.data_dir)
    httpd = create_channel_server(store, args.host, args.port)
    actual_port = httpd.server_address[1]
    print(json.dumps({"event": "channel-listening", "service": CHANNEL_SERVICE_NAME,
                      "host": args.host, "port": actual_port,
                      "data_dir": str(store.root)}, ensure_ascii=False), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
