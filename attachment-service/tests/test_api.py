"""HTTP-level tests: real ThreadingHTTPServer on an ephemeral port plus a
restart simulation that opens a fresh Store/server over the same directory."""

from __future__ import annotations

import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from service.demo import Client  # noqa: E402
from service.server import create_server  # noqa: E402
from service.store import Store, sha256_bytes  # noqa: E402

CONTENT = (b"HTTP-LEVEL HEADLINE CONTENT\n"
           b"identical bytes for two attachments A and B\n"
           b"".join(b"x" * 40 for _ in range(4)) + b"END\n")
CHUNK = 48
ADMIN = "admin-secret-token"


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="survey-api-test-")
        self.store = Store(self.tmp)
        self.httpd = create_server(self.store, "127.0.0.1", 0, ADMIN)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.c = Client(f"http://127.0.0.1:{self.port}")
        self.tokens: dict[str, str] = {}
        self._bootstrap()

    def tearDown(self) -> None:
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _bootstrap(self) -> None:
        r = self.c.request("POST", "/admin/surveys", token=ADMIN,
                           json_body={"id": "s1", "title": "api survey"})
        self.assertEqual(r.status, 201, r.text)
        for aid, role in [("ag1", "agent"), ("r1", "respondent"), ("r2", "respondent"),
                          ("r3", "respondent"), ("arb1", "arbitrator"), ("staff1", "staff")]:
            r = self.c.request("POST", "/admin/actors", token=ADMIN,
                               json_body={"id": aid, "role": role, "display_name": aid})
            self.assertEqual(r.status, 201, r.text)
            self.tokens[aid] = r.json()["token"]

    def _init_partial(self, *, agent: str, respondent: str, filename: str) -> str:
        r = self.c.request("POST", "/agent/uploads", token=self.tokens[agent], json_body={
            "survey_id": "s1", "respondent_id": respondent, "filename": filename,
            "size": len(CONTENT), "sha256": sha256_bytes(CONTENT), "chunk_size": CHUNK})
        self.assertEqual(r.status, 201, r.text)
        aid = r.json()["id"]
        chunk0 = CONTENT[:CHUNK]
        put = self.c.request("PUT", f"/agent/uploads/{aid}/chunks/0",
                              token=self.tokens[agent], raw=chunk0)
        self.assertEqual(put.status, 200, put.text)
        return aid

    def _resume_all(self, aid: str) -> None:
        n = max(1, (len(CONTENT) + CHUNK - 1) // CHUNK)
        for seq in range(1, n):
            chunk = CONTENT[seq * CHUNK:(seq + 1) * CHUNK]
            r = self.c.request("PUT", f"/agent/uploads/{aid}/chunks/{seq}",
                               token=self.tokens["ag1"], raw=chunk)
            self.assertEqual(r.status, 200, r.text)

    def test_headline_exception_stale_links_and_restart(self) -> None:
        # Two identical partial sessions by the same agent.
        a = self._init_partial(agent="ag1", respondent="r1", filename="A.txt")
        b = self._init_partial(agent="ag1", respondent="r2", filename="B.txt")

        # Dispute + preservation on A before withdrawal.
        d = self.c.request("POST", "/arb/disputes", token=self.tokens["arb1"], json_body={
            "survey_id": "s1", "title": "targets A", "target_attachment_id": a})
        self.assertEqual(d.status, 201, d.text)
        p = self.c.request("POST", "/arb/preservations", token=self.tokens["arb1"], json_body={
            "attachment_id": a, "dispute_id": d.json()["id"]})
        self.assertEqual(p.status, 201, p.text)
        pres_id = p.json()["id"]

        # Withdraw both.
        self.assertEqual(self.c.request("POST", f"/respondent/attachments/{a}/withdraw",
                                        token=self.tokens["r1"]).status, 200)
        self.assertEqual(self.c.request("POST", f"/respondent/attachments/{b}/withdraw",
                                        token=self.tokens["r2"]).status, 200)

        # Same agent resumes: A completes into arb view; B is rejected.
        self._resume_all(a)
        comp_a = self.c.request("POST", f"/agent/uploads/{a}/complete",
                                token=self.tokens["ag1"])
        self.assertEqual(comp_a.status, 200, comp_a.text)
        arb_a = self.c.request("GET", f"/arb/attachments/{a}/original",
                               token=self.tokens["arb1"])
        self.assertEqual(arb_a.status, 200)
        self.assertEqual(arb_a.body, CONTENT)
        self.assertEqual(arb_a.headers.get("X-Preservation-Id"), pres_id)

        put_b1 = self.c.request("PUT", f"/agent/uploads/{b}/chunks/1",
                                token=self.tokens["ag1"], raw=CONTENT[CHUNK:2 * CHUNK])
        self.assertEqual(put_b1.status, 410)
        comp_b = self.c.request("POST", f"/agent/uploads/{b}/complete",
                                token=self.tokens["ag1"])
        self.assertEqual(comp_b.status, 409)

        # Complete public pair style: one published attachment whose old URL
        # must die after withdrawal.
        c = self._init_partial(agent="ag1", respondent="r3", filename="C.txt")
        self._resume_all(c)
        comp_c = self.c.request("POST", f"/agent/uploads/{c}/complete",
                                token=self.tokens["ag1"])
        self.assertEqual(comp_c.status, 200, comp_c.text)
        auth = self.c.request("POST", f"/respondent/attachments/{c}/authorization",
                              token=self.tokens["r3"], json_body={"scope": "public"})
        self.assertEqual(auth.status, 200, auth.text)
        idx = self.c.request("GET", "/public/index", token=self.tokens["staff1"]).json()["index"]
        url_c = next(e["download_path"] for e in idx if e["attachment_id"] == c)
        live = self.c.request("GET", url_c, token=self.tokens["staff1"])
        self.assertEqual(live.status, 200)
        self.assertEqual(live.body, CONTENT)
        self.assertEqual(self.c.request("POST", f"/respondent/attachments/{c}/withdraw",
                                        token=self.tokens["r3"]).status, 200)
        old = self.c.request("GET", url_c, token=self.tokens["staff1"])
        self.assertEqual(old.status, 410)
        self.assertIn("PUBLIC_ACCESS_REVOKED", old.text())

        # Unauthenticated / wrong-role access.
        self.assertEqual(self.c.request("GET", "/public/index").status, 401)
        self.assertEqual(self.c.request("GET", "/public/index",
                                        token=self.tokens["arb1"]).status, 403)
        self.assertEqual(self.c.request("GET", f"/arb/attachments/{a}/original",
                                        token=self.tokens["staff1"]).status, 403)

        # ---- restart simulation: fresh Store + server on a new port -------
        self.httpd.shutdown()
        self.httpd.server_close()
        store2 = Store(self.tmp)
        httpd2 = create_server(store2, "127.0.0.1", 0, ADMIN)
        port2 = httpd2.server_address[1]
        thread2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        thread2.start()
        c2 = Client(f"http://127.0.0.1:{port2}")
        try:
            self.assertEqual(c2.request("GET", "/health").status, 200)
            old2 = c2.request("GET", url_c, token=self.tokens["staff1"])
            self.assertEqual(old2.status, 410, "old link must stay dead after restart")
            arb2 = c2.request("GET", f"/arb/attachments/{a}/original",
                              token=self.tokens["arb1"])
            self.assertEqual(arb2.status, 200)
            self.assertEqual(arb2.body, CONTENT, "preserved original survives restart")
            idx2 = c2.request("GET", "/public/index",
                             token=self.tokens["staff1"]).json()["index"]
            self.assertEqual(idx2, [])
        finally:
            httpd2.shutdown()
            httpd2.server_close()


if __name__ == "__main__":
    unittest.main()
