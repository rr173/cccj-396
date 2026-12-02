"""Rerunnable end-to-end demonstration of the finance disbursement feature.

Run from the project root:

    bash run_finance_demo.sh
    python -m service.finance_demo                       # fresh runs/finance-demo
    python -m service.finance_demo --data-dir /tmp/fin --port 18081 \
        --channel-port 18091 --keep-data

The script boots TWO real processes against one data directory:

* the existing survey service (``service.server``) with the new ``finance``
  role and ``/finance/...`` routes, sharing ``service.sqlite3`` with the
  attachment features;
* the independently startable persistent mock payout channel
  (``service.channel``) with its own ``channel/channel.sqlite3``.

It then enacts the task's headline story with exact integer-cent ledgers:

Act A (deducted but receipt lost)
  1. finance sets per-subject quotas for two subjects and registers seven
     interview subsidies using the existing survey/respondent identities;
     no attachment is uploaded and none is required;
  2. batch FA-B1 is processed in submission order: the headline payment
     PAY-FA-B1-001 (10000 cents, KJ-TRAFFIC) is debited by the channel but
     its reply is dropped (fault ``lose_reply``) -> finance records it as
     待确认 while the quota hold stays; a larger same-subject item is returned
     individually as INSUFFICIENT_QUOTA; the other items are paid;
  3. batch FA-B2 proves the lost payment's quota cannot be挪用: the starved
     Z item is blocked again while a fitting item and the other subject pay;
     resending FA-B1 returns the original batch result; a confirmed-paid
     correction below paid is rejected;
  4. finance corrects X from 10000 KJ-TRAFFIC to 16000 KJ-LOSS -> correction
     reported 待定 (pending settlement linked to the lost payment);
  5. BOTH processes are restarted; reconciliation recovers the channel
     receipt (verified against the channel's own SQLite file): the old 10000
     is permanently locked to KJ-TRAFFIC, the correction completes, the two
     subject balances are printed and asserted; a separate new batch pays
     the 6000-cent difference on KJ-LOSS;
  6. a concurrent pair of batches for the same interview pays exactly once;
     a quota top-up unblocks the previously starved Z; final ledgers close.

Act B (old payment never deducted, confirmed void)
  the same correction shape is replayed on a second survey with a
  ``blackhole`` old payment (channel has no record; reconciliation explicitly
  keeps it reserved); a competing 95000 item is blocked by the 10000 hold;
  the channel formally confirms the old payment void (and a void attempt on
  the Act A deducted payment is refused 409 -- deducted/void mutex);
  reconciliation settles the correction as void: nothing is charged to the
  old subject and the full 16000 goes to the new subject via a new batch.

A final restart re-checks every balance and the channel ledger, then writes
FINANCE_DEMO_RESULT.json and exits non-zero if any assertion failed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .demo import Client, free_port, stop_server, wait_health

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ADMIN_TOKEN = os.environ.get("FINANCE_DEMO_ADMIN_TOKEN", "finance-demo-admin-2026")
FIN_TOKEN = "fin-demo-token-fin-01"
AGENT_TOKEN = "fin-demo-token-agent-01"
RESP_TOKENS = {f"resp-fin-{i:02d}": f"fin-demo-token-r{i:02d}" for i in range(1, 10)}

SURVEY_A = "SURV-FIN-A"
SURVEY_B = "SURV-FIN-B"
T = "KJ-TRAFFIC"
L = "KJ-LOSS"
T_NAME = "交通补助"
L_NAME = "误工补贴"


def money(cents: int | None) -> str:
    if cents is None:
        return "-"
    return f"¥{cents // 100}.{cents % 100:02d}（{cents} 分）"


class FinanceDemo:
    def __init__(self, data_dir: Path, fin_port: int, ch_port: int, keep_data: bool):
        self.data_dir = data_dir
        self.channel_dir = data_dir / "channel"
        self.fin_port = fin_port
        self.ch_port = ch_port
        self.keep_data = keep_data
        self.client = Client(f"http://127.0.0.1:{fin_port}")
        self.ch = Client(f"http://127.0.0.1:{ch_port}")
        self.fin_proc: subprocess.Popen | None = None
        self.ch_proc: subprocess.Popen | None = None
        self.fin_log = None
        self.ch_log = None
        self.fin_gen = 0
        self.ch_gen = 0
        self.checks: list[dict[str, Any]] = []
        self.passed = 0
        self.failed = 0
        self.ids: dict[str, str] = {}

    # ------------------------------------------------------------- reporting
    def check(self, name: str, condition: bool, detail: str = "") -> bool:
        ok = bool(condition)
        self.checks.append({"name": name, "ok": ok, "detail": str(detail)[:600]})
        if ok:
            self.passed += 1
            print(f"  [PASS] {name}")
        else:
            self.failed += 1
            print(f"  [FAIL] {name} {('- ' + str(detail)) if detail else ''}")
        return ok

    def scene(self, title: str) -> None:
        print("\n" + "=" * 86)
        print(title)
        print("=" * 86)

    def narrate(self, text: str) -> None:
        print(f"\n  >> {text}")

    # ------------------------------------------------------------- processes
    def _fin_log_path(self) -> Path:
        self.fin_gen += 1
        return self.data_dir / f"finance-server-gen-{self.fin_gen}.log"

    def _ch_log_path(self) -> Path:
        self.ch_gen += 1
        return self.data_dir / f"channel-gen-{self.ch_gen}.log"

    def start_channel(self) -> None:
        self.channel_dir.mkdir(parents=True, exist_ok=True)
        self.ch_log = open(self._ch_log_path(), "wb")  # noqa: SIM115
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        self.ch_proc = subprocess.Popen(
            [sys.executable, "-m", "service.channel",
             "--data-dir", str(self.channel_dir), "--host", "127.0.0.1",
             "--port", str(self.ch_port)],
            cwd=str(PROJECT_ROOT), env=env, stdout=self.ch_log, stderr=subprocess.STDOUT)
        wait_health(self.ch, self.ch_proc)
        print(f"  模拟出款渠道已启动: http://127.0.0.1:{self.ch_port} "
              f"(持久化目录 {self.channel_dir})")

    def start_finance(self) -> None:
        self.fin_log = open(self._fin_log_path(), "wb")  # noqa: SIM115
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT)
        env["SURVEY_ADMIN_TOKEN"] = ADMIN_TOKEN
        env["SURVEY_CHANNEL_URL"] = f"http://127.0.0.1:{self.ch_port}"
        self.fin_proc = subprocess.Popen(
            [sys.executable, "-m", "service.server",
             "--data-dir", str(self.data_dir), "--host", "127.0.0.1",
             "--port", str(self.fin_port), "--admin-token", ADMIN_TOKEN,
             "--channel-url", f"http://127.0.0.1:{self.ch_port}"],
            cwd=str(PROJECT_ROOT), env=env, stdout=self.fin_log, stderr=subprocess.STDOUT)
        wait_health(self.client, self.fin_proc)
        print(f"  调查+财务服务已启动: http://127.0.0.1:{self.fin_port} "
              f"(数据目录 {self.data_dir})")

    def stop_all(self) -> None:
        if self.fin_proc is not None:
            stop_server(self.fin_proc, self.fin_log)
            self.fin_proc = None
            self.fin_log = None
        if self.ch_proc is not None:
            stop_server(self.ch_proc, self.ch_log)
            self.ch_proc = None
            self.ch_log = None

    def restart_all(self, label: str) -> None:
        print(f"\n--- 进程重启检查点：{label} ---")
        self.stop_all()
        self.start_channel()
        self.start_finance()
        h = self.client.request("GET", "/health")
        self.check(f"重启后调查/财务服务健康（{label}）", h.status == 200 and h.json().get("ok"))
        hc = self.ch.request("GET", "/health")
        self.check(f"重启后模拟渠道健康且数据目录不变（{label}）",
                   hc.status == 200 and hc.json().get("data_dir") == str(self.channel_dir))

    # ------------------------------------------------------------- HTTP helpers
    def fin(self, method: str, path: str, body: dict | None = None,
            token: str | None = None) -> Any:
        return self.client.request(method, path, token=token or FIN_TOKEN, json_body=body)

    def admin(self, method: str, path: str, body: dict | None = None) -> Any:
        return self.client.request(method, path, token=ADMIN_TOKEN, json_body=body)

    def balances(self, survey: str) -> dict[str, dict]:
        r = self.fin("GET", f"/finance/surveys/{survey}/balances")
        assert r.status == 200, r.text()
        return {b["subject_code"]: b for b in r.json()["balances"]}

    def subsidy(self, sid: str) -> dict:
        r = self.fin("GET", f"/finance/subsidies/{sid}")
        assert r.status == 200, r.text()
        return r.json()

    def channel_payment(self, no: str) -> tuple[int, dict | None]:
        r = self.ch.request("GET", f"/channel/payments/{no}")
        return r.status, (r.json() if r.status == 200 else None)

    def print_balances(self, survey: str, title: str) -> dict[str, dict]:
        bal = self.balances(survey)
        print(f"\n  [{title}] 调查 {survey} 各经费科目余额（整数分）：")
        print(f"    {'科目':<12}{'额度':>12}{'已实付':>12}{'待确认占用':>14}"
              f"{'已承诺合计':>12}{'可用额度':>12}")
        for code, b in bal.items():
            print(f"    {code:<12}{money(b['quota_cents']):>16}"
                  f"{money(b['paid_cents']):>14}{money(b['awaiting_confirmation_cents']):>16}"
                  f"{money(b['committed_cents']):>14}{money(b['available_cents']):>14}")
        return bal

    # ------------------------------------------------------------- main flow
    def run(self) -> int:
        if self.data_dir.exists() and not self.keep_data:
            shutil.rmtree(self.data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        print(f"财务发放端到端演示；数据目录: {self.data_dir}")
        print(f"Python {sys.version.split()[0]}；仅标准库；不访问网络（除本机回环）")
        try:
            self.start_channel()
            self.start_finance()
            self.bootstrap()
            self.scene_quota_registration_and_order()
            self.scene_hold_replay_and_confirmed_correction()
            self.scene_act1_correction_restart_reconcile()
            self.scene_concurrency_topup_and_close_a()
            self.scene_act2_void_branch()
            self.scene_final_restart_and_persistence()
            self.ledger = self._collect_ledger()
        except Exception as exc:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            print(f"\nFINANCE DEMO ERROR: {exc}", file=sys.stderr)
            return 2
        finally:
            self.stop_all()

        ledger = getattr(self, "ledger", {"balances": {}, "finance_payments": [],
                                          "channel_payments": []})
        result = {
            "surveys": {"A": SURVEY_A, "B": SURVEY_B},
            "data_dir": str(self.data_dir),
            "fin_port": self.fin_port, "channel_port": self.ch_port,
            "passed": self.passed, "failed": self.failed,
            "checks": self.checks, "ledger": ledger,
        }
        (self.data_dir / "FINANCE_DEMO_RESULT.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n" + "#" * 86)
        if self.failed == 0:
            print(f"FINANCE DEMO PASSED — {self.passed} checks all succeeded")
            print(f"结果清单: {self.data_dir / 'FINANCE_DEMO_RESULT.json'}")
            print(f"财务库: {self.data_dir / 'service.sqlite3'}")
            print(f"渠道库: {self.channel_dir / 'channel.sqlite3'}")
            return 0
        print(f"FINANCE DEMO FAILED — {self.passed} passed, {self.failed} failed")
        print(f"结果清单: {self.data_dir / 'FINANCE_DEMO_RESULT.json'}")
        return 1

    # ------------------------------------------------------------- bootstrap
    def bootstrap(self) -> None:
        self.scene("准备：沿用现有调查/受访者身份；新增 finance 角色；启动独立持久化模拟渠道")
        for sid, title in [
            (SURVEY_A, "社区调查中心 2026 住户访谈补助（甲：扣成回执丢失与更正）"),
            (SURVEY_B, "社区调查中心 2026 住户访谈补助（乙：旧款作废与同样更正）"),
        ]:
            r = self.admin("POST", "/admin/surveys", {"id": sid, "title": title})
            self.check(f"创建调查 {sid}", r.status == 201 and r.json()["status"] == "open", r.text())

        actors = [("fin-01", "finance", "财务人员 钱会计", FIN_TOKEN),
                  ("agent-fin-01", "agent", "访谈代理 陈", AGENT_TOKEN)]
        for i in range(1, 10):
            actors.append((f"resp-fin-{i:02d}", "respondent",
                           f"受访者 财务演示 {i:02d}", RESP_TOKENS[f"resp-fin-{i:02d}"]))
        for aid, role, name, token in actors:
            r = self.admin("POST", "/admin/actors",
                           {"id": aid, "role": role, "display_name": name, "token": token})
            self.check(f"创建角色 {aid} ({role})", r.status == 201, r.text()[:200])

        # Same HTTP service still hosts the attachment routes.
        old_route = self.client.request("GET", "/public/index")
        self.check("同一服务的既有附件路由仍在（未认证 401）", old_route.status == 401)
        no_token = self.client.request("GET", f"/finance/surveys/{SURVEY_A}/balances")
        self.check("财务接口无令牌 -> 401 UNAUTHORIZED", no_token.status == 401)
        as_agent = self.fin("GET", f"/finance/surveys/{SURVEY_A}/balances", token=AGENT_TOKEN)
        self.check("代理令牌访问财务口 -> 403 ROLE_REQUIRED", as_agent.status == 403
                   and as_agent.json()["error"]["code"] == "ROLE_REQUIRED", as_agent.text()[:200])
        as_resp = self.fin("GET", f"/finance/surveys/{SURVEY_A}/balances",
                            token=RESP_TOKENS["resp-fin-01"])
        self.check("受访者令牌访问财务口 -> 403", as_resp.status == 403)
        as_admin = self.client.request("GET", f"/finance/surveys/{SURVEY_A}/balances",
                                        token=ADMIN_TOKEN)
        self.check("管理员令牌不等于财务角色（财务口严格要求 finance）-> 403",
                   as_admin.status == 403)

        # The headline respondent has NO attachments at all: eligibility is
        # independent of upload / public-authorization state.
        atts = self.client.request("GET", "/respondent/attachments",
                                    token=RESP_TOKENS["resp-fin-01"])
        self.check("X 的受访者名下没有任何附件（附件状态不决定补助资格）",
                    atts.status == 200 and atts.json()["count"] == 0, atts.text()[:200])

        h = self.ch.request("GET", "/health")
        self.check("模拟渠道 /health 正常且为独立进程", h.status == 200
                   and h.json()["service"] == "local-mock-payout-channel")

    # --------------------------------------------- scene 1: quotas + order
    def scene_quota_registration_and_order(self) -> None:
        self.scene("场景 1：按调查设置两个经费科目额度；登记 7 份访谈核定补助；"
                   "批次 FA-B1 按提交顺序争取额度，回执丢失的付款仍占用额度")
        r = self.fin("PUT", f"/finance/surveys/{SURVEY_A}/quotas", {"subjects": [
            {"subject_code": T, "subject_name": T_NAME, "quota_cents": 60000},
            {"subject_code": L, "subject_name": L_NAME, "quota_cents": 200000},
        ], "note": "演示初始额度：交通 ¥600 / 误工 ¥2000"})
        self.check("财务设置 A 调查两个科目额度成功", r.status == 200, r.text()[:300])
        bal = {b["subject_code"]: b for b in r.json()["quotas"]}
        self.check("初始可用额度等于设定额度（60000 / 200000 分）",
                   bal[T]["available_cents"] == 60000 and bal[L]["available_cents"] == 200000)

        registrations = [
            ("X", "resp-fin-01", "INT-A-0001", 10000, T),
            ("Y", "resp-fin-02", "INT-A-0002", 30000, T),
            ("Z", "resp-fin-03", "INT-A-0003", 25000, T),
            ("W", "resp-fin-04", "INT-A-0004", 100000, L),
            ("R", "resp-fin-06", "INT-A-0006", 8000, L),
            ("V", "resp-fin-07", "INT-A-0007", 10000, T),
            ("DUP", "resp-fin-08", "INT-A-0008", 5000, T),
        ]
        for label, rid, ino, total, subj in registrations:
            rr = self.fin("POST", "/finance/subsidies", {
                "survey_id": SURVEY_A, "interview_no": ino, "respondent_id": rid,
                "approved_total_cents": total, "subject_code": subj,
                "note": f"登记 {label} 访谈核定补助"})
            ok = rr.status == 201 and rr.json()["approved_total_cents"] == total
            self.check(f"登记补助 {label}: {ino} / {rid} / {money(total)} / {subj}",
                       ok, rr.text()[:200])
            self.ids[label] = rr.json()["id"]

        # Arm the channel fault for the deterministic first payment of FA-B1.
        arm = self.ch.request("POST", "/control/arm",
                              json_body={"payment_no": "PAY-FA-B1-001",
                                         "fault": "lose_reply"})
        self.check("已在渠道侧武装故障 PAY-FA-B1-001=lose_reply（扣成后丢回执）",
                    arm.status == 200 and arm.json()["fault"] == "lose_reply", arm.text()[:200])

        self.narrate("提交批次 FA-B1，条目顺序 X(10000,T) -> Y(30000,T) -> Z(25000,T) -> W(100000,L)")
        b1 = self.fin("POST", "/finance/batches", {"batch_id": "FA-B1", "survey_id": SURVEY_A,
            "items": [
                {"interview_no": "INT-A-0001", "respondent_id": "resp-fin-01"},
                {"interview_no": "INT-A-0002", "respondent_id": "resp-fin-02"},
                {"interview_no": "INT-A-0003", "respondent_id": "resp-fin-03"},
                {"interview_no": "INT-A-0004", "respondent_id": "resp-fin-04"}]})
        self.check("批次 FA-B1 同步处理完成（HTTP 200）", b1.status == 200, b1.text()[:300])
        items = b1.json()["items"]
        outcomes = [i["outcome"] for i in items]
        self.check("批内按顺序得到：待确认 / 已付 / 额度不足 / 已付",
                   outcomes == ["awaiting_confirmation", "paid",
                                "insufficient_quota", "paid"], str(outcomes))

        x_item, y_item, z_item, w_item = items
        self.check("X 条目：付款号 PAY-FA-B1-001，金额 10000 分，状态待确认（回执丢失）",
                   x_item["payment_no"] == "PAY-FA-B1-001"
                   and x_item["amount_cents"] == 10000
                   and x_item["payment_state"] == "awaiting_confirmation",
                   json.dumps(x_item, ensure_ascii=False)[:300])
        self.check("Y 条目：PAY-FA-B1-002 已实付并带渠道凭据号",
                   y_item["payment_no"] == "PAY-FA-B1-002"
                   and y_item["outcome"] == "paid"
                   and y_item["receipt"]["receipt_id"].startswith("CHR-"),
                   json.dumps(y_item.get("receipt"), ensure_ascii=False)[:200])
        self.check("Z 条目：单独返回 INSUFFICIENT_QUOTA，不生成付款",
                   z_item["outcome"] == "insufficient_quota"
                   and z_item["payment_no"] is None
                   and z_item["detail"]["quota_cents"] == 60000
                   and z_item["detail"]["paid_cents"] == 30000
                   and z_item["detail"]["awaiting_confirmation_cents"] == 10000
                   and z_item["detail"]["available_cents"] == 20000
                   and z_item["detail"]["requested_cents"] == 25000,
                   json.dumps(z_item["detail"], ensure_ascii=False))
        self.check("W 条目：另一科目 KJ-LOSS 的 100000 分正常发放",
                   w_item["outcome"] == "paid" and w_item["subject_code"] == L
                   and w_item["amount_cents"] == 100000)

        status, rec = self.channel_payment("PAY-FA-B1-001")
        self.check("渠道侧核对：PAY-FA-B1-001 实际已扣成（deducted）且凭据金额=10000",
                   status == 200 and rec is not None and rec["status"] == "deducted"
                   and rec["amount_cents"] == 10000
                   and rec["receipt"]["receipt_id"].startswith("CHR-"),
                   json.dumps(rec, ensure_ascii=False)[:300])
        fp = self.fin("GET", "/finance/payments/PAY-FA-B1-001").json()
        self.check("财务侧此时仍为待确认且未保存凭据（回执确实丢失）",
                    fp["state"] == "awaiting_confirmation" and "receipt" not in fp)

        bal = self.print_balances(SURVEY_A, "FA-B1 后")
        self.check("FA-B1 后 T 科目：额度60000 / 已付30000(Y) / 待确认占用10000(X) / 可用20000",
                   bal[T]["quota_cents"] == 60000 and bal[T]["paid_cents"] == 30000
                   and bal[T]["awaiting_confirmation_cents"] == 10000
                   and bal[T]["committed_cents"] == 40000
                   and bal[T]["available_cents"] == 20000)
        self.check("FA-B1 后 L 科目：已付 W=100000，可用 100000",
                   bal[L]["paid_cents"] == 100000 and bal[L]["available_cents"] == 100000)

    # ----------------------------- scene 2: hold, replay, confirmed correction
    def scene_hold_replay_and_confirmed_correction(self) -> None:
        self.scene("场景 2：失联笔额度不可挪用（Z 再被拦、合额度的 V 与另一科目 R 可发）；"
                   "重发同批返回原结果；已实付补助的更正下限规则")
        self.narrate("提交批次 FA-B2，顺序 Z(25000,T) -> V(10000,T) -> R(8000,L)")
        b2 = self.fin("POST", "/finance/batches", {"batch_id": "FA-B2", "survey_id": SURVEY_A,
            "items": [
                {"interview_no": "INT-A-0003", "respondent_id": "resp-fin-03"},
                {"interview_no": "INT-A-0007", "respondent_id": "resp-fin-07"},
                {"interview_no": "INT-A-0006", "respondent_id": "resp-fin-06"}]})
        self.check("FA-B2 处理完成", b2.status == 200, b2.text()[:200])
        i2 = b2.json()["items"]
        self.check("FA-B2 结果：Z 仍额度不足 / V 已付 / R 已付",
                   [i["outcome"] for i in i2] ==
                   ["insufficient_quota", "paid", "paid"], str([i["outcome"] for i in i2]))
        z2, v, r = i2
        self.check("Z 再次被拦时可用额度仍是 20000（X 的 10000 仍可能扣款，不能挪用）",
                   z2["detail"]["available_cents"] == 20000,
                   json.dumps(z2["detail"], ensure_ascii=False))
        self.check("V 的 10000 恰好使用剩余可用额度并发放（PAY-FA-B2-002）",
                   v["payment_no"] == "PAY-FA-B2-002" and v["amount_cents"] == 10000
                   and v["outcome"] == "paid")
        self.check("R 在 L 科目发放 8000（其他访谈不受 X 失联影响）",
                   r["payment_no"] == "PAY-FA-B2-003" and r["amount_cents"] == 8000
                   and r["subject_code"] == L and r["outcome"] == "paid")
        bal = self.print_balances(SURVEY_A, "FA-B2 后")
        self.check("FA-B2 后 T：已付 40000(Y+V) + 待确认 10000(X) = 承诺 50000，可用 10000",
                   bal[T]["paid_cents"] == 40000
                   and bal[T]["awaiting_confirmation_cents"] == 10000
                   and bal[T]["available_cents"] == 10000)
        self.check("FA-B2 后 L：已付 108000(W+R)，可用 92000",
                   bal[L]["paid_cents"] == 108000 and bal[L]["available_cents"] == 92000)

        self.narrate("用相同 batch_id=FA-B1 与相同条目重发同一批次")
        replay = self.fin("POST", "/finance/batches", {"batch_id": "FA-B1", "survey_id": SURVEY_A,
            "items": [
                {"interview_no": "INT-A-0001", "respondent_id": "resp-fin-01"},
                {"interview_no": "INT-A-0002", "respondent_id": "resp-fin-02"},
                {"interview_no": "INT-A-0003", "respondent_id": "resp-fin-03"},
                {"interview_no": "INT-A-0004", "respondent_id": "resp-fin-04"}]})
        self.check("重发 FA-B1 返回原批结果且标记 replayed=true",
                   replay.status == 200 and replay.json()["replayed"] is True
                   and [i["outcome"] for i in replay.json()["items"]] ==
                   ["awaiting_confirmation", "paid", "insufficient_quota", "paid"])
        self.check("重放结果中的付款编号与原批完全一致",
                   [i.get("payment_no") for i in replay.json()["items"]
                    if i.get("payment_no")] ==
                   ["PAY-FA-B1-001", "PAY-FA-B1-002", "PAY-FA-B1-004"])
        fpays = self.fin("GET", f"/finance/payments?survey_id={SURVEY_A}").json()["payments"]
        cpays = self.ch.request("GET", "/channel/payments").json()["payments"]
        self.check("重放没有产生新付款（财务库 A 共 5 笔付款；渠道共 5 条记录）",
                   len(fpays) == 5 and len([p for p in cpays
                                            if p["payment_no"].startswith("PAY-FA-")]) == 5,
                   f"finance={len(fpays)} channel-A={len(cpays)}")
        mismatch = self.fin("POST", "/finance/batches", {"batch_id": "FA-B1",
            "survey_id": SURVEY_A,
            "items": [{"interview_no": "INT-A-0002", "respondent_id": "resp-fin-02"}]})
        self.check("同 batch_id 但条目不同 -> 409 BATCH_ID_PAYLOAD_MISMATCH",
                   mismatch.status == 409
                   and mismatch.json()["error"]["code"] == "BATCH_ID_PAYLOAD_MISMATCH",
                   mismatch.text()[:200])

        self.narrate("Y 已实付 30000 分；财务把 Y 总额更正为 35000（同科目），立即生效并另提批次补差额")
        cy = self.fin("POST", f"/finance/subsidies/{self.ids['Y']}/corrections", {
            "approved_total_cents": 35000, "subject_code": T,
            "note": "Y 核定总额 300->350 元（同科目）"})
        self.check("Y 的更正（无未决付款）立即完成，版本 1->2",
                   cy.status == 200 and cy.json()["correction_status"] == "completed"
                   and cy.json()["current_revision_no"] == 2
                   and cy.json()["approved_total_cents"] == 35000, cy.text()[:200])
        by = self.fin("POST", "/finance/batches", {"batch_id": "FA-BY", "survey_id": SURVEY_A,
            "items": [{"interview_no": "INT-A-0002", "respondent_id": "resp-fin-02"}]})
        yi = by.json()["items"][0]
        self.check("FA-BY 按更正差额补发 5000 分（同科目 T）并已付",
                   yi["outcome"] == "paid" and yi["amount_cents"] == 5000
                   and yi["subject_code"] == T and yi["payment_no"] == "PAY-FA-BY-001",
                   by.text()[:200])
        # Y is now fully paid at 35000; a correction below actual paid is refused.
        bad = self.fin("POST", f"/finance/subsidies/{self.ids['Y']}/corrections", {
            "approved_total_cents": 30000, "subject_code": T})
        self.check("更正后总额低于实际已付（30000<35000）-> 409 CORRECTED_TOTAL_BELOW_PAID",
                   bad.status == 409
                   and bad.json()["error"]["code"] == "CORRECTED_TOTAL_BELOW_PAID"
                   and bad.json()["error"]["details"]["confirmed_paid_cents"] == 35000,
                   bad.text()[:250])
        ydetail = self.subsidy(self.ids["Y"])
        self.check("被拒绝的更正不改变当前生效版本（仍为 v2 / 35000）",
                   ydetail["current_revision_no"] == 2 and ydetail["approved_total_cents"] == 35000)
        bal = self.balances(SURVEY_A)
        self.check("Y 补差后 T：已付 45000(Y 300+5、V 10)，X 待确认 10000，可用 5000",
                   bal[T]["paid_cents"] == 45000
                   and bal[T]["awaiting_confirmation_cents"] == 10000
                   and bal[T]["available_cents"] == 5000)

    # ----------------------------- scene 3: act 1 correction + restart settle
    def scene_act1_correction_restart_reconcile(self) -> None:
        self.scene("场景 3（题目指定主剧情）：X 更正总额与科目 -> 更正待定；"
                   "重启财务服务与渠道；对账找回回执 -> 旧款永久记原科目、更正完成；新批次付新科目差额")
        self.narrate("财务将 X 从 10000 分 / KJ-TRAFFIC 更正为 16000 分 / KJ-LOSS；"
                     "旧付款 PAY-FA-B1-001 仍在等待渠道确认")
        cx = self.fin("POST", f"/finance/subsidies/{self.ids['X']}/corrections", {
            "approved_total_cents": 16000, "subject_code": L,
            "note": "X 访谈核定更正：交通补助 100 元改为误工补贴 160 元；旧款待渠道确认"})
        self.check("X 更正已登记但状态为 pending_confirmation（允许先报告更正待定）",
                   cx.status == 200 and cx.json()["correction_status"] == "pending_confirmation"
                   and cx.json()["current_revision_no"] == 1
                   and cx.json()["settlements"][-1]["status"] == "pending"
                   and cx.json()["settlements"][-1]["payment_nos"] == ["PAY-FA-B1-001"],
                   cx.text()[:400])

        self.restart_all("甲剧情：更正待定之后、对账之前（财务服务 + 模拟渠道双双重启）")

        self.narrate("重启后财务对失联付款发起对账：GET 渠道按付款编号查询凭据")
        rec = self.fin("POST", "/finance/payments/PAY-FA-B1-001/reconcile")
        self.check("对账返回 resolved=true / channel_status=deducted",
                   rec.status == 200 and rec.json()["resolved"] is True
                   and rec.json()["channel_status"] == "deducted", rec.text()[:300])
        settle = rec.json()["settlements"][0]
        self.check("旧付款扣成 -> 更正结算 completed：已付 10000 ≤ 新总额 16000，新科目 L",
                   settle["status"] == "completed" and settle["paid_cents"] == 10000
                   and settle["corrected_total_cents"] == 16000
                   and settle["new_subject_code"] == L, json.dumps(settle, ensure_ascii=False))

        xd = self.subsidy(self.ids["X"])
        self.check("X 当前生效版本推进到 v2：16000 分 / KJ-LOSS",
                   xd["current_revision_no"] == 2 and xd["approved_total_cents"] == 16000
                   and xd["subject_code"] == L)
        old_p = self.fin("GET", "/finance/payments/PAY-FA-B1-001").json()
        self.check("旧付款永久记在原科目 KJ-TRAFFIC，状态 paid 且保存渠道凭据",
                   old_p["subject_code"] == T and old_p["state"] == "paid"
                   and old_p["amount_cents"] == 10000 and old_p["channel_receipt_id"],
                   json.dumps({k: old_p.get(k) for k in
                               ("subject_code", "state", "amount_cents",
                                "channel_receipt_id")}, ensure_ascii=False))
        status, ch_rec = self.channel_payment("PAY-FA-B1-001")
        self.check("重启后渠道仍可按编号查到同一扣款凭据，且凭据号与财务保存的一致",
                   status == 200 and ch_rec is not None
                   and ch_rec["receipt"]["receipt_id"] == old_p["channel_receipt_id"]
                   and ch_rec["status"] == "deducted")

        # Directly inspect the channel's persistent SQLite file (independent
        # proof that the channel ledger survived its own restart).
        db = sqlite3.connect(str(self.channel_dir / "channel.sqlite3"), timeout=10)
        try:
            row = db.execute(
                "SELECT status, COUNT(*), COALESCE(SUM(amount_cents),0) "
                "FROM channel_payments GROUP BY status").fetchall()
            xrow = db.execute(
                "SELECT status, amount_cents FROM channel_payments "
                "WHERE payment_no='PAY-FA-B1-001'").fetchone()
        finally:
            db.close()
        self.check("渠道 SQLite 文件持久化：PAY-FA-B1-001=deducted/10000；"
                   f"全渠道状态汇总 {row}",
                   xrow == ("deducted", 10000) and any(s == "deducted" for s, _, _ in row),
                   f"xrow={xrow} groups={row}")

        bal = self.print_balances(SURVEY_A, "重启对账 + 更正完成后（付差额批次之前）")
        self.check("【重启核对·科目一 KJ-TRAFFIC】额度60000；已实付 55000"
                   "（X旧款10000+Y30000+V10000+Y补差5000）；待确认 0；可用 5000",
                   bal[T]["quota_cents"] == 60000 and bal[T]["paid_cents"] == 55000
                   and bal[T]["awaiting_confirmation_cents"] == 0
                   and bal[T]["available_cents"] == 5000,
                   json.dumps(bal[T], ensure_ascii=False))
        self.check("【重启核对·科目二 KJ-LOSS】额度200000；已实付 108000(W100000+R8000)；可用 92000；"
                   "X 的更正差额 6000 仍为待发",
                   bal[L]["paid_cents"] == 108000 and bal[L]["available_cents"] == 92000)
        self.check("X 的待发差额 = 16000 - 已实付10000 = 6000 分（按新科目走）",
                   xd["unpaid_difference_cents"] == 6000 and xd["payable_now_cents"] == 6000)

        self.narrate("按更正后的差额另提批次 FA-B3（不是重发 FA-B1）：6000 分走新科目 KJ-LOSS")
        b3 = self.fin("POST", "/finance/batches", {"batch_id": "FA-B3", "survey_id": SURVEY_A,
            "items": [{"interview_no": "INT-A-0001", "respondent_id": "resp-fin-01"}]})
        i3 = b3.json()["items"][0]
        self.check("FA-B3：X 更正差额 6000 分在 KJ-LOSS 已付（PAY-FA-B3-001）",
                   i3["outcome"] == "paid" and i3["amount_cents"] == 6000
                   and i3["subject_code"] == L and i3["payment_no"] == "PAY-FA-B3-001",
                   b3.text()[:250])
        xd2 = self.subsidy(self.ids["X"])
        self.check("X 累计实付 16000 = 更正后总额（10000 原科目 + 6000 新科目）",
                   xd2["paid_cents"] == 16000 and xd2["payable_now_cents"] == 0)
        bal = self.balances(SURVEY_A)
        self.check("FA-B3 后 L 科目已付 114000，可用 86000；T 科目保持 55000/可用5000",
                   bal[L]["paid_cents"] == 114000 and bal[L]["available_cents"] == 86000
                   and bal[T]["paid_cents"] == 55000 and bal[T]["available_cents"] == 5000)

    # ----------------------------- scene 4: concurrency, top-up, close A
    def scene_concurrency_topup_and_close_a(self) -> None:
        self.scene("场景 4：同一访谈并发两个批次只付一次；额度追加后补发被拦的 Z；A 调查全部结清")
        self.narrate("两个线程同时提交批次 FA-CC-1 / FA-CC-2，都只含同一访谈 DUP（5000 分 T）")
        bodies = [
            ("FA-CC-1", [{"interview_no": "INT-A-0008", "respondent_id": "resp-fin-08"}]),
            ("FA-CC-2", [{"interview_no": "INT-A-0008", "respondent_id": "resp-fin-08"}]),
        ]

        def post(item: tuple[str, list]) -> dict:
            bid, its = item
            r = self.fin("POST", "/finance/batches", {"batch_id": bid,
                                                       "survey_id": SURVEY_A, "items": its})
            return r.json()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(post, bodies))
        outcomes = sorted(r["items"][0]["outcome"] for r in results)
        self.check("并发结果恰好一个 paid、一个 no_payable_balance（无多付）",
                   outcomes == ["no_payable_balance", "paid"], str(outcomes))
        dup = self.subsidy(self.ids["DUP"])
        self.check("DUP 在财务库只有 1 笔付款且为 5000 分 paid",
                   len(dup["payments"]) == 1 and dup["payments"][0]["amount_cents"] == 5000
                   and dup["payments"][0]["state"] == "paid",
                   json.dumps([(p["payment_no"], p["state"]) for p in dup["payments"]]))
        for no in ("PAY-FA-CC-1-001", "PAY-FA-CC-2-001"):
            status, rec = self.channel_payment(no)
            if no == dup["payments"][0]["payment_no"]:
                self.check(f"渠道侧 {no} 有且仅有一笔扣款凭据", status == 200
                           and rec["status"] == "deducted")
            else:
                self.check(f"渠道侧 {no} 从未收到请求（404）——并发落败条目未发起渠道扣款",
                           status == 404)
        bal = self.balances(SURVEY_A)
        self.check("并发后 T 科目已付 60000（55000+DUP5000），额度 60000 恰好占满、可用 0",
                   bal[T]["paid_cents"] == 60000 and bal[T]["available_cents"] == 0)

        self.narrate("财务追加 T 科目额度 60000 -> 90000（额度可更正/追加，留版本事件）")
        rq = self.fin("PUT", f"/finance/surveys/{SURVEY_A}/quotas", {"subjects": [
            {"subject_code": T, "subject_name": T_NAME, "quota_cents": 90000},
            {"subject_code": L, "subject_name": L_NAME, "quota_cents": 200000},
        ]})
        self.check("T 额度追加到 90000（version=2）；L 额度未变故不升版",
                   rq.status == 200
                   and next(b for b in rq.json()["quotas"] if b["subject_code"] == T)["version"] == 2
                   and next(b for b in rq.json()["quotas"] if b["subject_code"] == L)["version"] == 1)
        bal = self.balances(SURVEY_A)
        self.check("追加后 T 可用额度 = 90000 - 60000 = 30000", bal[T]["available_cents"] == 30000)

        b4 = self.fin("POST", "/finance/batches", {"batch_id": "FA-B4", "survey_id": SURVEY_A,
            "items": [{"interview_no": "INT-A-0003", "respondent_id": "resp-fin-03"}]})
        zi = b4.json()["items"][0]
        self.check("Z 按原核定 25000 分补发成功（PAY-FA-B4-001，T）",
                   zi["outcome"] == "paid" and zi["amount_cents"] == 25000
                   and zi["payment_no"] == "PAY-FA-B4-001", b4.text()[:250])

        bal = self.print_balances(SURVEY_A, "A 调查全部结清后")
        self.check("A 终态 T：额度90000 / 已付85000 / 可用5000",
                   bal[T]["quota_cents"] == 90000 and bal[T]["paid_cents"] == 85000
                   and bal[T]["available_cents"] == 5000)
        self.check("A 终态 L：额度200000 / 已付114000 / 可用86000",
                   bal[L]["paid_cents"] == 114000 and bal[L]["available_cents"] == 86000)
        expected_paid = {"X": 16000, "Y": 35000, "Z": 25000, "W": 100000,
                         "R": 8000, "V": 10000, "DUP": 5000}
        for label, total in expected_paid.items():
            d = self.subsidy(self.ids[label])
            self.check(f"A 调查 {label} 累计实付 {money(total)} = 当前核定总额（全部结清）",
                       d["paid_cents"] == total and d["payable_now_cents"] == 0,
                       f"paid={d['paid_cents']} approved={d['approved_total_cents']}")

    # ----------------------------- scene 5: act 2 void branch
    def scene_act2_void_branch(self) -> None:
        self.scene("场景 5（题目要求对照）：同样的更正，但旧付款未扣款且被渠道确认为作废——"
                   "更正如何结算")
        r = self.fin("PUT", f"/finance/surveys/{SURVEY_B}/quotas", {"subjects": [
            {"subject_code": T, "subject_name": T_NAME, "quota_cents": 100000},
            {"subject_code": L, "subject_name": L_NAME, "quota_cents": 200000},
        ]})
        self.check("设置 B 调查两个科目额度（T=100000, L=200000）", r.status == 200)
        q = self.fin("POST", "/finance/subsidies", {
            "survey_id": SURVEY_B, "interview_no": "INT-B-0005", "respondent_id": "resp-fin-05",
            "approved_total_cents": 10000, "subject_code": T})
        u = self.fin("POST", "/finance/subsidies", {
            "survey_id": SURVEY_B, "interview_no": "INT-B-0009", "respondent_id": "resp-fin-09",
            "approved_total_cents": 95000, "subject_code": T})
        self.check("登记 Q(10000,T) 与 U(95000,T)", q.status == 201 and u.status == 201,
                   q.text()[:150])
        self.ids["Q"] = q.json()["id"]
        self.ids["U"] = u.json()["id"]

        arm = self.ch.request("POST", "/control/arm",
                              json_body={"payment_no": "PAY-FB-B1-001", "fault": "blackhole"})
        self.check("武装 PAY-FB-B1-001=blackhole（请求未在渠道留下记录即丢回执）",
                   arm.status == 200)
        bq = self.fin("POST", "/finance/batches", {"batch_id": "FB-B1", "survey_id": SURVEY_B,
            "items": [{"interview_no": "INT-B-0005", "respondent_id": "resp-fin-05"}]})
        qi = bq.json()["items"][0]
        self.check("Q 的旧付款在财务侧为待确认 PAY-FB-B1-001",
                   qi["outcome"] == "awaiting_confirmation"
                   and qi["payment_no"] == "PAY-FB-B1-001")
        status, rec = self.channel_payment("PAY-FB-B1-001")
        self.check("渠道没有该付款记录（404）", status == 404 and rec is None)
        rr = self.fin("POST", "/finance/payments/PAY-FB-B1-001/reconcile").json()
        self.check("财务对账把 CHANNEL_NO_RECORD 解释为“仍可能收到请求”，保持待确认、继续占额度",
                   rr["resolved"] is False and rr["reason"] == "CHANNEL_NO_RECORD"
                   and self.fin("GET", "/finance/payments/PAY-FB-B1-001").json()["state"]
                   == "awaiting_confirmation", json.dumps(rr, ensure_ascii=False)[:250])
        bal = self.print_balances(SURVEY_B, "Q 旧款失联后")
        self.check("B 的 T 科目被 Q 的 10000 待确认占用：可用 90000",
                   bal[T]["awaiting_confirmation_cents"] == 10000
                   and bal[T]["available_cents"] == 90000)

        bu = self.fin("POST", "/finance/batches", {"batch_id": "FB-B2", "survey_id": SURVEY_B,
            "items": [{"interview_no": "INT-B-0009", "respondent_id": "resp-fin-09"}]})
        ui = bu.json()["items"][0]
        self.check("U 要 95000 但可用仅 90000（若 Q 未占用本可放下 95000）-> 单独额度不足",
                   ui["outcome"] == "insufficient_quota"
                   and ui["detail"]["available_cents"] == 90000
                   and ui["detail"]["requested_cents"] == 95000,
                   json.dumps(ui["detail"], ensure_ascii=False))

        self.narrate("对 Q 做与甲剧情相同形状的更正：10000/T -> 16000/L（更正待定）")
        cq = self.fin("POST", f"/finance/subsidies/{self.ids['Q']}/corrections", {
            "approved_total_cents": 16000, "subject_code": L,
            "note": "乙剧情同样更正；旧款等待作废/扣款结论"})
        self.check("Q 更正登记为 pending_confirmation，结算链接旧付款",
                   cq.json()["correction_status"] == "pending_confirmation"
                   and cq.json()["settlements"][-1]["payment_nos"] == ["PAY-FB-B1-001"])

        self.narrate("渠道侧确认作废：先验证互斥——对甲剧情已扣成的 PAY-FA-B1-001 尝试作废必须被拒")
        mutex = self.ch.request("POST", "/control/payments/PAY-FA-B1-001/void",
                                 json_body={"reason": "误操作作废已扣款"})
        self.check("已扣款与作废互斥：对 deducted 付款确认作废 -> 409 CHANNEL_ALREADY_DEDUCTED",
                   mutex.status == 409
                   and mutex.json()["error"]["code"] == "CHANNEL_ALREADY_DEDUCTED",
                   mutex.text()[:200])
        voidr = self.ch.request("POST", "/control/payments/PAY-FB-B1-001/void",
                                 json_body={"reason": "渠道隔日清算确认该编号从未扣款，正式作废"})
        self.check("渠道对 PAY-FB-B1-001 确认作废（生成 void 凭据）",
                   voidr.status == 200 and voidr.json()["status"] == "void"
                   and voidr.json()["receipt"]["status"] == "void", voidr.text()[:250])
        # Idempotent void confirmation.
        voidr2 = self.ch.request("POST", "/control/payments/PAY-FB-B1-001/void",
                                   json_body={"reason": "重复确认"})
        self.check("作废确认幂等（第二次仍为同一 void 记录）",
                   voidr2.status == 200 and voidr2.json()["status"] == "void"
                   and voidr2.json().get("idempotent") is True)

        rr2 = self.fin("POST", "/finance/payments/PAY-FB-B1-001/reconcile")
        rj = rr2.json()
        self.check("财务对账读取作废结论：payment=voided，更正结算 completed",
                   rr2.status == 200 and rj["resolved"] is True
                   and rj["channel_status"] == "void"
                   and rj["settlements"][0]["status"] == "completed", rr2.text()[:300])
        qd = self.subsidy(self.ids["Q"])
        self.check("Q 更正生效 v2=16000/L；旧付款记为 voided（实付 0、作废 10000）",
                   qd["current_revision_no"] == 2 and qd["approved_total_cents"] == 16000
                   and qd["subject_code"] == L and qd["paid_cents"] == 0
                   and qd["voided_cents"] == 10000)
        bal = self.print_balances(SURVEY_B, "Q 旧款作废结算后")
        self.check("作废释放额度：B 的 T 科目承诺归零、可用恢复 100000",
                   bal[T]["committed_cents"] == 0 and bal[T]["available_cents"] == 100000)
        self.check("B 的 L 科目此时仍为 0", bal[L]["paid_cents"] == 0)

        self.narrate("作废分支的结算：旧款未扣、不占原科目；更正后的全额 16000 按新科目 L 另提批次发放")
        bq2 = self.fin("POST", "/finance/batches", {"batch_id": "FB-B3", "survey_id": SURVEY_B,
            "items": [{"interview_no": "INT-B-0005", "respondent_id": "resp-fin-05"}]})
        q2 = bq2.json()["items"][0]
        self.check("FB-B3：Q 全额更正差额 16000 在 L 已付（PAY-FB-B3-001）",
                   q2["outcome"] == "paid" and q2["amount_cents"] == 16000
                   and q2["subject_code"] == L and q2["payment_no"] == "PAY-FB-B3-001",
                   bq2.text()[:250])
        bu2 = self.fin("POST", "/finance/batches", {"batch_id": "FB-B4", "survey_id": SURVEY_B,
            "items": [{"interview_no": "INT-B-0009", "respondent_id": "resp-fin-09"}]})
        u2 = bu2.json()["items"][0]
        self.check("占用释放后 U 的 95000 在 T 成功发放（PAY-FB-B4-001）",
                   u2["outcome"] == "paid" and u2["amount_cents"] == 95000
                   and u2["payment_no"] == "PAY-FB-B4-001", bu2.text()[:250])
        qd2 = self.subsidy(self.ids["Q"])
        q_pays = [(p["payment_no"], p["subject_code"], p["state"], p["amount_cents"])
                  for p in qd2["payments"]]
        self.check("Q 的最终资金轨迹：旧 10000/T 已作废 + 新 16000/L 已付；原科目无实际出款",
                   qd2["paid_cents"] == 16000 and qd2["voided_cents"] == 10000
                   and ("PAY-FB-B1-001", T, "voided", 10000) in q_pays
                   and ("PAY-FB-B3-001", L, "paid", 16000) in q_pays,
                   json.dumps(q_pays, ensure_ascii=False))
        bal = self.print_balances(SURVEY_B, "B 调查全部结算后")
        self.check("B 终态 T：额度100000 / 已付95000(U) / 可用5000（Q 旧款作废不计）",
                   bal[T]["paid_cents"] == 95000 and bal[T]["available_cents"] == 5000)
        self.check("B 终态 L：额度200000 / 已付16000(Q 更正全额) / 可用184000",
                   bal[L]["paid_cents"] == 16000 and bal[L]["available_cents"] == 184000)

    # ----------------------------- scene 6: final restart + ledger
    def scene_final_restart_and_persistence(self) -> None:
        self.scene("场景 6：最终重启两个进程；API 余额与渠道台账复核；汇总持久化产物")
        self.restart_all("最终持久化复核")
        bal_a = self.print_balances(SURVEY_A, "最终重启后 A（API 实时读取）")
        bal_b = self.print_balances(SURVEY_B, "最终重启后 B（API 实时读取）")
        self.check("最终重启后 A 余额不变：T 85000/可用5000；L 114000/可用86000",
                   bal_a[T]["paid_cents"] == 85000 and bal_a[T]["available_cents"] == 5000
                   and bal_a[L]["paid_cents"] == 114000 and bal_a[L]["available_cents"] == 86000)
        self.check("最终重启后 B 余额不变：T 95000/可用5000；L 16000/可用184000",
                   bal_b[T]["paid_cents"] == 95000 and bal_b[T]["available_cents"] == 5000
                   and bal_b[L]["paid_cents"] == 16000 and bal_b[L]["available_cents"] == 184000)

        payments = self.fin("GET", "/finance/payments").json()["payments"]
        states: dict[str, int] = {}
        for p in payments:
            states[p["state"]] = states.get(p["state"], 0) + 1
        self.check(f"财务付款台账共 {len(payments)} 笔，状态分布 {states}（期望 paid=11, voided=1, "
                   "awaiting=0）",
                   len(payments) == 12 and states == {"paid": 11, "voided": 1}, str(states))

        ch_pays = self.ch.request("GET", "/channel/payments").json()["payments"]
        ch_states: dict[str, int] = {}
        for p in ch_pays:
            ch_states[p["status"]] = ch_states.get(p["status"], 0) + 1
        self.check(f"渠道台账共 {len(ch_pays)} 条记录，状态分布 {ch_states}（期望 deducted=11, void=1）",
                   len(ch_pays) == 12 and ch_states == {"deducted": 11, "void": 1}, str(ch_states))

        # Cross-check every paid finance payment has a matching channel
        # deducted receipt with identical amount; the one voided finance
        # payment matches the channel void record.
        mismatches = []
        for p in payments:
            status, rec = self.channel_payment(p["payment_no"])
            if p["state"] == "paid":
                if status != 200 or rec is None or rec["status"] != "deducted" \
                        or rec["amount_cents"] != p["amount_cents"] \
                        or rec["receipt"]["receipt_id"] != p["channel_receipt_id"]:
                    mismatches.append(p["payment_no"])
            elif p["state"] == "voided":
                if status != 200 or rec is None or rec["status"] != "void":
                    mismatches.append(p["payment_no"])
        self.check("逐笔交叉核对：财务 paid↔渠道 deducted 凭据/金额/凭据号一致；"
                   "财务 voided↔渠道 void 一致", not mismatches, str(mismatches))

        db = sqlite3.connect(str(self.channel_dir / "channel.sqlite3"), timeout=10)
        try:
            n = db.execute("SELECT COUNT(*) FROM channel_payments").fetchone()[0]
            armed = db.execute("SELECT COUNT(*) FROM channel_fault_arms").fetchone()[0]
        finally:
            db.close()
        self.check("渠道 SQLite 文件独立持久化（12 条付款记录、故障武装表保留）", n == 12 and armed >= 2)

        batches = self.fin("GET", "/finance/batches").json()["batches"]
        self.check(f"财务批次台账保留 {len(batches)} 个批次（重放的 FA-B1 与冲突重提都只对应同一批次行）",
                   len({b["batch_id"] for b in batches}) == len(batches) == 11,
                   json.dumps([b["batch_id"] for b in batches], ensure_ascii=False))

    def _collect_ledger(self) -> dict[str, Any]:
        def bal(survey: str) -> list[dict]:
            try:
                return self.balances(survey)
            except Exception:  # noqa: BLE001
                return []
        try:
            payments = self.fin("GET", "/finance/payments").json()["payments"]
        except Exception:  # noqa: BLE001
            payments = []
        try:
            channel = self.ch.request("GET", "/channel/payments").json()["payments"]
        except Exception:  # noqa: BLE001
            channel = []
        return {
            "balances": {SURVEY_A: bal(SURVEY_A), SURVEY_B: bal(SURVEY_B)},
            "finance_payments": [
                {k: p.get(k) for k in ("payment_no", "batch_id", "survey_id",
                                       "interview_no", "respondent_id", "subject_code",
                                       "amount_cents", "state", "channel_receipt_id")}
                for p in payments],
            "channel_payments": [
                {"payment_no": p.get("payment_no"), "status": p.get("status"),
                 "amount_cents": p.get("amount_cents")} for p in channel],
        }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Rerunnable finance disbursement demo")
    parser.add_argument("--data-dir", default=str(PROJECT_ROOT / "runs" / "finance-demo"))
    parser.add_argument("--port", type=int, default=0, help="finance service port (0 = free)")
    parser.add_argument("--channel-port", type=int, default=0,
                        help="mock channel port (0 = free)")
    parser.add_argument("--keep-data", action="store_true",
                        help="do not wipe the data directory before the run")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    fin_port = args.port or free_port()
    ch_port = args.channel_port or free_port()
    demo = FinanceDemo(Path(args.data_dir), fin_port, ch_port, args.keep_data)
    return demo.run()


if __name__ == "__main__":
    sys.exit(main())
