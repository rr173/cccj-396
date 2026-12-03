# 社区调查服务：附件上传访问 + 访谈补助财务发放 + 二选一问题分组发布隐私审查 + 入户访谈日排班（可复跑）

一个**仅依赖 Python 3.10+ 标准库**的社区调查中心本地服务：在原有附件断线采集、
断点续传、受访者授权/撤回、争议保全、公开索引失效与清理留存能力，以及**访谈
参与补助的财务发放功能**之上，新增**二选一问题（0 反对 / 1 赞成）分组统计的
发布隐私审查**——管理员登记问题与参与名单，受访者提交带版本标识的答复并可撤回
重答，管理员按发布编号请求分组发布；服务把拟发布记录叠加到本调查全部已发布记录
上，用 0-1 约束可行性求解证明每个答复版本仍可独立取 0 和取 1，只有不会让外界
据此确定任何个人答案时才公布精确赞成票数，否则拒绝并返回导致拒绝的强制版本。

- 技术栈：`http.server.ThreadingHTTPServer` + SQLite（WAL）+ 本地文件存储；
  附件、财务、投票三个域共用同一个 `service.sqlite3` 与调查/受访者身份；模拟
  出款渠道是独立进程、独立 `channel.sqlite3`
- 附件一键演示：`bash run_demo.sh`（约 10–20 秒，95 项断言全部通过）
- **财务一键演示（题目指定剧情，118 项断言）**：`bash run_finance_demo.sh`
- **投票发布审查一键演示（约 120 人 / 20 片区重叠分组连续发布 + 跨片区发布，68 项断言）**：
  `bash run_ballot_demo.sh`（约 5 秒）
- 单元/接口测试：`bash run_tests.sh`（113 个测试用例：附件 11 + 渠道 7 + 财务存储 13 +
  财务 HTTP 3 + 隐私求解器 10 + 投票存储 19 + 投票 HTTP 7 + 排程引擎 16 +
  排班存储 20 + 排班 HTTP 6）
- 附件手工 curl 走查：`bash scripts/curl_walkthrough.sh`
- 财务手工 curl 走查：`bash scripts/finance_curl_walkthrough.sh`
- 投票发布审查手工 curl 走查：`bash scripts/ballot_curl_walkthrough.sh`
- 日排班手工 curl 走查：`bash scripts/scheduling_curl_walkthrough.sh`
- **日排班一键演示（口译员改班重排 + 跨片区赶不上的安排，81 项断言）**：
  `bash run_scheduling_demo.sh`

---

## 1. 题目规则 → 实现与演示位置

| 题目要求 | 实现位置 | 演示/测试证据 |
|---|---|---|
| 多个访谈代理用断线设备采集，可继续补传已开始的附件 | `service/store.py` `init_upload/put_chunk/complete_upload`（分块、序号、大小/哈希校验、同块重传幂等）；`service/server.py` `/agent/uploads/...` | 演示场景 1：A/B 先只传 chunk 0，撤回后同代理补传剩余 8 块；`tests/test_store.py::test_chunk_reupload_is_idempotent_and_hash_checked` |
| 受访者可更正某项授权 | `Store.set_authorization(scope=public→restricted)`，`authorization_events` 保留 created/granted/corrected 版本轨迹 | 演示场景 4：E 授权 public 后更正为 restricted，版本 1→2 |
| 受访者按附件撤回 | `Store.withdraw`（置 `withdrawn_at`、授权置 `revoked`、立即移出公开索引），幂等 | 演示场景 1/2 中 A/B/C/D 各自经本人令牌撤回；`demo-transcript.txt` |
| 仲裁员封卷前对具体证据申请保全 | `Store.create_preservation`：校验调查 `open`、争议存在且 `disputes.target_attachment_id == 附件id`、同一调查 | 演示 D-7→A、D-9→C；封卷后申请返回 `409 SURVEY_SEALED`（场景 5）；`test_sealed_survey_rejects_new_preservation`、`test_preservation_requires_dispute_targeting_this_upload` |
| 对外工作人员只见授权的已公开附件 | `GET /public/index`、`GET /public/attachments/{id}/download` 要求 `staff` 角色，并逐请求校验 `accepted + scope=public + 在活索引中 + 未撤回` | 角色隔离断言（arb 令牌走公开口 403、staff 令牌走仲裁口 403、伪造令牌 401）；`tests/test_api.py` |
| 保全的原附件供有权限仲裁查阅 | `GET /arb/attachments/{id}/original` 要求 `arbitrator` 角色且存在 `active` 保全，返回独立目录中的原件与 `X-Preservation-Id` | 演示 A/C 仲裁下载字节与样本逐字节一致；保全结束后 403 |
| 撤回后公开端不得再取得，**包括先前发布索引里的下载地址** | 下载 URL 是稳定路径，访问时重新判定当前状态；旧索引快照被演示保存为 `runs/demo/previous-public-index.json`，其中 URL 在撤回/重启/清理后重放均为 `410 PUBLIC_ACCESS_REVOKED` | 演示场景 2 第 8 步、重启检查点、最终重启；`test_api.py::test_headline_exception_stale_links_and_restart` |
| 撤回后补齐“已开始但从未完整上传”的材料：只有**争议在撤回前确实指向这次上传且当时已记录保全**才允许进入仲裁视图 | `Store.post_withdrawal_completion_allowed` 的 SQL 谓词：active 保全 `created_at < withdrawn_at`，且争议 `target_attachment_id=该附件`、争议 `created_at < withdrawn_at`；`put_chunk/complete_upload` 据此放行或拒绝 | 演示场景 1 主剧情（A 放行、B 拒绝 `410/409`）；矩阵测试：无保全、保全在撤回后、争议不指向该附件三种反例 |
| 已接受完整附件也只有有保全记录才继续保留供仲裁，其余最长保留到一次清理 | `Store.cleanup_once`：无 active 保全且当前非公开的原件，在本次清理删除；保留/删除清单写入 `cleanup_runs.report_json` | 演示场景 3：第一次独立清理进程后 D 删除、C/A 保留；`test_cleanup_keeps_active_preservation_then_purges_after_end` |
| 保全结束后未公开材料也应清理 | `end_preservation` 后置 `ended`；下一次 `cleanup_once` 删除原件 | 演示场景 5：结束 A/C 保全→清理→文件消失、仲裁 403；再次清理幂等 |
| 内容相同的两个附件不得共享授权；不能凭另一个附件的接口得到撤回内容 | 每个附件独立行、独立 `authorizations` 行（主键即 attachment_id）、独立目录 `attachments/<id>/original.bin` 与 `chunks/<id>/`；**不做按哈希去重**；所有接口按路径中的 attachment_id 鉴权，不存在“按内容哈希取件”的接口 | `test_identical_content_keeps_separate_authorization_and_storage`（不同 inode、撤回 A 不影响公开的 B、清理 A 不删 B）；演示中 D 的接口不会因同内容 C 被保全而返回 C |
| 清理期间与进程重启后判断正确 | 清理是独立进程 `python -m service.cleanup`，与服务共享同一 SQLite（WAL + busy_timeout）；访问判定全部来自数据库当前状态而非文件是否还在；演示在清理前、清理后、最终共 3 次重启服务子进程并复测 | 演示场景 3/5 的重启检查点；`test_reopen_store_after_restart_preserves_judgements` |

---

## 2. 快速复跑

```bash
# 方式一：附件一键端到端演示（推荐）。会清空并重建 runs/demo，启动真实服务子进程，
# 用 samples/survey-evidence.txt（416 字节）等真实文件走完所有场景。
bash run_demo.sh

# 方式二：直接调用模块（可指定目录/端口/保留数据）
python3 -m service.demo --data-dir runs/demo --port 18080

# 运行全部测试（附件 + 财务 + 模拟渠道，34 个用例）
bash run_tests.sh

# 可选：附件 curl 手动走查（自动 bootstrap 固定令牌、起停服务）
bash scripts/curl_walkthrough.sh

# ===== 财务发放功能 =====
# 财务端到端演示：自动启动“财务服务 + 独立模拟渠道”两个子进程，
# 演绎扣成丢回执→更正待定→双重启→对账结算→新批次补差额，以及
# 旧款确认作废的对照分支；结束写出 runs/finance-demo/FINANCE_DEMO_RESULT.json。
bash run_finance_demo.sh
# 等价模块调用（端口默认随机；可固定并保留数据复跑）
python3 -m service.finance_demo --data-dir runs/finance-demo \
    --port 18081 --channel-port 18091 --keep-data
# 财务 curl 手工走查（同样自动起停两个进程，默认端口 18081/18091）
bash scripts/finance_curl_walkthrough.sh
# 也可以分别独立启动两个进程（渠道是可独立启动、持久化的本地模拟渠道）
python3 -m service.channel --data-dir runs/channel --host 127.0.0.1 --port 18091
python3 -m service.server  --data-dir runs/data   --host 127.0.0.1 --port 18080 \
    --admin-token admin-dev-token --channel-url http://127.0.0.1:18091
```

附件演示成功时最后一行是：

```
##############################################################################
DEMO PASSED — 95 checks all succeeded
结果清单: /workspace/attachment-service/runs/demo/DEMO_RESULT.json
```

财务演示成功时最后一行是：

```
######################################################################################
FINANCE DEMO PASSED — 118 checks all succeeded
结果清单: /workspace/attachment-service/runs/finance-demo/FINANCE_DEMO_RESULT.json
财务库: /workspace/attachment-service/runs/finance-demo/service.sqlite3
渠道库: /workspace/attachment-service/runs/finance-demo/channel/channel.sqlite3
```

每次运行产物在 `runs/demo/`：

- `service.sqlite3`（+ WAL）：全部状态、授权版本、保全、清理记录、审计；
- `attachments/<attachment_id>/original.bin`：每个附件**独立**的完整原件；
- `chunks/<attachment_id>/00000.part`：断点分块（完成后或清理后移除）；
- `previous-public-index.json`：撤回前“先前发布索引”的真实快照（含旧下载地址）；
- `DEMO_RESULT.json`：95 项断言明细；
- `server-gen-*.log`：各代服务进程日志。

> 演示默认每次清空 `runs/demo`，因此可任意重复运行；加 `--keep-data` 可保留。

---

## 3. 演示剧情（与题目指定展示完全对应）

`bash run_demo.sh` 的五个场景依次为：

1. **题目指定主剧情**：同一代理 `agent-01` 用同一 416 字节样本创建两个断点会话
   `A`（resp-01）与 `B`（resp-02），撤回前都只上传 chunk 0。仲裁员创建明确指向
   A 的争议 D-7 并**在撤回前**记录保全 P-A；B 只有指向它的争议 D-8、没有保全。
   两位受访者分别按附件撤回 A、B。脚本打印撤回时刻比对：两者
   `content_sha256/size/status/auth_scope/public_indexed/withdrawn/received_seqs`
   **完全相同**。随后同一代理补传：A 的剩余 8 块与完成请求被接受，仲裁员取得与
   样本逐字节一致的完整原件；B 的 chunk 1 返回 `410 ATTACHMENT_WITHDRAWN`，
   完成返回 `409 POST_WITHDRAWAL_COMPLETION_DENIED`。
2. **旧公开链接**：另两份字节相同的完整公开附件 C（agent-02/resp-03）、
   D（agent-01/resp-04）独立授权、进入公开索引；C 在撤回前被保全。撤回 C/D 后，
   用保存的旧索引里的 URL 重放，均为 `410 PUBLIC_ACCESS_REVOKED`，响应体不含内容。
3. **重启 + 第一次清理**：服务进程重启两次之间穿插独立清理进程。清理后
   D 原件与 B 分块被删除（无保全），A（撤回前保全的补齐材料）与 C（完整附件
   保全）原件保留并仍可被仲裁下载；重启后所有判定不变。
4. **授权更正**：E 先 public 发布，受访者更正为 restricted；索引即时移除、
   旧 URL 即时 410；一次清理后 E 原件删除。
5. **保全结束 + 封卷**：结束 A/C 保全后清理删除其原件，仲裁口转为 403；
   重复清理幂等；最终重启后旧链接与仲裁口状态依旧正确；管理员封卷后新保全
   返回 `409 SURVEY_SEALED`；伪造令牌 401。

测试套件还覆盖了演示未展开的反例：保全发生在撤回**之后**不放行、争议指向别的
附件时保全本身被拒、同内容附件独立 inode/授权/清理命运、Store 重开模拟重启。

---

## 4. 启动服务与 API

```bash
# 启动（默认 127.0.0.1:8080，数据目录 ./data）
python3 -m service.server --data-dir ./data --host 127.0.0.1 --port 8080 \
    --admin-token change-me-admin-token

# 或先播种一套固定角色（令牌见 data/bootstrap-tokens.json）
python3 -m service.bootstrap --data-dir ./data
```

认证：请求头 `Authorization: Bearer <token>`。管理员令牌由
`--admin-token` / `SURVEY_ADMIN_TOKEN` 配置（默认仅用于本机演示的
`admin-dev-token`）；业务角色令牌由 `POST /admin/actors` 创建时一次性返回
（数据库只存 SHA-256 哈希），bootstrap 种子使用
`demo-token-agent-01`、`demo-token-resp-01`、`demo-token-arb-01`、
`demo-token-staff-01`、`demo-token-fin-01`（finance 财务角色）等固定令牌。
财务服务启动时用 `--channel-url`（或 `SURVEY_CHANNEL_URL`，默认
`http://127.0.0.1:18091`）指向模拟渠道；渠道需先独立启动
（`python -m service.channel --data-dir <dir>/channel`），不启动渠道时
附件功能不受影响，财务批次调用渠道才会把付款留为待确认。

### 路由一览

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| GET | `/health` | 公开 | 健康检查 |
| POST | `/admin/actors` | admin | 创建角色，返回一次性令牌 |
| POST | `/admin/surveys` | admin | 创建调查 |
| POST | `/admin/surveys/{id}/seal` | admin | 封卷（封卷后禁止新保全） |
| POST | `/agent/uploads` | agent | 初始化断点会话（声明 size/sha256/chunk_size） |
| GET | `/agent/uploads/{id}` | 所属代理 | 会话状态与已收分块序号 |
| PUT | `/agent/uploads/{id}/chunks/{seq}` | 所属代理 | 上传原始分块（`application/octet-stream`，可选 `X-Chunk-Sha256`） |
| GET | `/agent/uploads/{id}/chunks/{seq}` | 所属代理 | 读取分块（撤回且不满足例外时 410） |
| POST | `/agent/uploads/{id}/complete` | 所属代理 | 拼装、校验哈希、落独立原件、按当前授权决定是否发布 |
| GET | `/respondent/attachments` | respondent | 自己的附件列表 |
| GET | `/respondent/attachments/{id}` | 所属受访者 | 元数据 + 授权事件历史 |
| POST | `/respondent/attachments/{id}/authorization` | 所属受访者 | `{"scope":"public"\|"restricted","note":...}` 授权/更正 |
| POST | `/respondent/attachments/{id}/withdraw` | 所属受访者 | 按附件撤回（幂等） |
| POST | `/arb/disputes` | arbitrator | 创建争议并指定 `target_attachment_id` |
| POST | `/arb/preservations` | arbitrator | 对具体证据申请保全（封卷/指向校验） |
| GET | `/arb/preservations` | arbitrator | 保全记录列表 |
| POST | `/arb/preservations/{id}/end` | arbitrator | 结束保全 |
| GET | `/arb/attachments/{id}/original` | arbitrator + active 保全 | 下载保全原件 |
| GET | `/public/index` | staff | 当前活的公开索引 |
| GET | `/public/attachments/{id}` | staff | 公开元数据 |
| GET | `/public/attachments/{id}/download` | staff | 公开下载；状态不满足时 `410 PUBLIC_ACCESS_REVOKED` |
| PUT | `/finance/surveys/{sid}/quotas` | **finance** | 设置/追加该调查各经费科目额度 `{subjects:[{subject_code,subject_name,quota_cents}]}`（整数分，留 `quota_events` 版本） |
| GET | `/finance/surveys/{sid}/quotas` / `/balances` | finance | 各科目额度、已实付、待确认占用、承诺合计、可用额度 |
| POST | `/finance/subsidies` | finance | 登记补助 `{survey_id,interview_no,respondent_id,approved_total_cents,subject_code}`；三元组已存在且值变化时即更正（新版本） |
| GET | `/finance/subsidies` | finance | 补助列表（可 `?survey_id=`），含已付/待确认/待发差额 |
| GET | `/finance/subsidies/{subid}` | finance | 补助详情：全部修订版本、更正结算、每笔付款与凭据 |
| POST | `/finance/subsidies/{subid}/corrections` | finance | 显式更正总额/科目；有未决旧付款时返回 `correction_status=pending_confirmation` |
| POST | `/finance/batches` | finance | 提交批次 `{batch_id?,survey_id,items:[{interview_no,respondent_id}],note?}`；同步按序处理，逐条目返回结果；相同 `batch_id` 重发返回原批结果（`replayed:true`），同 id 不同体 `409 BATCH_ID_PAYLOAD_MISMATCH` |
| GET | `/finance/batches` / `/finance/batches/{bid}` | finance | 批次列表 / 原批结果快照与条目当前状态 |
| GET | `/finance/payments` | finance | 付款台账（可 `?survey_id=&state=awaiting_confirmation|paid|voided&subsidy_id=`） |
| GET | `/finance/payments/{pno}` | finance | 单笔付款：状态、科目快照、金额、渠道凭据 `receipt` |
| POST | `/finance/payments/{pno}/reconcile` | finance | 向渠道按付款编号对账：找回扣款凭据→确认 paid 并结算更正；读到 void→作废结算；渠道无记录→保持待确认（`CHANNEL_NO_RECORD`） |
| POST | `/finance/reconcile-all` | finance | 扫描全部待确认付款逐笔对账 |
| GET | `/finance/audit` | finance | 财务审计流水（`finance.*`） |

模拟渠道自身的接口（独立进程 `python -m service.channel`，默认 `127.0.0.1:18091`）：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 渠道健康 |
| POST | `/channel/payments` | 幂等提交 `{payment_no,amount_cents,payee_ref}`；同编号至多扣一次，返回 `deducted`+凭据或既有 `void` |
| GET | `/channel/payments/{no}` | 按编号查已扣款凭据或作废确认；无记录 `404 CHANNEL_PAYMENT_NOT_FOUND` |
| GET | `/channel/payments` | 渠道全部记录 |
| POST | `/control/arm` | **模拟专用**故障武装：`{payment_no,fault:"lose_reply"\|"blackhole"}`（前者扣成后丢回执、后者不留记录丢请求） |
| POST | `/control/payments/{no}/void` | 渠道侧确认作废；已扣款时 `409 CHANNEL_ALREADY_DEDUCTED`（互斥）；对无记录编号也可登记正式作废 |
| GET | `/control/payments` | 渠道台账（控制面视图） |

错误响应统一为 `{"error":{"code":"...","message":"...","details":{...}}}`，
常见码：`UNAUTHORIZED(401)`、`ROLE_REQUIRED/NOT_YOUR_*(403)`、
`ATTACHMENT_NOT_FOUND(404)`、`CHUNK_SIZE_MISMATCH/BAD_JSON(400)`、
`CHUNK_HASH_MISMATCH/FINAL_HASH_MISMATCH(422)`、
`ATTACHMENT_WITHDRAWN(410)`、`POST_WITHDRAWAL_COMPLETION_DENIED(409)`、
`DISPUTE_TARGET_MISMATCH(409)`、`PRESERVATION_ALREADY_ACTIVE(409)`、
`SURVEY_SEALED(409)`、`PRESERVATION_REQUIRED(403)`。

财务域常见码：`BAD_AMOUNT_CENTS/BAD_REQUEST/BAD_BATCH_ID/BAD_SUBJECT_CODE(400)`、
`RESPONDENT_NOT_FOUND/SUBSIDY_NOT_FOUND/PAYMENT_NOT_FOUND/BATCH_NOT_FOUND(404)`、
`RESPONDENT_REQUIRED(403)`、`SUBJECT_QUOTA_NOT_FOUND(409)`、
`INSUFFICIENT_QUOTA` 是**条目级结果码**（HTTP 200 批结果内的 `outcome`，不中断整批）、
`BATCH_ID_PAYLOAD_MISMATCH(409)`、`CORRECTED_TOTAL_BELOW_PAID(409)`、
`CHANNEL_ALREADY_DEDUCTED(409)`、`CHANNEL_PAYMENT_NOT_FOUND(404，仅渠道口)`、
`CHANNEL_AMOUNT_MISMATCH(409)`。批次条目 `outcome` 取值：
`paid` / `awaiting_confirmation`（待确认，回执丢失或渠道不可达）/ `voided` /
`insufficient_quota` / `no_payable_balance`（已有未决或已覆盖付款，防重复）/
`not_registered` / `processing`（内部瞬时态）。

### 最小 curl 示例

```bash
BASE=http://127.0.0.1:8080
# 初始化（单块上传时 chunk_size 等于文件大小）
SHA=$(sha256sum samples/survey-evidence.txt | cut -d' ' -f1)
SIZE=$(stat -c %s samples/survey-evidence.txt)
curl -X POST "$BASE/agent/uploads" -H "Authorization: Bearer $AGENT_TOKEN" \
  -H 'Content-Type: application/json' \
  -d "{\"survey_id\":\"survey-demo\",\"respondent_id\":\"resp-01\",\"filename\":\"note.txt\",\"size\":$SIZE,\"sha256\":\"$SHA\",\"chunk_size\":$SIZE}"
# 上传分块 -> complete -> 受访者授权 -> staff 下载 -> 撤回 -> 旧 URL 410
```

完整可执行版本见 `scripts/curl_walkthrough.sh`。

---

## 5. 关键判定与存储语义

**公开可见性（每次下载实时计算，不依赖索引快照）**

```
status == 'accepted'
AND withdrawn_at IS NULL
AND authorizations.scope == 'public'
AND public_index 中存在该 attachment_id
```

任一不满足，公开下载返回 410；因此“先前发布索引里的下载地址”只是一个稳定
路径，索引副本（或浏览器/代理缓存的旧 JSON）无法绕过当前状态。

**撤回后补齐的唯一例外**

```sql
EXISTS (
  SELECT 1 FROM preservations p JOIN disputes d ON d.id = p.dispute_id
  WHERE p.attachment_id = :aid
    AND p.status = 'active'
    AND p.created_at < :withdrawn_at          -- 保全在撤回前已记录
    AND d.target_attachment_id = p.attachment_id  -- 争议确实指向这次上传
    AND d.created_at < :withdrawn_at
)
```

不满足时，撤回会话的分块写入返回 410、完成返回 409，完整材料不会产生。

**清理保留策略（每次 `cleanup_once` 一个 run，幂等可重跑）**

- 有 `active` 保全的原件：保留供仲裁；
- 当前仍公开且授权有效：保留；
- 其余原件（撤回 / 更正为 restricted / 从未授权 / 保全已结束）：本次删除；
- 已完成会话的分块在拼装成功后即删除；撤回且无保全的未完成会话删除分块目录；
- 顺带清理数据库无记录的孤儿目录；每个 run 的清单写入
  `cleanup_runs.report_json` 并在 stdout 打印。

**同内容隔离**：存储路径与授权均以 `attachment_id` 为键，绝不按 SHA-256
共享 blob；相同字节的两个附件拥有各自的授权版本、撤回时间、保全与清理命运。

---

## 6. 目录结构

```
attachment-service/
├── run_demo.sh                # 附件一键端到端演示（95 项断言）
├── run_finance_demo.sh        # 财务发放一键端到端演示（118 项断言，双进程+重启）
├── run_tests.sh               # 全部 unittest（34 个用例）
├── demo-transcript.txt        # 最近一次附件演示的完整输出转录
├── README.md
├── samples/                   # 真实小文件（附件演示上传的源文件）
│   ├── survey-evidence.txt    # 416B，场景 1/2 的相同内容
│   └── correction-note.txt    # 更正场景的不同内容
├── scripts/
│   ├── curl_walkthrough.sh        # 附件 curl 手动走查
│   └── finance_curl_walkthrough.sh # 财务 curl 手动走查（渠道+服务双进程）
├── service/
│   ├── __init__.py
│   ├── errors.py              # ServiceError 与状态码助手
│   ├── store.py               # SQLite schema、附件领域规则、清理（核心）；含 finance 角色与旧库迁移
│   ├── finance.py             # 财务发放领域：额度/补助版本/批次/付款/更正结算（整数分、事务、并发）
│   ├── channel.py             # 独立持久化模拟出款渠道（HTTP 服务+SQLite+幂等/互斥/故障注入+客户端）
│   ├── server.py              # 标准库 HTTP 服务与全部路由/鉴权（附件 + /finance）
│   ├── cleanup.py             # 清理 CLI：python -m service.cleanup
│   ├── bootstrap.py           # 本地固定角色播种 CLI（含 fin-01 财务）
│   ├── demo.py                # 附件端到端可复跑演示与断言
│   └── finance_demo.py        # 财务端到端可复跑演示与断言（题目指定双分支剧情）
├── tests/
│   ├── world.py               # 测试世界构造
│   ├── test_store.py          # 附件存储/规则/重启测试（10 个）
│   ├── test_api.py            # 附件真实 HTTP 服务 + 重启模拟（1 个）
│   ├── test_channel.py        # 模拟渠道幂等/互斥/故障/持久化（7 个）
│   ├── test_finance_store.py  # 财务账本/顺序/并发/更正状态机/重启/对账扫批（13 个）
│   └── test_finance_api.py    # 财务真实 HTTP + 渠道 + 财务服务重启（3 个）
└── runs/                      # 运行产物（demo、finance-demo、curl-* 等，已 gitignore）
```

## 7. 备注

- 本服务面向本地/可信内网的流程验证；令牌为演示用 Bearer 令牌，生产部署应
  替换为正式身份体系、TLS 与密钥管理，并把 `--data-dir` 放在受控存储上。
- 所有时间戳为 UTC ISO-8601（微秒），排序比较为同格式字符串比较。
- 演示与测试均不访问网络、不依赖已安装的第三方包；在全新 Python 3.10+
  环境中克隆目录即可复跑。

---

## 8. 访谈补助财务发放（新增功能）

财务功能与附件服务同进程、同数据库、同身份体系：新增 `finance` 角色
（`store.ROLES` 与 `actors.role` CHECK 已扩展；旧库启动时自动重建 `actors`
表完成迁移，不丢令牌），全部财务路由要求 `finance` 角色——管理员令牌也不能
代替财务身份。所有金额一律为**整数分**，存储为 `INTEGER` 并带 `CHECK`，
接口层拒绝 float / bool / 字符串金额。

### 8.1 题目规则 → 实现与证据

| 题目要求 | 实现位置 | 演示/测试证据 |
|---|---|---|
| 只有财务人员可按调查设置各经费科目额度 | `FinanceStore.set_quotas`（`service/finance.py`）；`PUT /finance/surveys/{sid}/quotas` 经 `_actor("finance")`；额度行 `subject_quotas` + 版本事件 `quota_events` | 演示准备段 4 条 RBAC 断言（401/代理 403/受访者 403/管理员 403）；`test_finance_api.py::test_role_enforcement_and_happy_path`；`test_finance_store.py::test_quota_set_topup_and_integer_validation` |
| 登记同一受访者每次访谈的核定总额与经费科目；以调查+访谈编号+受访者识别同一份补助 | `subsidies` 表 `UNIQUE(survey_id, interview_no, respondent_id)`；`register_subsidy` 三元组 upsert，值变化即生成 `subsidy_revisions` 新版本；不读取任何附件状态 | 演示登记 X/Y/Z/W/R/V/DUP 共 7 份；`test_subsidy_identity_triple_and_attachment_independence`（名下 0 附件仍可登记发放）；演示断言 X 的受访者附件数为 0 |
| 提交一批访谈补助待发；批内按提交顺序争取额度，不足条目单独返回，其余发放 | `submit_batch` 顺序调用 `_process_batch_item`；额度判定与付款预留同在一个 `BEGIN IMMEDIATE` 事务；条目结果互不影响 | 演示场景 1（X 待确认/Y 付/Z 不足/W 付）、场景 2（Z 再拦、V/R 付）；`test_batch_order_competes_for_quota_and_isolates_failures` |
| 发放只支付核定总额中尚未实付的差额 | 每笔新付款金额 = 当前生效修订总额 − 已 `paid` − 已 `awaiting_confirmation`（后者防止在途笔被重复发放）；查询同时给出 `unpaid_difference_cents` 与 `payable_now_cents` | 甲剧情 X：10000 旧款确认后，新批只付 6000；`test_lost_receipt_deducted_then_correction_completes_on_new_subject` |
| 科目可用额度扣除已实付和仍可能扣款的金额 | `balances`/`_subject_usage`：`available = quota − Σ payments(state IN ('paid','awaiting_confirmation'))`，按付款上的**科目快照**聚合；`voided` 释放 | 演示每个检查点的六列余额表与精确断言；`test_no_channel_record_is_not_void_and_void_settles_full_correction` |
| 同一访谈在多批次/并发请求下不能多付、多占额度 | 预留事务内完成“算差额→查额度→插 `awaiting` 付款行”并立即提交，**再**调渠道；SQLite 写锁串行化；付款号 `PAY-{batch_id}-{seq}` 确定性唯一；同批 id 重放走幂等返回 | `test_concurrent_batches_same_subsidy_pay_at_most_once`（8 线程同访谈）、`test_concurrent_distinct_subsidies_never_overcommit_quota`（20 笔抢 10 份额度，恰付 10 笔）；演示场景 4 双线程 |
| 重发同一批次查询原批结果；按更正后差额发放须另提批次 | `batches.batch_id` 主键 + `request_hash`；重放返回 `result_json` 原快照（`replayed:true`），同 id 异体 `409 BATCH_ID_PAYLOAD_MISMATCH`；更正差额用新 `batch_id`（FA-B3/FB-B3） | 演示场景 2 重放 FA-B1 与异体冲突；`test_replay_same_batch_returns_original_result`、`test_batch_replay_over_http_returns_stored_result` |
| 财务可查询待发/待确认/最终结果、实际出款凭据、各科目余额 | `GET /finance/subsidies[/{id}]`（版本/结算/付款/聚合）、`GET /finance/payments[/{no}]`（含渠道 receipt）、`GET /finance/batches[/{id}]`、`GET /finance/surveys/{sid}/balances`、`GET /finance/audit` | 演示场景 6 逐笔交叉核对财务↔渠道凭据；API 测试断言 receipt 落库与余额 |
| 核定总额/科目可更正；已出款永久记原科目；更正后总额不得低于实际已付 | 每次更正写不可变 `subsidy_revisions`；`payments.subject_code/revision_no/amount_cents` 为发放时快照；无未决付款且 `new_total < confirmed_paid` 立即 `409 CORRECTED_TOTAL_BELOW_PAID`；Y 35000 后改 30000 被拒 | 演示场景 2 Y 更正+补差+越界拒绝；`test_correction_below_confirmed_paid_rejected_immediately` |
| 旧付款等待渠道确认时允许先报告更正待定；按最终扣款/作废结算，可确定时完成更正或明确拒绝 | 有 `awaiting` 付款时新修订为 `pending` 并建 `correction_settlements`；`reconcile_payment` 取渠道结论后 `_resolve_settlements_locked`：全部关联笔终态后，若已付 ≤ 新总额则修订生效（completed），否则修订 `rejected`、旧版本仍为当前，需再提足额更正（修订号取 MAX+1） | 演示场景 3（扣款→completed）与场景 5（作废→completed）；`test_pending_correction_rejected_when_old_payment_exceeds_new_total`（拒绝后 v3 更正补 2000） |
| 更正成功后不能再按被替换的金额/科目扣旧款 | 旧付款终态后只做 GET 对账，绝不重新提交；新差额使用新付款号、新科目；渠道侧同付款号幂等至多扣一次 | 全部测试与演示的付款轨迹断言（Q：旧 10000/T voided + 新 16000/L paid） |
| 某笔失联时其他访谈仍可发放，但不能挪用其仍可能扣款的额度 | 待确认金额持续计入科目占用；同科目超余额条目被 `insufficient_quota` 单独拦截，其他科目/合额度条目照常 | 演示 FA-B2（Z 拦、V/R 付）与 FB-B2（U 95000 被 10000 占用拦成 available=90000）；对应存储测试 |
| 可独立启动、持久化的本地模拟渠道；同付款号至多扣一次；可查凭据或确认作废；扣款与作废互斥；渠道无记录≠以后不会收到 | `service/channel.py`：独立 CLI/HTTP 进程 + 独立 `channel.sqlite3`；`submit` 幂等；`deducted/void` 终态互斥；`GET` 404 不被财务当作废；`/control/arm` 故障注入 `lose_reply`（先提交扣款再断连）/`blackhole`（不留记录断连）；`/control/payments/{no}/void` | `tests/test_channel.py` 7 例；`test_finance_api.py` 真实双 HTTP + 重启；`run_finance_demo.sh` 全程 118 断言，含两次双进程重启与渠道 SQLite 直查 |

### 8.2 数据模型（财务表，均在 `service.sqlite3`）

- `subject_quotas(survey_id, subject_code PK 复合, subject_name, quota_cents, version, ...)`
  与 `quota_events`（每次额度变更的版本流水）。
- `subsidies(id, survey_id, interview_no, respondent_id, current_revision_no,
  UNIQUE(survey_id, interview_no, respondent_id))`。
- `subsidy_revisions(subsidy_id, revision_no, approved_total_cents, subject_code,
  status ∈ effective/pending/rejected/superseded, settlement_status, reason, ...)`。
- `correction_settlements(id, subsidy_id, revision_no, payment_nos_json,
  status ∈ pending/completed/rejected, result_json, ...)`。
- `batches(batch_id PK, request_hash, status, result_json)` 与
  `batch_items(batch_id, seq, outcome, payment_no, detail_json, UNIQUE(batch_id,seq))`。
- `payments(payment_no PK 确定性编号, id UNIQUE, batch_id, subsidy_id,
  revision_no, subject_code 不可变科目快照, amount_cents,
  state ∈ awaiting_confirmation/paid/voided, receipt_json, channel_receipt_id, ...)`。

额度与已付**不设冗余余额列**，全部由付款台账实时聚合，避免余额与流水不一致；
WAL + `busy_timeout` + `BEGIN IMMEDIATE` 保证跨线程/跨进程串行化关键判定。

### 8.3 一笔批次条目的处理时序

1. 短事务 `BEGIN IMMEDIATE`：按三元组查补助 → 取当前 **effective** 修订 →
   聚合该补助 `paid/awaiting` → 算本次应付差额 → 聚合科目占用并与额度比较；
2. 任一不满足（未登记 / 差额≤0 / 额度不足）：写 `batch_items` 结果后提交，
   继续下一条；
3. 可发放：生成确定性付款号，插入 `state=awaiting_confirmation` 的付款行与
   `processing` 条目，写审计，提交（**额度在此刻已被占用**）；
4. 事务外经 `ChannelClient` HTTP 调用渠道：
   - 收到 deducted 凭据 → 短事务置 `paid`、存 receipt、更新条目，并尝试结算
     关联的待决更正；
   - 收到 void → 置 `voided` 并同样结算；
   - 连接断开/超时/渠道不可达 → 保持 `awaiting_confirmation` 并记录原因，
     批次整体仍 200 返回，该条目 `outcome=awaiting_confirmation`；
5. 批次结束把逐条目结果快照写入 `batches.result_json`。

### 8.4 更正与旧付款结算状态机

```
登记补助 v1(effective)
   │  批次发放 P1（快照 v1 的总额/科目）
   ▼
P1 = awaiting_confirmation（回执丢失/渠道无记录/不可达）
   │  财务提交更正 v2
   ├─ 无任何 awaiting 付款：v2 立即 effective（且 new_total ≥ 已 confirmed paid，否则 409）
   └─ 有 awaiting 付款：v2 = pending + correction_settlement(pending)，
                        当前生效版本仍为 v1（新批次对该补助算得差额 0，不会重复发）
   │  对账 reconcile(P1)：
   ├─ 渠道 deducted（金额校验一致）→ P1=paid（永久记原科目）
   │     全部关联笔终态后：confirmed_paid ≤ v2.total ?
   │        是 → v2 effective、旧版 superseded、settlement=completed
   │        否 → v2 rejected、settlement=rejected（明确拒绝），当前仍 v1；
   │              财务须再提交 ≥ 实际已付的新修订（修订号单调递增）
   ├─ 渠道 void → P1=voided（释放原科目占用）→ v2 一定可完成（paid=0）
   └─ 渠道 404 / 不可达 → 保持 pending（404 不是作废）
   │
   ▼ 更正 completed 后
新批次（新 batch_id）按 v2 总额 − 已 paid 的差额、以 v2 科目生成新付款
```

### 8.5 财务演示剧情（`bash run_finance_demo.sh`，118 项断言）

产物在 `runs/finance-demo/`：`service.sqlite3`（财务+附件同库）、
`channel/channel.sqlite3`（渠道独立台账）、`finance-server-gen-*.log`、
`channel-gen-*.log`、`FINANCE_DEMO_RESULT.json`（全部断言明细 + 最终余额/台账）。

- **调查 A（`SURV-FIN-A`，扣成丢回执分支）**：T 科目初始额度 60000、L 200000；
  FA-B1 顺序 X 10000/T（故障 `lose_reply`，渠道实扣但财务待确认）、Y 30000/T（付）、
  Z 25000/T（可用 20000，单独不足）、W 100000/L（付）；FA-B2 中 Z 再被拦、
  V 10000/T 与 R 8000/L 付；重放 FA-B1 返回原结果；Y 更正 30000→35000 同科目
  立即生效并由 FA-BY 补 5000，随后把 Y 改回 30000 被 `CORRECTED_TOTAL_BELOW_PAID` 拒绝；
  X 更正 10000/T→16000/L 报待定；**双进程重启**后对账找回凭据，更正完成，
  重启核对余额（T 已付 55000/可用 5000；L 已付 108000/可用 92000）；FA-B3 新批付
  X 差额 6000/L；并发 FA-CC-1/2 同访谈 DUP 5000 只付一笔（T 恰满 60000）；
  T 额度追加到 90000 后 FA-B4 补发 Z 25000；A 终态 T 已付 85000/可用 5000、
  L 已付 114000/可用 86000，7 份补助全部结清。
- **调查 B（`SURV-FIN-B`，旧款作废对照分支）**：Q 10000/T 的旧付款用
  `blackhole` 制造“渠道无记录+回执丢失”，对账返回 `CHANNEL_NO_RECORD` 且继续占额；
  U 95000/T 因可用仅 90000 被拦；Q 同样更正为 16000/L 报待定；先验证对 A 已扣款
  编号作废被 409 拒绝（互斥），再对 Q 旧编号确认作废；对账后更正完成、旧科目释放；
  FB-B3 付 Q 全额 16000/L，FB-B4 付 U 95000/T；B 终态 T 已付 95000/可用 5000、
  L 已付 16000/可用 184000。
- **最终复核**：再次双重启后 API 余额不变；财务 12 笔付款状态
  `paid=11/voided=1` 与渠道 12 条记录 `deducted=11/void=1` 逐笔凭据/金额/凭据号
  交叉一致；渠道 SQLite 文件直查持久化；11 个批次行（重放不新增）。

### 8.6 测试与手工操作

```bash
bash run_tests.sh                                   # 34 个用例全量
python3 -m unittest tests.test_finance_store -v     # 仅财务存储不变量（含并发）
python3 -m unittest tests.test_finance_api -v       # 仅财务 HTTP + 真实渠道 + 重启
python3 -m unittest tests.test_channel -v           # 仅模拟渠道
bash scripts/finance_curl_walkthrough.sh             # 手工 curl 全流程（含丢回执/对账/更正）
```

`tests/test_finance_store.py` 用 `DirectChannelGateway` 直驱 `ChannelStore`
做快速并发/状态机断言；`tests/test_finance_api.py` 起真实渠道 HTTP 与财务 HTTP
线程服务并模拟财务服务重启；两个演示脚本则以真实子进程、真实端口、真实 SQLite
文件复跑题目指定的完整剧情。

---

## 9. 二选一问题分组发布隐私审查（新增功能）

投票域与附件/财务域**同进程、同数据库、同身份体系**：新增表均在
`service.sqlite3` 内（`ballot_*` 前缀），复用 `surveys` / `actors` /
`audit_log`，不引入新依赖。代码分两层：

- `service/privacy.py`：纯逻辑隐私求解器。把每份已发布记录看成一条
  0-1 线性方程 `sum(答复版本) == 赞成票数`，按连通分量分解，用两阶段边界
  传播 + MRV 分支 + 位掩码记忆化做可行性搜索，并在**一次回溯**里收集每个
  版本在所有可行解中能取到的值（`value_coverage`），从而线性而非按变量
  重复搜索地判定双向可取值。
- `service/ballot.py`：持久化与领域规则。问题/名单、版本化答复、撤回、
  带审查的发布事务；`service/server.py` 暴露 HTTP 路由与角色隔离。

### 9.1 题目规则 → 实现与证据

| 题目要求 | 实现位置 | 演示/测试证据 |
|---|---|---|
| 管理员登记一道二选一问题及参与名单 | `BallotStore.create_question`（`ballot_questions` + `ballot_roster`，名单去重、校验受访者角色）；`POST /admin/surveys/{sid}/ballot-questions` | 演示第 1 步登记 120 人名单；`test_ballot_store.py::test_only_roster_members_may_answer` |
| 受访者只能提交/更新自己的答复（0/1） | `submit_answer` 校验名单成员身份；HTTP 路由强制 `respondent` 角色且用令牌中的 actor id，无法代答 | `test_ballot_api.py::test_role_enforcement_on_every_ballot_endpoint`、`test_respondent_can_only_manage_their_own_answer` |
| 每次有意提交的新答复都有新版本标识，即使答案相同 | 每次插入新 `ballot_submissions` 行并生成新 `ver_…`，答案相同也不例外 | `test_each_deliberate_submission_gets_a_new_version_even_with_same_answer` |
| 原样重送同一提交编号返回原版本；同编号换答案报冲突 | `submission_id` 是幂等键（`UNIQUE(调查,问题,受访者,submission_id)`）：同号同答返回原版本 `replayed=true`，同号异答 `409 SUBMISSION_CONFLICT`，原答复保持当前 | `test_resending_same_submission_id_returns_original_version`、`test_same_submission_id_with_another_answer_conflicts` |
| 未重新作答的版本在不同统计里用同一标识 | 发布只引用 `ballot_publication_versions.version_id`；版本行不可变，同一版本跨记录恒为同一答案 | `test_reanswer_changes_snapshot_but_old_publication_is_immutable` |
| 可撤回答复，阻止用于今后发布；撤回后可重答 | `withdraw_answer` 删 `ballot_answers` 当前指针、把版本置 `withdrawn`，但保留全部历史版本行；重答即一次新提交（新版本） | `test_withdrawal_blocks_future_publication_but_keeps_history`、`test_reanswer_after_withdrawal_creates_fresh_independent_version`；演示第 6 步 |
| 发布用各人**当前**答复；组员互不重复且都有未撤回答复 | 单个 `BEGIN IMMEDIATE` 事务内快照当前版本；重复组员 `400 DUPLICATE_MEMBER`，无当前答复 `409 MEMBER_NO_ACTIVE_ANSWER`，非名单 `409 MEMBER_NOT_IN_ROSTER` | `test_duplicate_member_in_request_is_rejected`、`test_member_outside_roster_is_rejected` |
| 对外工作人员只查获准发布记录，含发布编号、版本标识、赞成票数，无个人答案 | `GET /staff/ballot-publications` 要求 `staff` 角色；`_public_view` 仅保留 `publication_id`/`version_id`/计数，剔除 `answer` 与 `respondent_id` | `test_staff_view_has_versions_and_count_but_no_individual_answers`（断言序列化结果不含 answer/respondent）；演示第 5 步 |
| 已发布内容永久保留；更正/撤回只影响今后取哪个版本 | 发布表与版本引用只增不改不删；重答产生新版本，旧发布永久保留旧标识 | `test_reanswer_changes_snapshot_but_old_publication_is_immutable`、演示第 6 步“旧版本仍在历史中” |
| 同发布编号+同名单重放原结果；换名单报冲突 | `ballot_publications.publication_id` 主键 + `request_member_key`；同键重放 `replayed=true`，异键 `409 PUBLICATION_ID_PAYLOAD_MISMATCH` | `test_replay_same_id_and_members_returns_stored_result`、`test_same_id_with_different_members_conflicts` |
| 审查：加入拟发布记录后，每个出现的版本都存在取 0 和取 1 的、符合全部计数的分配 | `privacy.bivalence_report` → 每分量 `value_coverage`；任一版本只剩单值即拒绝 `422 PUBLICATION_REVIEW_REJECTED`，`details.report.forced` 给出被强制版本与取值 | `test_privacy.py` 全部 10 例；`test_history_can_turn_a_safe_group_into_a_rejected_one`；演示第 7 步三条记录陷阱 |
| 拒绝不产生可见发布记录 | 拒绝路径 `conn.rollback()`，只写一条审计；GET 该编号返回 404 | `test_unanimous_publication_is_refused_and_leaves_no_record`、演示 `refused trap record left no visible publication` |
| 只依据服务公开信息（版本标识+计数），不推断读者另有知识 | 求解器的输入只有版本变量和各记录计数，不接入任何外部先验 | `service/privacy.py` 模块文档与 `Constraint` 模型 |
| 答复变化与发布并发对应同一先后顺序；两条各自安全合并暴露的请求不能都成功 | 所有写操作经进程内 `RLock` + SQLite `BEGIN IMMEDIATE` 写锁串行化；审查覆盖合并后系统的**全部**版本，后提交者必看到先提交者的记录并被拒 | `test_concurrent_publications_that_jointly_expose_answer_cannot_both_commit`、`test_concurrent_answer_updates_serialize_into_distinct_versions` |
| 重启后用完整过去发布记录判定 | 历史全部落盘；重启后 `BallotStore` 从 `ballot_publications` 重建约束再审查 | `test_restart_reviews_against_complete_history`、`test_ballot_api.py::test_restart_reviews_against_persisted_history_and_replays`；演示第 9 步真实子进程重启 |

### 9.2 数据模型（`service.sqlite3` 内，前缀 `ballot_`）

- `ballot_questions(survey_id, question_id, question_text, …)` 与
  `ballot_roster(survey_id, question_id, respondent_id, position)`：问题与参与名单。
- `ballot_submissions(version_id PK, …, answer CHECK(0/1), seq, status active/withdrawn,
  submission_id, …)`：**不可变**版本流水；`UNIQUE(调查,问题,受访者,submission_id)`
  实现提交编号幂等，`UNIQUE(…,seq)` 保证版本单调。
- `ballot_answers(…, version_id UNIQUE, PRIMARY KEY(调查,问题,受访者))`：每人当前
  答复指针；撤回即删行，历史 `ballot_submissions` 行保留。
- `ballot_publications(publication_id PK, member_count, yes_count CHECK(0..member_count),
  request_member_key, review_json, …)` 与
  `ballot_publication_versions(publication_id, seq, respondent_id, version_id)`：
  永久发布记录及其引用的版本标识。`review_json` 留存当时的审查证据。

### 9.3 发布审查时序（单事务）

1. `BEGIN IMMEDIATE` 取写锁，串行化所有发布与答复写操作；
2. 命中同 `publication_id`：同名单直接重放，异名单 `409`；
3. 逐成员原子快照当前版本，计算精确 `yes_count`；任一成员无未撤回答复即报错回滚；
4. 从全部历史发布构造 `Constraint` 列表，叠加候选记录，调用
   `privacy.review_candidate`；
5. 审查不通过：写一条 `ballot.publication.rejected` 审计后 **rollback**，返回
   `422` 与 `forced` 版本清单，不留下任何可见发布；
6. 审查通过：插入发布主行与版本引用、写审计、commit。

### 9.4 隐私求解器要点（`service/privacy.py`）

- 每份记录是约束 `Σ x_v = k`，`x_v ∈ {0,1}`；同一版本跨记录是同一变量，不同
  版本（含同一人撤回后的新版本）是相互独立的变量。
- 先用并查集把约束图拆成**连通分量**：分量间无共享变量，一个版本是否被强制
  只取决于它所在分量。
- 分量内把每个变量的域（两 bit）打包进一个整数作为状态键：两阶段边界传播
  （每轮基于稳定快照推断后统一应用，避免同轮串扰）+ MRV 分支 + 记忆化。
- `value_coverage` 在**一次回溯**中汇总每个变量在可行解里出现过的值；全部变量
  都见过 0 和 1 即提前结束。只剩单 bit 的变量就是外界可确定答案的被强制版本。
- 设 `DEFAULT_NODE_LIMIT` 预算，超出则抛 `ReviewTooComplex`，HTTP 层映射为
  `503 REVIEW_TOO_COMPLEX`，不会让管理员请求无限挂起。

### 9.5 一键演示剧情（`bash run_ballot_demo.sh`，68 项断言，约 5 秒）

产物在 `runs/ballot-demo/`：`service.sqlite3`（含全部投票表与审计）、
`ballot-server.log` / `ballot-server-2.log`（重启前后两代进程）、
`BALLOT_DEMO_RESULT.json`（断言明细 + 各发布决定 + 被强制版本）。

1. 建调查、120 个受访者（20 片区 × 6 人，相邻片区 2 人重叠）与一道二选一问题；
2. 120 人按确定性模式各提交一次答复（60 赞成 / 60 反对）；
3. 20 个片区各自连续发布全组（6 人）与重叠子组（4 人），共 40 次发布全部通过审查；
4. 一个“单独看安全”的小分组在历史约束下被判定，产生干净的接受/拒绝决定；
5. 对外工作人员视图只有版本标识与计数，断言不含任何 `answer`/`respondent`，且
   管理员令牌在 staff 端口被 403；
6. 一名见证人撤回（引用其当前答复的发布被 `MEMBER_NO_ACTIVE_ANSWER` 拒）后重答，
   得到独立新版本，同时断言**旧版本仍永久留在发布历史中继续参与审查**；
7. 确定性“两条各自安全、合并即暴露”陷阱：`(a,b)=1`、`(a,c)=1` 先后通过，第三条
   `(b,c)=0` 会把 `a` 强制为 1，被 `PUBLICATION_REVIEW_REJECTED` 拒且无可见记录；
8. 一次跨两个片区的发布（去重后）产生干净决定；
9. 真实子进程重启后，工作人员仍见全部发布、审查依据完整历史、原编号+同名单重放成功。

### 9.6 投票域路由与错误码

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/admin/surveys/{sid}/ballot-questions` | admin | 登记问题与参与名单 |
| GET | `/admin/surveys/{sid}/ballot-questions[/{qid}]` | admin | 列出/查看问题（含名单） |
| POST | `/admin/surveys/{sid}/ballot-questions/{qid}/publications` | admin | 请求发布（审查通过 201 / 重放 200 / 拒绝 422 / 冲突 409） |
| GET | `/admin/ballot-publications[/{pid}]` | admin | 管理员查看发布（含 respondent 与 review 细节） |
| POST | `/respondent/surveys/{sid}/ballot-questions/{qid}/answer` | respondent | 提交/更新本人答复（带 `submission_id` 幂等键） |
| DELETE | 同上 `/answer` | respondent | 撤回本人当前答复（幂等） |
| GET | 同上 `/answer` | respondent | 查看本人当前答复 |
| GET | 同上 `/submissions` | respondent | 查看本人全部历史版本 |
| GET | `/staff/ballot-publications[/{pid}]` | **staff** | 对外视图：仅发布编号、版本标识、赞成/反对计数 |

新增错误码：`BAD_BALLOT_ID/BAD_QUESTION_TEXT/BAD_ROSTER/BAD_ANSWER(400)`、
`DUPLICATE_ROSTER_MEMBER/DUPLICATE_MEMBER(400)`、`QUESTION_EXISTS(409)`、
`NOT_YOUR_QUESTION(403)`、`QUESTION_NOT_FOUND(404)`、
`SUBMISSION_CONFLICT(409)`、`MEMBER_NOT_IN_ROSTER/MEMBER_NO_ACTIVE_ANSWER(409)`、
`PUBLICATION_ID_PAYLOAD_MISMATCH(409)`、`PUBLICATION_REVIEW_REJECTED(422)`、
`REVIEW_TOO_COMPLEX(503)`。

### 9.7 测试与手工操作

```bash
bash run_tests.sh                                              # 70 个用例全量
python3 -m unittest tests.test_privacy -v                      # 仅隐私求解器（10 个）
python3 -m unittest tests.test_ballot_store -v                # 投票存储/版本/撤回/并发/重启（19 个）
python3 -m unittest tests.test_ballot_api -v                  # 投票 HTTP + RBAC + 真实重启（7 个）
bash run_ballot_demo.sh                                        # 120 人 / 20 片区端到端演示
bash scripts/ballot_curl_walkthrough.sh                       # 手工 curl 全流程
```


---

## 10. 入户访谈日排班（新增功能）

排班域与附件/财务/投票域**同进程、同数据库、同身份体系**：新增 `scheduler`
角色（旧库启动时自动重建 `actors` 表完成迁移，不丢令牌），新增表均带
`sched_` 前缀，复用 `surveys` / `actors` / `audit_log`，不引入新依赖。代码分两层：

- `service/planner.py`：纯逻辑排程引擎。把一天的请求、班次、片区车程转成
  可执行行程，用带 MRV 变量排序、分支限界和节点预算的精确 DFS 做**字典序
  优化**——先最大化按原时服务的已确认预约数，再最大化总排上请求数；同优行程
  用确定性的紧凑度/人员次序决胜，全程不依赖 Python 哈希随机化（跨
  `PYTHONHASHSEED` 结果一致）。
- `service/scheduling.py`：持久化与领域规则。请求/班次/车程/行程/确认的
  事务、行程失效、人员更换与协调视图；`service/server.py` 暴露 HTTP 路由与
  角色隔离。

### 10.1 题目规则 → 实现与证据

| 题目要求 | 实现位置 | 演示/测试证据 |
|---|---|---|
| 调度员按调查+日期登记请求；同一受访者同调查同天仅一项，含片区、可访起止、正整数分钟时长、口译需求与语种 | `SchedulingStore.register_request`（`UNIQUE(survey_id,plan_date,respondent_id)`、时长正整数 CHECK、语种校验）；`POST /scheduler/.../requests` | 演示第 2 步重复登记返回 `409 REQUEST_EXISTS`；`test_one_request_per_respondent_per_day`、`test_duration_must_be_positive_integer`、`test_interpreter_request_requires_language` |
| 每人当天至多一个班次，写明访谈员/口译员、上下班时间、起讫片区，口译员带可服务语种 | `register_shift`（`UNIQUE(survey_id,plan_date,person_id)`、口译员语种必填、人员角色校验） | `test_one_shift_per_person_per_day_and_interpreter_languages`、`test_unsuitable_actor_role_rejected` |
| 登记片区间单程车程，往返可不同；缺车程方向不可用，片区内为零 | `sched_travel` 有向主键 `(survey,date,from_area,to_area)`；`TravelIndex.trip` 同区返回 0、无向返回 `None` | 演示第 3 步 A→B 30 / B→A 45；`test_travel_is_directional_and_upserted`、`test_missing_travel_direction_is_unusable` |
| 开访时间按 15 分钟刻度，整段访谈落在可访时段与班次内 | `_grid_starts` 按 15 分钟对齐；`_person_can_attend` 同时校验可访窗口与班次边界 | `test_starts_snap_to_15_minute_grid`；演示断言每个 `start_min % 15 == 0` |
| 每次访谈一名访谈员；需口译时一名合适语种口译员全程同时在场；两人不同 | `_options_for` 枚举访谈员×合格口译员组合，语种匹配、同一人不得兼两角色 | `test_interpreter_language_must_match`；`test_replace_interpreter_requires_language` |
| 行程留足上班点→首访、相邻访谈之间、末访→下班点车程 | `_PersonState` 维护末片区/末时刻，`_person_can_attend` 校验到达腿，`_return_legs_ok` 校验返程腿 | `test_first_leg_from_shift_start_area`、`test_two_visits_chained_with_drive_between`、`test_asymmetric_travel_both_legs_checked` |
| 调度员生成并启用新行程；同调查/日仅一个 active | `generate_itinerary` 生成 draft，`activate_itinerary` 启用并把旧 active 置 invalid | `test_full_plan_activate_confirm_flow`；演示第 4 步 |
| 受访者查看本人当前安排，并对所见那份行程确认开访时间 | `respondent_view` + `confirm`（确认的是 active 行程条目里的开始时刻） | `test_plan_confirm_and_respondent_view`；演示第 5 步 |
| 一经确认，只有本人取消确认后才重新作为待确认请求排期 | `cancel_confirmation` 置回 pending 并清锁定时刻；已确认请求禁止编辑（`REQUEST_CONFIRMED_LOCKED`） | `test_cancel_confirmation_returns_request_to_pending_pool`、`test_confirmed_request_cannot_be_edited`；演示第 9 步 |
| 班次、车程或待确认请求变更后旧行程失效，已确认预约仍可查 | 三类写操作在同一 `BEGIN IMMEDIATE` 事务内调用 `_invalidate_active_locked`；`confirmed_appointments` 永久可查并标注所在行程状态 | `test_shift_change_invalidates_active_itinerary`、`test_travel_and_pending_request_changes_invalidate`；演示第 6 步 |
| 已失效行程不能接受新确认 | `confirm` 要求存在 active 行程且条目在其中，否则 `409 NO_ACTIVE_ITINERARY`；invalid 行程禁止启用 `ITINERARY_INVALID` | `test_invalid_itinerary_rejects_new_confirmation`；演示第 6 步 |
| 重排先尽量多保已确认预约按原时服务，再尽量多排待确认请求 | `plan_day` 字典序目标 `(已确认排上数, 总排上数)`，已确认请求只有锁定时刻一个候选 | `test_confirmed_priority_is_lexicographic`、`test_replan_keeps_confirmed_at_original_time_first` |
| 同优行程任选一份 | 确定性决胜（紧凑度+人员 id 次序），跨哈希种子结果一致 | 全量测试在 `PYTHONHASHSEED=0/1` 下均通过；`for seed in 0..7` 复跑演示脚本一致 |
| 行程列出每人访谈顺序、各访谈时间与到场人员 | 行程载荷含 `assignments` 与按人聚合的 `person_itineraries[].order` | 演示第 4 步“each working person has an ordered visit list” |
| 区分仍缺人手的已确认预约与尚未排上的待确认请求；前者保留原时、可再协调 | 载荷分 `unstaffed_confirmed`（带锁定时刻、`reason` 与 `missing_roles`）与 `unscheduled_pending`；协调视图同构 | `test_unstaffed_confirmed_keeps_time_and_is_recoordidable`、`test_coordination_view_lists_work_needed` |
| 调度员可更换到场人员 | `replace_staff` 在不重跑全局优化下换人，并复核班次边界、语种、双向车程与人员时间冲突 | `test_replace_staff_enforces_hard_rules`、HTTP 测试 `test_staff_replacement_over_http`；演示第 8 步 |
| 改班、启用行程、确认相互竞争可解释为同一操作先后顺序 | 进程内 `RLock` + SQLite `BEGIN IMMEDIATE` 写锁串行化所有变更，失效/确认/启用均在事务内完成 | 全部门店写操作经同一把锁；存储测试覆盖连续竞争场景 |
| 重启后仍能区分已确认预约与当前有效行程 | 状态全部落盘；重开 `SchedulingStore` 后 active 行程与 confirmed 预约分别可查 | `test_reopen_store_preserves_state`、HTTP `test_restart_distinguishes_confirmed_and_active_itinerary`；演示第 10 步真实子进程重启 |

### 10.2 数据模型（`service.sqlite3` 内，前缀 `sched_`）

- `sched_requests(id, survey_id, plan_date, respondent_id, area, avail_from,
  avail_to, duration_min, interpreter_required, language, status
  ∈ pending|confirmed, confirmed_start, confirmed_itinerary_id, seq, version, …)`，
  `UNIQUE(survey_id, plan_date, respondent_id)`；`seq` 是稳定登记序号，保证
  排程次序不依赖随机 id。
- `sched_shifts(id, survey_id, plan_date, person_id, role
  ∈ interviewer|interpreter, shift_from, shift_to, start_area, end_area,
  languages_json, version, …)`，`UNIQUE(survey_id, plan_date, person_id)`。
- `sched_travel(survey_id, plan_date, from_area, to_area, travel_min, version, …)`，
  有向主键，同区不登记（恒为零）。
- `sched_itineraries(id, survey_id, plan_date, status ∈ draft|active|invalid,
  plan_json, generation, superseded_by, invalidated_reason, …)` 与
  `sched_itinerary_entries(itinerary_id, request_id, seq, start_min, end_min,
  interviewer_id, interpreter_id)`。行程快照不可变改写；换人只改当前 draft/active。

### 10.3 排程时序与失效语义

1. 登记/修改请求、班次、车程：短事务 `BEGIN IMMEDIATE` 写库，并在同事务把
   当天 active 行程置 `invalid`（记录 `invalidated_reason`）。
2. 生成行程：读取当天全部请求/班次/车程 → `plan_day` 精确搜索 → 写 draft
   行程与条目，另跑一次“仅已确认”诊断计划，用于区分
   `missing_qualified_shift`（无班次能独立覆盖）与 `resource_contention`
   （班次够但已确认预约互相争抢）。
3. 启用：把目标置 active，原 active 置 invalid 并记 `superseded_by`。
4. 确认：只接受 active 行程里存在的条目，锁定该条目的开始时刻；取消确认
   后请求回到 pending 池并使 active 行程失效。
5. 重排：已确认请求只能在锁定时刻排，排不上的保留原时进入
   `unstaffed_confirmed`；待确认请求在已确认目标达成后再最大化。

### 10.4 一键演示剧情（`bash run_scheduling_demo.sh`，81 项断言）

产物在 `runs/scheduling-demo/`：`service.sqlite3`、两代服务日志、
`SCHEDULING_DEMO_RESULT.json`。剧情依次覆盖：建调查/角色 → 登记 4 个请求
（含两个维吾尔语口译需求、一个 B 片区、一个紧窗口跨片区）→ 有向车程 →
5 个班次 → 生成启用行程 → 4 名受访者确认 → **场景 A：口译员 ip1 改晚班，
旧行程失效、新确认被拒、重排保留可覆盖预约原时、失去口译的住户列入协调**
→ 恢复口译班后重新协调 → **场景 B：唯一可及口译员在 B 片区且 B→A 车程
90 分钟，赶不上 r-cross 的 09:00 窗口，该已确认预约保留原时标记缺口译，
新增 A 片区口译员后同一时刻重新排上** → 调度员换人（含角色不符 400）→
受访者取消确认回到待排池 → 真实子进程重启后区分 confirmed 预约与 active 行程。

### 10.5 排班域路由与错误码

| 方法 | 路径 | 角色 | 说明 |
|---|---|---|---|
| POST | `/scheduler/surveys/{sid}/days/{date}/requests` | scheduler | 登记访谈请求 |
| GET | 同目录 `/requests` | scheduler | 列出当天请求（按登记序号） |
| GET/PUT | `/scheduler/requests/{id}` | scheduler | 查看/修改待确认请求（已确认锁定） |
| POST | `/scheduler/surveys/{sid}/days/{date}/shifts` | scheduler | 登记人员班次 |
| GET | 同目录 `/shifts` | scheduler | 列出班次 |
| GET/PUT | `/scheduler/shifts/{id}` | scheduler | 查看/改班（改后行程失效） |
| PUT | `/scheduler/surveys/{sid}/days/{date}/travel` | scheduler | upsert 有向单程车程 |
| GET | 同目录 `/travel` | scheduler | 列出车程 |
| POST | `.../itineraries/generate` | scheduler | 生成 draft 行程（含协调清单） |
| GET | `.../itineraries` 与 `/scheduler/itineraries/{id}` | scheduler | 行程列表/详情（含每人顺序） |
| POST | `/scheduler/itineraries/{id}/activate` | scheduler | 启用行程（旧 active 失效） |
| POST | `/scheduler/itineraries/{id}/entries/{rid}/replace-staff` | scheduler | 更换到场访谈员/口译员 |
| GET | `.../coordination` | scheduler | 缺人手已确认 + 未排上待确认协调视图 |
| GET | `/scheduler/surveys/{sid}/confirmed-appointments[?date=]` | scheduler | 全部已确认预约（含失效行程上的） |
| GET | `/respondent/surveys/{sid}/days/{date}/arrangement` | respondent | 本人当前安排 |
| POST | 同目录 `/confirm` | respondent | 确认所见行程的开访时间 |
| POST | 同目录 `/cancel-confirmation` | respondent | 本人取消确认，回到待排池 |

新增错误码：`BAD_PLAN_DATE/BAD_MINUTE/BAD_DURATION/BAD_AVAILABILITY/BAD_AREA(400)`、
`BAD_LANGUAGE/BAD_LANGUAGES/BAD_SHIFT_ROLE/BAD_SHIFT_WINDOW(400)`、
`REQUEST_EXISTS/SHIFT_EXISTS(409)`、`REQUEST_NOT_FOUND/SHIFT_NOT_FOUND/
ITINERARY_NOT_FOUND/ENTRY_NOT_FOUND(404)`、`REQUEST_CONFIRMED_LOCKED(409)`、
`NO_ACTIVE_ITINERARY/REQUEST_NOT_IN_ITINERARY/ITINERARY_INVALID(409)`、
`ACTOR_ROLE_UNSUITABLE(400)`、`NO_SHIFT/ROLE_MISMATCH/LANGUAGE_UNSUPPORTED/
SAME_PERSON_TWO_ROLES(400)`、`SHIFT_CANNOT_COVER/PERSON_ALREADY_BOOKED(409)`、
`TRAVEL_DIRECTION_MISSING(409)`、`SCHEDULING_TOO_COMPLEX(503)`。

### 10.6 测试与手工操作

```bash
bash run_tests.sh                                  # 全量（含排班 42 个用例）
python3 -m unittest tests.test_planner -v          # 纯排程引擎（16 个）
python3 -m unittest tests.test_scheduling_store -v # 存储/失效/确认/并发/迁移/重启（20 个）
python3 -m unittest tests.test_scheduling_api -v   # HTTP + RBAC + 真实重启（6 个）
bash run_scheduling_demo.sh                        # 两个指定场景端到端演示（81 项断言）
bash scripts/scheduling_curl_walkthrough.sh        # 手工 curl 全流程
```
