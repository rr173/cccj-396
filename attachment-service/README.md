# 社区调查附件上传与访问服务（可复跑）

一个**仅依赖 Python 3.10+ 标准库**的附件服务，实现社区调查中心在断线采集、
断点续传、受访者授权/撤回、争议保全、公开索引失效与清理留存等场景下的全部
硬性规则，并附带一个用**真实小文件**端到端验证所有不变量的可复跑演示。

- 技术栈：`http.server.ThreadingHTTPServer` + SQLite（WAL）+ 本地文件存储
- 无第三方依赖、无需联网、无需 pip
- 一键演示：`bash run_demo.sh`（约 10–20 秒，95 项断言全部通过）
- 单元/接口测试：`bash run_tests.sh`（11 个测试用例）
- 手工 curl 走查：`bash scripts/curl_walkthrough.sh`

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
# 方式一：一键端到端演示（推荐）。会清空并重建 runs/demo，启动真实服务子进程，
# 用 samples/survey-evidence.txt（416 字节）等真实文件走完所有场景。
bash run_demo.sh

# 方式二：直接调用模块（可指定目录/端口/保留数据）
python3 -m service.demo --data-dir runs/demo --port 18080

# 运行测试
bash run_tests.sh

# 可选：curl 手动走查（自动 bootstrap 固定令牌、起停服务）
bash scripts/curl_walkthrough.sh
```

成功时最后一行是：

```
##############################################################################
DEMO PASSED — 95 checks all succeeded
结果清单: /workspace/attachment-service/runs/demo/DEMO_RESULT.json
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
`demo-token-staff-01` 等固定令牌。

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

错误响应统一为 `{"error":{"code":"...","message":"...","details":{...}}}`，
常见码：`UNAUTHORIZED(401)`、`ROLE_REQUIRED/NOT_YOUR_*(403)`、
`ATTACHMENT_NOT_FOUND(404)`、`CHUNK_SIZE_MISMATCH/BAD_JSON(400)`、
`CHUNK_HASH_MISMATCH/FINAL_HASH_MISMATCH(422)`、
`ATTACHMENT_WITHDRAWN(410)`、`POST_WITHDRAWAL_COMPLETION_DENIED(409)`、
`DISPUTE_TARGET_MISMATCH(409)`、`PRESERVATION_ALREADY_ACTIVE(409)`、
`SURVEY_SEALED(409)`、`PRESERVATION_REQUIRED(403)`。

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
├── run_demo.sh                # 一键端到端演示（95 项断言）
├── run_tests.sh               # 全部 unittest
├── demo-transcript.txt        # 最近一次演示的完整输出转录
├── README.md
├── samples/                   # 真实小文件（演示上传的源文件）
│   ├── survey-evidence.txt    # 416B，场景 1/2 的相同内容
│   └── correction-note.txt    # 更正场景的不同内容
├── scripts/
│   └── curl_walkthrough.sh   # 可执行的 curl 手动走查
├── service/
│   ├── __init__.py
│   ├── errors.py              # ServiceError 与状态码助手
│   ├── store.py               # SQLite schema、领域规则、清理（核心）
│   ├── server.py              # 标准库 HTTP 服务与路由/鉴权
│   ├── cleanup.py             # 清理 CLI：python -m service.cleanup
│   ├── bootstrap.py          # 本地固定角色播种 CLI
│   └── demo.py                # 端到端可复跑演示与断言
├── tests/
│   ├── world.py               # 测试世界构造
│   ├── test_store.py         # 10 个存储/规则/重启测试
│   └── test_api.py            # 真实 HTTP 服务 + 重启模拟测试
└── runs/                      # 运行产物（演示数据、日志、结果 JSON）
```

## 7. 备注

- 本服务面向本地/可信内网的流程验证；令牌为演示用 Bearer 令牌，生产部署应
  替换为正式身份体系、TLS 与密钥管理，并把 `--data-dir` 放在受控存储上。
- 所有时间戳为 UTC ISO-8601（微秒），排序比较为同格式字符串比较。
- 演示与测试均不访问网络、不依赖已安装的第三方包；在全新 Python 3.10+
  环境中克隆目录即可复跑。
