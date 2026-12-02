"""Rerunnable end-to-end demonstration of every rule in the task.

Run from the project root:

    python -m service.demo                # fresh runs/demo, random free port
    bash run_demo.sh                       # same, with a shell wrapper
    python -m service.demo --data-dir /tmp/x --port 18080 --keep-data

The script:
  1. boots the real HTTP service as a subprocess on a fresh data directory;
  2. creates real actors through the admin API;
  3. enacts the headline scenario: two byte-identical resumable uploads A/B,
     identical content and public state at withdrawal, A preserved BEFORE the
     withdrawal via a dispute that targets exactly that upload; the same agent
     then resumes both sessions after withdrawal -- only A is allowed to finish
     and appears in the arbitrator view;
  4. enacts the public-link scenario with two complete identical attachments
     C/D that were published in a captured public index; C is preserved first;
     after withdrawing both, the old index URLs are dead; one cleanup pass keeps
     C (preserved) and deletes D;
  5. restarts the process twice against the same SQLite/store and re-checks;
  6. demonstrates authorization correction, preservation-end cleanup,
     idempotent cleanup and the seal-before-preservation rule;
  7. writes DEMO_RESULT.json and exits non-zero if any assertion failed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_EVIDENCE = PROJECT_ROOT / "samples" / "survey-evidence.txt"
SAMPLE_CORRECTION = PROJECT_ROOT / "samples" / "correction-note.txt"
ADMIN_TOKEN = os.environ.get("DEMO_ADMIN_TOKEN", "demo-admin-token-2026")
SURVEY_ID = "SURV-COMM-01"
CHUNK_SIZE = 48


# --------------------------------------------------------------------------- HTTP
@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(self, method: str, path: str, *, token: str | None = None,
                json_body: Any = None, raw: bytes | None = None,
                headers: dict[str, str] | None = None, timeout: float = 30) -> Response:
        hdrs = dict(headers or {})
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
        elif raw is not None:
            data = raw
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return Response(resp.status, {k: v for k, v in resp.headers.items()}, resp.read())
        except urllib.error.HTTPError as exc:
            return Response(exc.code, {k: v for k, v in (exc.headers or {}).items()}, exc.read())


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_health(client: Client, proc: subprocess.Popen, timeout: float = 20) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server process exited early with code {proc.returncode}")
        try:
            resp = client.request("GET", "/health", timeout=3)
            if resp.status == 200 and resp.json().get("ok"):
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.25)
    raise TimeoutError(f"server did not become healthy: {last_error!r}")


def start_server(data_dir: Path, port: int, log_path: Path) -> tuple[subprocess.Popen, Any]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    env["SURVEY_ADMIN_TOKEN"] = ADMIN_TOKEN
    log_f = open(log_path, "wb")  # noqa: SIM115 - kept until stop
    proc = subprocess.Popen(
        [sys.executable, "-m", "service.server",
         "--data-dir", str(data_dir), "--host", "127.0.0.1",
         "--port", str(port), "--admin-token", ADMIN_TOKEN],
        cwd=str(PROJECT_ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )
    client = Client(f"http://127.0.0.1:{port}")
    wait_health(client, proc)
    return proc, log_f


def stop_server(proc: subprocess.Popen, log_f) -> None:
    if proc.poll() is None:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    try:
        log_f.close()
    except Exception:  # noqa: BLE001
        pass


def run_cleanup(data_dir: Path) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    proc = subprocess.run(
        [sys.executable, "-m", "service.cleanup", "--data-dir", str(data_dir)],
        cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cleanup failed ({proc.returncode}): {proc.stderr}\n{proc.stdout}")
    return json.loads(proc.stdout)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def chunk_count(size: int, chunk_size: int) -> int:
    return max(1, (size + chunk_size - 1) // chunk_size) if size else 1


# --------------------------------------------------------------------------- demo
class Demo:
    def __init__(self, data_dir: Path, port: int, keep_data: bool):
        self.data_dir = data_dir
        self.port = port
        self.keep_data = keep_data
        self.client = Client(f"http://127.0.0.1:{port}")
        self.proc: subprocess.Popen | None = None
        self.log_f = None
        self.server_generation = 0
        self.checks: list[dict[str, Any]] = []
        self.passed = 0
        self.failed = 0
        self.tokens: dict[str, str] = {}

    # -- reporting ---------------------------------------------------------
    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        ok = bool(condition)
        self.checks.append({"name": name, "ok": ok, "detail": detail})
        if ok:
            self.passed += 1
            print(f"  [PASS] {name}")
        else:
            self.failed += 1
            print(f"  [FAIL] {name} {('- ' + detail) if detail else ''}")
        return ok

    def scene(self, title: str) -> None:
        print("\n" + "=" * 78)
        print(title)
        print("=" * 78)

    def restart_server(self, label: str) -> None:
        print(f"\n--- 进程重启检查点：{label} ---")
        assert self.proc is not None
        stop_server(self.proc, self.log_f)
        self.proc, self.log_f = start_server(self.data_dir, self.port,
                                             self._server_log_path())
        self.client = Client(f"http://127.0.0.1:{self.port}")
        health = self.client.request("GET", "/health")
        self.check(f"重启后服务健康（{label}）", health.status == 200)

    def _server_log_path(self) -> Path:
        self.server_generation += 1
        return self.data_dir / f"server-gen-{self.server_generation}.log"

    # -- helpers ------------------------------------------------------------
    def admin(self, method: str, path: str, body: dict | None = None) -> Response:
        return self.client.request(method, path, token=ADMIN_TOKEN, json_body=body)

    def upload(self, token: str, *, respondent_id: str, source: Path, filename: str,
               chunk_size: int = CHUNK_SIZE, only_seqs: list[int] | None = None,
               complete: bool = True) -> tuple[str, bytes, str, Response | None]:
        data = source.read_bytes()
        digest = sha256(data)
        n = chunk_count(len(data), chunk_size)
        init = self.client.request("POST", "/agent/uploads", token=token, json_body={
            "survey_id": SURVEY_ID, "respondent_id": respondent_id, "filename": filename,
            "size": len(data), "sha256": digest, "chunk_size": chunk_size,
        })
        if init.status != 201:
            raise RuntimeError(f"init upload failed: {init.status} {init.text()}")
        aid = init.json()["id"]
        seqs = list(range(n)) if only_seqs is None else only_seqs
        for seq in seqs:
            start = seq * chunk_size
            chunk = data[start:start + chunk_size]
            put = self.client.request(
                "PUT", f"/agent/uploads/{aid}/chunks/{seq}", token=token, raw=chunk,
                headers={"X-Chunk-Sha256": sha256(chunk)})
            if put.status != 200:
                raise RuntimeError(f"chunk {seq} upload failed for {aid}: "
                                   f"{put.status} {put.text()}")
        complete_resp = None
        if complete:
            complete_resp = self.client.request("POST", f"/agent/uploads/{aid}/complete",
                                                token=token)
            if complete_resp.status != 200:
                raise RuntimeError(f"complete failed for {aid}: {complete_resp.status} "
                                   f"{complete_resp.text()}")
        return aid, data, digest, complete_resp

    def error_code(self, resp: Response) -> str | None:
        try:
            return resp.json().get("error", {}).get("code")
        except Exception:  # noqa: BLE001
            return None

    def public_download_probe(self, aid: str, token: str | None = None) -> tuple[int, str | None]:
        resp = self.client.request("GET", f"/public/attachments/{aid}/download",
                                   token=token or self.tokens["staff"])
        return resp.status, self.error_code(resp)

    # -- main flow ----------------------------------------------------------
    def run(self) -> int:
        if self.data_dir.exists() and not self.keep_data:
            shutil.rmtree(self.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        sources = self.data_dir / "sources"
        sources.mkdir(exist_ok=True)
        evidence = SAMPLE_EVIDENCE.read_bytes()
        correction = SAMPLE_CORRECTION.read_bytes()
        src = {
            "A": sources / "device-agent01-note-A.txt",
            "B": sources / "device-agent01-note-B.txt",
            "C": sources / "device-agent02-copy-C.txt",
            "D": sources / "device-agent01-copy-D.txt",
            "E": sources / "device-agent02-correction-E.txt",
        }
        src["A"].write_bytes(evidence)
        src["B"].write_bytes(evidence)
        src["C"].write_bytes(evidence)
        src["D"].write_bytes(evidence)
        src["E"].write_bytes(correction)

        log_path = self._server_log_path()
        self.proc, self.log_f = start_server(self.data_dir, self.port, log_path)
        print(f"数据目录: {self.data_dir}")
        print(f"服务地址: http://127.0.0.1:{self.port}")
        print(f"样本文件: {SAMPLE_EVIDENCE.name} ({len(evidence)} bytes, "
              f"sha256={sha256(evidence)[:16]}...)")

        try:
            self.bootstrap()
            self.scene_headline_partial_pair(src, evidence)
            self.scene_public_pair_and_stale_links(src, evidence)
            self.restart_and_cleanup_checkpoints(evidence)
            self.scene_correction(src, correction)
            self.scene_preservation_end_and_seal()
        finally:
            if self.proc is not None:
                stop_server(self.proc, self.log_f)
                self.proc = None

        result = {
            "survey_id": SURVEY_ID, "data_dir": str(self.data_dir), "port": self.port,
            "passed": self.passed, "failed": self.failed,
            "checks": self.checks,
        }
        (self.data_dir / "DEMO_RESULT.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n" + "#" * 78)
        if self.failed == 0:
            print(f"DEMO PASSED — {self.passed} checks all succeeded")
            print(f"结果清单: {self.data_dir / 'DEMO_RESULT.json'}")
            print(f"运行数据（含 SQLite、附件原件、server 日志）: {self.data_dir}")
            return 0
        print(f"DEMO FAILED — {self.passed} passed, {self.failed} failed")
        print(f"结果清单: {self.data_dir / 'DEMO_RESULT.json'}")
        return 1

    def bootstrap(self) -> None:
        self.scene("准备：经管理 API 创建调查、代理、受访者、仲裁员、对外工作人员")
        survey = self.admin("POST", "/admin/surveys",
                             {"id": SURVEY_ID, "title": "社区调查中心 2026 年 12 月封卷演示"})
        self.check("创建调查（open）", survey.status == 201 and survey.json()["status"] == "open",
                   survey.text())
        seed_actors = [
            ("agent-01", "agent", "访谈代理 甲（断线设备）"),
            ("agent-02", "agent", "访谈代理 乙（断线设备）"),
            ("resp-01", "respondent", "受访者 一（附件 A）"),
            ("resp-02", "respondent", "受访者 二（附件 B）"),
            ("resp-03", "respondent", "受访者 三（附件 C）"),
            ("resp-04", "respondent", "受访者 四（附件 D）"),
            ("resp-05", "respondent", "受访者 五（附件 E 更正）"),
            ("arb-01", "arbitrator", "争议仲裁员 林"),
            ("staff", "staff", "对外工作人员 周"),
        ]
        for actor_id, role, name in seed_actors:
            resp = self.admin("POST", "/admin/actors",
                              {"id": actor_id, "role": role, "display_name": name})
            self.check(f"创建角色 {actor_id} ({role})", resp.status == 201, resp.text())
            self.tokens[actor_id] = resp.json()["token"]
        self.check("管理令牌可访问 /health",
                   self.client.request("GET", "/health").status == 200)

    # ------------------------------------------------- scene 1: headline pair
    def scene_headline_partial_pair(self, src: dict[str, Path], evidence: bytes) -> None:
        self.scene("场景 1（题目指定）：两份内容相同、撤回时公开状态完全相同的断点会话 A/B；"
                   "A 撤回前已被争议指向并保全；同一代理撤回后补传，仅 A 可补齐并进入仲裁视图")
        t_ag1 = self.tokens["agent-01"]
        n = chunk_count(len(evidence), CHUNK_SIZE)

        aidA, dataA, hashA, _ = self.upload(
            t_ag1, respondent_id="resp-01", source=src["A"],
            filename="door-interview-note-A.txt", chunk_size=CHUNK_SIZE,
            only_seqs=[0], complete=False)
        aidB, dataB, hashB, _ = self.upload(
            t_ag1, respondent_id="resp-02", source=src["B"],
            filename="door-interview-note-B.txt", chunk_size=CHUNK_SIZE,
            only_seqs=[0], complete=False)
        self.aidA, self.aidB = aidA, aidB
        print(f"  A={aidA}  B={aidB}  样本 {len(evidence)}B / 每块 {CHUNK_SIZE}B / 共 {n} 块；"
              f"撤回前各只上传第 0 块")

        stA = self.client.request("GET", f"/agent/uploads/{aidA}", token=t_ag1).json()
        stB = self.client.request("GET", f"/agent/uploads/{aidB}", token=t_ag1).json()
        self.check("A/B 均处于 uploading 且仅收到 chunk 0",
                   stA["status"] == "uploading" and stA["received_seqs"] == [0]
                   and stB["status"] == "uploading" and stB["received_seqs"] == [0])
        self.check("A/B 声明内容指纹与真实小文件一致且彼此相同",
                   hashA == hashB == sha256(evidence)
                   and stA["declared_sha256"] == stB["declared_sha256"]
                   and stA["declared_size"] == stB["declared_size"] == len(evidence))

        c0A = self.client.request("GET", f"/agent/uploads/{aidA}/chunks/0", token=t_ag1)
        c0B = self.client.request("GET", f"/agent/uploads/{aidB}/chunks/0", token=t_ag1)
        self.check("A/B 已上传的首个分块字节完全相同（真实字节比对）",
                   c0A.status == 200 and c0B.status == 200
                   and c0A.body == c0B.body == evidence[:CHUNK_SIZE])

        idx = self.client.request("GET", "/public/index", token=self.tokens["staff"]).json()
        self.check("撤回前公开索引不含未完成的 A/B（公开状态相同）", idx["count"] == 0)
        sA_pre = self.public_download_probe(aidA)
        sB_pre = self.public_download_probe(aidB)
        self.check("撤回前 A/B 的公开下载均不可得（410 未公开）",
                   sA_pre[0] == 410 and sB_pre[0] == 410, f"A={sA_pre} B={sB_pre}")

        # --- dispute + preservation on A BEFORE withdrawal -----------------
        dA = self.client.request("POST", "/arb/disputes", token=self.tokens["arb-01"],
                                 json_body={"survey_id": SURVEY_ID,
                                            "title": "争议 D-7：上传 A 采集材料完整性争议",
                                            "target_attachment_id": aidA}).json()
        pA = self.client.request("POST", "/arb/preservations", token=self.tokens["arb-01"],
                                 json_body={"attachment_id": aidA, "dispute_id": dA["id"],
                                            "reason": "封卷前对具体上传 A 申请证据保全"}).json()
        dB = self.client.request("POST", "/arb/disputes", token=self.tokens["arb-01"],
                                 json_body={"survey_id": SURVEY_ID,
                                            "title": "争议 D-8：上传 B（有争议但未保全的对照）",
                                            "target_attachment_id": aidB}).json()
        self.dispA, self.presA = dA["id"], pA["id"]
        self.check("争议 D-7 明确指向上传 A，且 A 在撤回前已记录 active 保全",
                   dA["target_attachment_id"] == aidA and pA["status"] == "active"
                   and pA["created_at"] is not None, json.dumps(pA, ensure_ascii=False))
        pres_list = self.client.request("GET", "/arb/preservations",
                                         token=self.tokens["arb-01"]).json()["preservations"]
        self.check("对照：B 虽有指向它的争议 D-8，但没有保全记录",
                   all(p["attachment_id"] != aidB for p in pres_list)
                   and any(p["id"] == pA["id"] and p["status"] == "active" for p in pres_list))

        # --- withdraw both by their own respondents ------------------------
        wA = self.client.request("POST", f"/respondent/attachments/{aidA}/withdraw",
                                 token=self.tokens["resp-01"],
                                 json_body={"reason": "受访者更正/撤回 A 的授权"})
        wB = self.client.request("POST", f"/respondent/attachments/{aidB}/withdraw",
                                 token=self.tokens["resp-02"],
                                 json_body={"reason": "受访者撤回 B 的授权"})
        self.check("resp-01 按附件撤回 A 成功", wA.status == 200 and wA.json()["withdrawn_at"])
        self.check("resp-02 按附件撤回 B 成功", wB.status == 200 and wB.json()["withdrawn_at"])
        wAj, wBj = wA.json(), wB.json()
        self.check("保全时间戳早于 A 的撤回时间（条件顺序成立）",
                   pA["created_at"] < wAj["withdrawn_at"],
                   f"pres={pA['created_at']} withdraw={wAj['withdrawn_at']}")

        stA2 = self.client.request("GET", f"/agent/uploads/{aidA}", token=t_ag1).json()
        stB2 = self.client.request("GET", f"/agent/uploads/{aidB}", token=t_ag1).json()
        proj = lambda s: {  # noqa: E731
            "status": s["status"], "auth_scope": s["auth_scope"],
            "public_indexed": s["public_indexed"], "withdrawn": s["withdrawn_at"] is not None,
            "received_seqs": s["received_seqs"]}
        print("\n  撤回时刻状态比对（内容指纹 + 一切公开状态）:")
        print("   A:", json.dumps({"content_sha256": stA2["declared_sha256"],
                                   "size": stA2["declared_size"], **proj(stA2)},
                                  ensure_ascii=False))
        print("   B:", json.dumps({"content_sha256": stB2["declared_sha256"],
                                   "size": stB2["declared_size"], **proj(stB2)},
                                  ensure_ascii=False))
        self.check("撤回时 A/B 内容指纹与大小相同",
                   stA2["declared_sha256"] == stB2["declared_sha256"] == sha256(evidence)
                   and stA2["declared_size"] == stB2["declared_size"])
        self.check("撤回时 A/B 一切公开状态相同（uploading/revoked/未索引/已撤回/同批分块）",
                   proj(stA2) == proj(stB2), f"\n    A={proj(stA2)}\n    B={proj(stB2)}")

        idx_after = self.client.request("GET", "/public/index",
                                        token=self.tokens["staff"]).json()
        self.check("撤回后公开索引中 A/B 均不存在",
                   all(e["attachment_id"] not in (aidA, aidB) for e in idx_after["index"])
                   and idx_after["count"] == 0)
        sA_after = self.public_download_probe(aidA)
        sB_after = self.public_download_probe(aidB)
        self.check("撤回后公开下载接口对 A/B 均拒绝（410 PUBLIC_ACCESS_REVOKED）",
                   sA_after == (410, "PUBLIC_ACCESS_REVOKED")
                   and sB_after == (410, "PUBLIC_ACCESS_REVOKED"),
                   f"A={sA_after} B={sB_after}")

        # --- cross-attachment / cross-role interface isolation -------------
        cb0 = self.client.request("GET", f"/agent/uploads/{aidB}/chunks/0", token=t_ag1)
        ca0 = self.client.request("GET", f"/agent/uploads/{aidA}/chunks/0", token=t_ag1)
        self.check("同一代理不能经已撤回且无保全的 B 的接口取 B 内容（410）",
                   cb0.status == 410 and self.error_code(cb0) == "ATTACHMENT_WITHDRAWN")
        self.check("有撤回前保全的 A，其补传通道仍可访问（例外路径）", ca0.status == 200)
        x1 = self.client.request("GET", f"/respondent/attachments/{aidB}",
                                 token=self.tokens["resp-01"])
        x2 = self.client.request("GET", f"/respondent/attachments/{aidA}",
                                 token=self.tokens["resp-02"])
        self.check("受访者不能凭另一个附件的接口查看他人附件（403）",
                   x1.status == 403 and x2.status == 403)
        pub_arb = self.client.request("GET", f"/public/attachments/{aidA}/download",
                                      token=self.tokens["arb-01"])
        arb_pub = self.client.request("GET", f"/arb/attachments/{aidA}/original",
                                      token=self.tokens["staff"])
        self.check("角色隔离：仲裁员令牌不能走公开下载，工作人员令牌不能走仲裁原件",
                   pub_arb.status == 403 and arb_pub.status == 403)

        # --- same agent 补传 after withdrawal ------------------------------
        print("\n  同一代理在撤回后对 A/B 继续补传剩余分块并尝试完成 ...")
        for seq in range(1, n):
            start = seq * CHUNK_SIZE
            chunk = evidence[start:start + CHUNK_SIZE]
            putA = self.client.request(
                "PUT", f"/agent/uploads/{aidA}/chunks/{seq}", token=t_ag1, raw=chunk,
                headers={"X-Chunk-Sha256": sha256(chunk)})
            self.check(f"A 补传 chunk {seq} 被接受（撤回前保全例外）", putA.status == 200,
                       putA.text()[:200])
        compA = self.client.request("POST", f"/agent/uploads/{aidA}/complete", token=t_ag1)
        self.check("A 撤回后补齐完成：200 且哈希校验通过",
                   compA.status == 200 and compA.json()["status"] == "accepted"
                   and compA.json()["sha256"] == sha256(evidence), compA.text()[:300])
        self.check("A 补齐后仍不进入公开索引（授权已撤回）",
                   compA.json()["public_indexed"] == 0
                   and compA.json()["auth_scope"] == "revoked")

        last = evidence[(n - 1) * CHUNK_SIZE:]
        putB1 = self.client.request(
            "PUT", f"/agent/uploads/{aidB}/chunks/1", token=t_ag1, raw=evidence[CHUNK_SIZE:2 * CHUNK_SIZE],
            headers={"X-Chunk-Sha256": sha256(evidence[CHUNK_SIZE:2 * CHUNK_SIZE])})
        self.check("B 撤回后补传被拒绝（410，无撤回前保全）",
                   putB1.status == 410 and self.error_code(putB1) == "ATTACHMENT_WITHDRAWN",
                   putB1.text()[:200])
        compB = self.client.request("POST", f"/agent/uploads/{aidB}/complete", token=t_ag1)
        self.check("B 完成请求被拒绝（409 POST_WITHDRAWAL_COMPLETION_DENIED）",
                   compB.status == 409
                   and self.error_code(compB) == "POST_WITHDRAWAL_COMPLETION_DENIED",
                   compB.text()[:300])

        # --- arbitrator view: only A --------------------------------------
        arbA = self.client.request("GET", f"/arb/attachments/{aidA}/original",
                                   token=self.tokens["arb-01"])
        self.check("仲裁员凭 active 保全取得 A 的完整原附件，字节与真实样本一致",
                   arbA.status == 200 and arbA.body == evidence
                   and arbA.headers.get("X-Preservation-Id") == pA["id"],
                   f"status={arbA.status} len={len(arbA.body)}")
        arbB = self.client.request("GET", f"/arb/attachments/{aidB}/original",
                                   token=self.tokens["arb-01"])
        self.check("仲裁员不能取得 B（无保全且从未完整上传）",
                   arbB.status == 403 and self.error_code(arbB) == "PRESERVATION_REQUIRED")
        pubA_after = self.client.request("GET", f"/public/attachments/{aidA}/download",
                                          token=self.tokens["staff"])
        self.check("A 即使已补齐，公开端仍然 410", pubA_after.status == 410)
        pathA_file = self.data_dir / "attachments" / aidA / "original.bin"
        pathB_chunk1 = self.data_dir / "chunks" / aidB / "00000.part"
        self.check("磁盘上 A 原件按附件独立目录保存且字节一致",
                   pathA_file.exists() and pathA_file.read_bytes() == evidence, str(pathA_file))
        self.check("磁盘上 B 仅有撤回前的 chunk0，补传未落盘",
                   pathB_chunk1.exists()
                   and not (self.data_dir / "chunks" / aidB / "00001.part").exists())

    # --------------------------------------------- scene 2: public pair + links
    def scene_public_pair_and_stale_links(self, src: dict[str, Path], evidence: bytes) -> None:
        self.scene("场景 2：两份已完整上传、内容与公开状态相同的公开附件 C/D；"
                   "C 先被保全；撤回后先前发布索引里的下载地址全部失效；一次清理后仅 C 留存")
        t_ag1, t_ag2 = self.tokens["agent-01"], self.tokens["agent-02"]
        aidC, _, hashC, compC = self.upload(
            t_ag2, respondent_id="resp-03", source=src["C"],
            filename="published-copy-C.txt", chunk_size=CHUNK_SIZE)
        aidD, _, hashD, _ = self.upload(
            t_ag1, respondent_id="resp-04", source=src["D"],
            filename="published-copy-D.txt", chunk_size=CHUNK_SIZE)
        self.aidC, self.aidD = aidC, aidD
        self.check("C/D 完整上传且内容相同", hashC == hashD == sha256(evidence)
                   and compC.json()["status"] == "accepted")

        authC = self.client.request("POST", f"/respondent/attachments/{aidC}/authorization",
                                     token=self.tokens["resp-03"],
                                     json_body={"scope": "public", "note": "受访者授权对外公开 C"})
        authD = self.client.request("POST", f"/respondent/attachments/{aidD}/authorization",
                                     token=self.tokens["resp-04"],
                                     json_body={"scope": "public", "note": "受访者授权对外公开 D"})
        self.check("C/D 分别由各自受访者独立授权公开（独立授权记录）",
                   authC.status == 200 and authD.status == 200
                   and authC.json()["version"] == 1 and authD.json()["version"] == 1)

        index_resp = self.client.request("GET", "/public/index", token=self.tokens["staff"])
        index_before = index_resp.json()["index"]
        (self.data_dir / "previous-public-index.json").write_text(
            json.dumps(index_before, ensure_ascii=False, indent=2), encoding="utf-8")
        entryC = next(e for e in index_before if e["attachment_id"] == aidC)
        entryD = next(e for e in index_before if e["attachment_id"] == aidD)
        self.urlC, self.urlD = entryC["download_path"], entryD["download_path"]
        self.check("先前发布索引同时包含 C/D 及各自稳定下载地址",
                   index_resp.status == 200 and len(index_before) == 2
                   and self.urlC == f"/public/attachments/{aidC}/download"
                   and self.urlD == f"/public/attachments/{aidD}/download",
                   f"\n  saved={self.data_dir / 'previous-public-index.json'}")

        # Staff can actually download through the old addresses while public.
        dlC = self.client.request("GET", self.urlC, token=self.tokens["staff"])
        dlD = self.client.request("GET", self.urlD, token=self.tokens["staff"])
        self.check("撤回前旧索引地址可下载到真实字节",
                   dlC.status == 200 and dlC.body == evidence
                   and dlD.status == 200 and dlD.body == evidence)

        dC = self.client.request("POST", "/arb/disputes", token=self.tokens["arb-01"],
                                 json_body={"survey_id": SURVEY_ID,
                                            "title": "争议 D-9：公开副本 C 证据保全",
                                            "target_attachment_id": aidC}).json()
        pC = self.client.request("POST", "/arb/preservations", token=self.tokens["arb-01"],
                                 json_body={"attachment_id": aidC, "dispute_id": dC["id"],
                                            "reason": "撤回前对完整公开附件 C 保全"}).json()
        self.presC = pC["id"]
        self.check("C 在撤回前完成保全（D 不保全）", pC["status"] == "active")

        wC = self.client.request("POST", f"/respondent/attachments/{aidC}/withdraw",
                                 token=self.tokens["resp-03"], json_body={"reason": "撤回 C"})
        wD = self.client.request("POST", f"/respondent/attachments/{aidD}/withdraw",
                                 token=self.tokens["resp-04"], json_body={"reason": "撤回 D"})
        self.check("C/D 均已撤回", wC.status == 200 and wD.status == 200
                   and wC.json()["withdrawn_at"] and wD.json()["withdrawn_at"])

        index_now = self.client.request("GET", "/public/index", token=self.tokens["staff"]).json()
        self.check("撤回后现行公开索引为空（C/D 都已移除）", index_now["count"] == 0)

        # Replay the EXACT URLs captured in the previously published index.
        oldC = self.client.request("GET", self.urlC, token=self.tokens["staff"])
        oldD = self.client.request("GET", self.urlD, token=self.tokens["staff"])
        marker = b"END-OF-EVIDENCE"
        self.check("用先前索引里的 C 旧下载地址重获材料被拒（410，响应不含内容）",
                   oldC.status == 410 and self.error_code(oldC) == "PUBLIC_ACCESS_REVOKED"
                   and marker not in oldC.body)
        self.check("用先前索引里的 D 旧下载地址重获材料被拒（410，响应不含内容）",
                   oldD.status == 410 and self.error_code(oldD) == "PUBLIC_ACCESS_REVOKED"
                   and marker not in oldD.body)
        # Even though C is preserved and bytes are identical, D's interface must
        # never serve C's bytes (no shared authorization / hash lookup).
        self.check("D 的接口不会因 C 被保全/内容相同而返回 C 的材料",
                   oldD.status == 410)
        self.check("C 的公开旧地址同样拒绝（保全只开放仲裁通道）", oldC.status == 410)

    # ---------------------------------------------- restart + cleanup checkpoints
    def restart_and_cleanup_checkpoints(self, evidence: bytes) -> None:
        self.scene("场景 3：进程重启 + 独立清理进程 —— 重启后判定不变；一次清理后无保全者删除、"
                   "保全者保留")
        self.restart_server("清理前重启（SQLite + 磁盘持久化）")
        for label, url, aid in (("C", self.urlC, self.aidC), ("D", self.urlD, self.aidD)):
            resp = self.client.request("GET", url, token=self.tokens["staff"])
            self.check(f"重启后 {label} 旧公开链接仍失效（410）",
                       resp.status == 410 and self.error_code(resp) == "PUBLIC_ACCESS_REVOKED")
        idx = self.client.request("GET", "/public/index", token=self.tokens["staff"]).json()
        self.check("重启后公开索引仍为空", idx["count"] == 0)
        arbA = self.client.request("GET", f"/arb/attachments/{self.aidA}/original",
                                   token=self.tokens["arb-01"])
        arbC = self.client.request("GET", f"/arb/attachments/{self.aidC}/original",
                                   token=self.tokens["arb-01"])
        arbD = self.client.request("GET", f"/arb/attachments/{self.aidD}/original",
                                   token=self.tokens["arb-01"])
        self.check("重启后仲裁仍可取 A（撤回前保全的补齐材料）且字节一致",
                   arbA.status == 200 and arbA.body == evidence)
        self.check("重启后仲裁仍可取 C（完整附件保全）且字节一致",
                   arbC.status == 200 and arbC.body == evidence
                   and arbC.headers.get("X-Preservation-Id") == self.presC)
        self.check("重启后仲裁仍不能取 D（无保全）",
                   arbD.status == 403 and self.error_code(arbD) == "PRESERVATION_REQUIRED")
        stA = self.client.request("GET", f"/agent/uploads/{self.aidA}",
                                  token=self.tokens["agent-01"]).json()
        self.check("重启后 A 的 completed/withdrawn/revoked 状态从数据库正确恢复",
                   stA["status"] == "accepted" and stA["withdrawn_at"]
                   and stA["auth_scope"] == "revoked" and stA["public_indexed"] == 0)

        print("\n--- 以独立进程执行第一次清理（python -m service.cleanup）---")
        report1 = run_cleanup(self.data_dir)
        print("  cleanup run", report1["run_id"],
              "deleted_originals=", [x["attachment_id"] for x in report1["deleted_originals"]],
              "deleted_chunk_dirs=", [x["attachment_id"] for x in report1["deleted_chunk_dirs"]],
              "kept_preserved=", [x["attachment_id"]
                                  for x in report1["kept_preserved_originals"]])
        d_orig = self.data_dir / "attachments" / self.aidD / "original.bin"
        c_orig = self.data_dir / "attachments" / self.aidC / "original.bin"
        a_orig = self.data_dir / "attachments" / self.aidA / "original.bin"
        b_chunks = self.data_dir / "chunks" / self.aidB
        self.check("清理后 D（完整、撤回、无保全）原文件已删除（最长保留到一次清理）",
                   not d_orig.exists())
        self.check("清理后 B（撤回的未完成会话、无保全）分块目录已删除",
                   not b_chunks.exists())
        self.check("清理后 C（active 保全）原件保留", c_orig.exists() and c_orig.read_bytes() == evidence)
        self.check("清理后 A（active 保全 + 撤回前记录）补齐原件保留",
                   a_orig.exists() and a_orig.read_bytes() == evidence)
        self.check("清理报告包含 D 的删除记录与 A/C 的保留记录",
                   any(x["attachment_id"] == self.aidD for x in report1["deleted_originals"])
                   and {x["attachment_id"] for x in report1["kept_preserved_originals"]}
                   >= {self.aidA, self.aidC})

        arbC2 = self.client.request("GET", f"/arb/attachments/{self.aidC}/original",
                                    token=self.tokens["arb-01"])
        arbA2 = self.client.request("GET", f"/arb/attachments/{self.aidA}/original",
                                    token=self.tokens["arb-01"])
        oldD2 = self.client.request("GET", self.urlD, token=self.tokens["staff"])
        self.check("清理后在线判定不变：A/C 仲裁可取，D 旧链接仍 410",
                   arbC2.status == 200 and arbA2.status == 200 and oldD2.status == 410)

        self.restart_server("清理后再次重启")
        arbC3 = self.client.request("GET", f"/arb/attachments/{self.aidC}/original",
                                    token=self.tokens["arb-01"])
        oldC3 = self.client.request("GET", self.urlC, token=self.tokens["staff"])
        self.check("清理 + 重启后：C 保全材料仍在仲裁视图", arbC3.status == 200
                   and arbC3.body == evidence)
        self.check("清理 + 重启后：C 旧公开链接仍不可用", oldC3.status == 410)

    # ------------------------------------------------------------- correction
    def scene_correction(self, src: dict[str, Path], correction: bytes) -> None:
        self.scene("场景 4：受访者更正授权（public -> restricted）——公开索引与旧链接立即失效；"
                   "无保全内容在清理后删除")
        aidE, _, hashE, _ = self.upload(
            self.tokens["agent-02"], respondent_id="resp-05", source=src["E"],
            filename="authorization-correction-note.txt", chunk_size=32)
        self.aidE = aidE
        auth = self.client.request("POST", f"/respondent/attachments/{aidE}/authorization",
                                   token=self.tokens["resp-05"],
                                   json_body={"scope": "public", "note": "初次授权对外公开"})
        self.check("E 初始授权 public 并发布", auth.status == 200 and auth.json()["version"] == 1)
        idx = self.client.request("GET", "/public/index", token=self.tokens["staff"]).json()
        entryE = next(e for e in idx["index"] if e["attachment_id"] == aidE)
        self.urlE = entryE["download_path"]
        before = self.client.request("GET", self.urlE, token=self.tokens["staff"])
        self.check("更正前 E 旧地址可下载", before.status == 200 and before.body == correction)

        corrected = self.client.request(
            "POST", f"/respondent/attachments/{aidE}/authorization",
            token=self.tokens["resp-05"],
            json_body={"scope": "restricted", "note": "更正授权项：仅限调查内部使用，不对外公开"})
        self.check("受访者更正授权为 restricted（版本递增、标记 changed）",
                   corrected.status == 200 and corrected.json()["scope"] == "restricted"
                   and corrected.json()["version"] == 2 and corrected.json()["changed"] is True,
                   corrected.text()[:200])
        detail = self.client.request("GET", f"/respondent/attachments/{aidE}",
                                     token=self.tokens["resp-05"]).json()
        events = [e["event"] for e in detail["authorization_events"]]
        self.check("授权历史保留 created/granted/corrected 完整轨迹",
                   events == ["created", "granted", "corrected"], str(events))
        idx2 = self.client.request("GET", "/public/index", token=self.tokens["staff"]).json()
        self.check("更正后 E 立即从公开索引移除",
                   all(e["attachment_id"] != aidE for e in idx2["index"]))
        oldE = self.client.request("GET", self.urlE, token=self.tokens["staff"])
        self.check("更正后先前索引中的 E 下载地址立即失效（410，无内容）",
                   oldE.status == 410 and self.error_code(oldE) == "PUBLIC_ACCESS_REVOKED"
                   and b"CORRECTION-SCENE" not in oldE.body)

        report = run_cleanup(self.data_dir)
        e_orig = self.data_dir / "attachments" / aidE / "original.bin"
        self.check("更正为非公开且无保全的 E 在一次清理后删除原件", not e_orig.exists())
        oldE2 = self.client.request("GET", self.urlE, token=self.tokens["staff"])
        self.check("清理后 E 旧链接依然 410（不能重获材料）", oldE2.status == 410)
        self._last_report = report

    # --------------------------------------------- preservation end + sealing
    def scene_preservation_end_and_seal(self) -> None:
        self.scene("场景 5：保全结束 -> 下一次清理清除未公开材料；清理幂等；最终重启；封卷后禁止新保全")
        endA = self.client.request("POST", f"/arb/preservations/{self.presA}/end",
                                   token=self.tokens["arb-01"], json_body={"reason": "仲裁程序结束"})
        endC = self.client.request("POST", f"/arb/preservations/{self.presC}/end",
                                   token=self.tokens["arb-01"], json_body={"reason": "仲裁程序结束"})
        self.check("A/C 的保全均已结束",
                   endA.status == 200 and endA.json()["status"] == "ended"
                   and endC.status == 200 and endC.json()["status"] == "ended")
        report3 = run_cleanup(self.data_dir)
        self.check("保全结束后的清理删除 A/C 原件",
                   not (self.data_dir / "attachments" / self.aidA / "original.bin").exists()
                   and not (self.data_dir / "attachments" / self.aidC / "original.bin").exists(),
                   json.dumps([x["attachment_id"] for x in report3["deleted_originals"]]))
        arbA = self.client.request("GET", f"/arb/attachments/{self.aidA}/original",
                                   token=self.tokens["arb-01"])
        arbC = self.client.request("GET", f"/arb/attachments/{self.aidC}/original",
                                   token=self.tokens["arb-01"])
        self.check("保全结束且清理后仲裁视图不再提供 A/C（403）",
                   arbA.status == 403 and arbC.status == 403)

        report4 = run_cleanup(self.data_dir)
        self.check("再次清理幂等：没有新的原件删除",
                   report4["deleted_originals"] == [] and report4["deleted_chunk_dirs"] == [],
                   json.dumps(report4, ensure_ascii=False)[:400])

        self.restart_server("最终重启（全部清理之后）")
        for label, url in (("C", self.urlC), ("D", self.urlD), ("E", self.urlE)):
            resp = self.client.request("GET", url, token=self.tokens["staff"])
            self.check(f"最终重启后旧公开链接 {label} 仍不可获取材料（410）",
                       resp.status == 410)
        for label, aid in (("A", self.aidA), ("C", self.aidC)):
            resp = self.client.request("GET", f"/arb/attachments/{aid}/original",
                                       token=self.tokens["arb-01"])
            self.check(f"最终重启后仲裁不能再取得已结束保全的 {label}（403）",
                       resp.status == 403)

        seal = self.admin("POST", f"/admin/surveys/{SURVEY_ID}/seal")
        self.check("管理员封卷调查", seal.status == 200 and seal.json()["status"] == "sealed")
        # Reuse dispute D-7 (targets A); preservation must now be refused.
        new_pres = self.client.request(
            "POST", "/arb/preservations", token=self.tokens["arb-01"],
            json_body={"attachment_id": self.aidA, "dispute_id": self.dispA,
                       "reason": "封卷后试图补申请保全"})
        self.check("封卷后新保全申请被拒绝（409 SURVEY_SEALED）",
                   new_pres.status == 409 and self.error_code(new_pres) == "SURVEY_SEALED",
                   new_pres.text()[:200])

        # Negative control at HTTP level: unknown token is rejected.
        bad = self.client.request("GET", "/public/index", token="not-a-real-token")
        self.check("伪造令牌访问公开索引返回 401", bad.status == 401)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rerunnable end-to-end demo")
    parser.add_argument("--data-dir", default=str(PROJECT_ROOT / "runs" / "demo"),
                        help="state directory (wiped at start unless --keep-data)")
    parser.add_argument("--port", type=int, default=0, help="server port (0 = free port)")
    parser.add_argument("--keep-data", action="store_true",
                        help="do not wipe the data directory before the run")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    port = args.port or free_port()
    demo = Demo(Path(args.data_dir), port, args.keep_data)
    try:
        return demo.run()
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        print(f"\nDEMO ERROR: {exc}", file=sys.stderr)
        if demo.proc is not None:
            stop_server(demo.proc, demo.log_f)
        return 2


if __name__ == "__main__":
    sys.exit(main())
