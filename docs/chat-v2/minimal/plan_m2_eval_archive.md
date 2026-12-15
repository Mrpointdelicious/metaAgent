# 方案 M2：面向 Eval 与 Iteration 的永久全链路对话留档实施方案

> **版本说明（2026-12-14）**　本页保留早期 PostgreSQL 方案供追溯。当前实施以 [MySQL 三表设计](plan_m2_mysql_revision.md) 为准。可直接查阅 [Trace 数据契约](plan_m2_mysql_revision.md#trace-v1)、[M1 采集点](plan_m2_mysql_revision.md#trace-hooks)、[计时与封存](plan_m2_mysql_revision.md#trace-lifecycle) 和 [八项验收](plan_m2_mysql_revision.md#trace-checks)。MetaAgent 仅借用 Dify 接口格式，不调用 Dify 平台。

> **定位与前置依赖**：M2 在 **M1 上线稳定后**独立实施，不改变任何对外聊天/历史 HTTP 契约。目标是为每一次已受理的聊天运行留存完整、可复盘、可核对的永久离线档案（完整患者原话、逻辑工具调用、全部后端 I/O、全部模型轮次、双格式回复、全终态与动作交付轨迹），并严格控制在线延迟、不阻断核心医疗对话、不泄漏安全凭据与受限动态记忆。

---

## 1. 目标与核心原则

1. **高保真 Eval 数据**：单轮一条不可变归档，包含未截断原话、逻辑工具原始参数（不被适配器覆盖）、每次真实后端请求/缓存命中/重试（包括 `_read_report` 先分析再制图、`artifact_available` HEAD→Range GET、`scene` 1+4、`doctors` 登录与查询、`MaxKB` 并行召回、问诊 HTTP、记忆工具）、全部 LLM 轮次原始输入输出（含 `model_text` 改写前原文、问诊 9 处直调与规划/事实选择器、中途失败前的已完成轮次）以及新旧双格式答复对比。
2. **2-Commit 轻量同库 Outbox（低延迟 + 崩溃可恢复）**：
   * 放弃“容器本地临时文件 Spool”（容器重建易丢）和“每一步调用同步 COMMIT”（单轮 30+ 次串行事务放大延迟与队头阻塞）。
   * 采用同库 PostgreSQL `chat_archive_outbox`，在线热路径**每轮仅 2 次短事务**：受理提交 1 次 `started`，终态封口批量提交 1 次 `terminal`；执行期所有轨迹在内存 `RunTrace` 增量累积（0 额外 DB 往返、零并发阻塞）。
   * 默认 `turn_archive_mode = "best_effort"`（数据库健康时可靠提交，Outbox 异常时告警降级，**绝不因离线 Eval 故障导致线上患者/医生问诊 503 或掐断 SSE**）；合规强审计环境可切 `strict`。
3. **严格 Append-Only + 最小侵入采集**：
   * 正式正文表 `chat_turn_archive` 仅 `INSERT ... ON CONFLICT (run_id) DO NOTHING`，动作交付状态演进独立追加到 `chat_turn_delivery_events`。
   * 底层真实 HTTP 尝试通过 `httpx` `AsyncBaseTransport` 包装器 + `ContextVar` 在 **2–3 个集中点**自动采集，无需侵入修改 20+ 业务适配器。
4. **安全与隐私边界**：
   * 仅剥离认证密钥、Token、密码、`access_grant` 签名参数、登录响应与越权候选，保留患者业务原话与获准工具业务正文；
   * 遵守 [MySQL记忆设计.md](file:///D:/Project/metaAgent/docs/患者记忆系统/MySQL记忆设计.md#L81)，动态偏好/健康记忆注入块与报告页块在归档中仅记来源标识、版本、使用状态与省略原因，不把动态注入正文持久化绕过时效限制；
   * 不对外暴露 HTTP 归档查询接口，仅提供专用只读账号 + 受控离线 CLI 导出 JSONL。

---

## 2. 架构与数据流

```mermaid
flowchart TD
    subgraph Capture["1. 低侵入调用期采集（内存 RunTrace，0 额外 DB 往返）"]
        CTX["RunContext.trace [ContextVar 关联]"]
        HTTP["TracedAsyncTransport (httpx 包装器)<br/>自动捕获全部真实 HTTP 尝试<br/>(ai_webapi / HEAD+Range / scene 1+4 /<br/>doctors / consultation / maxkb)"]
        TOOL["逻辑工具与缓存入口<br/>invoke_tool / DomainDispatcher /<br/>memory awrap_tool_call / 缓存命中"]
        LLM["增量模型采集<br/>awrap_model_call + invoke_traced_model<br/>(覆盖问诊 9 处 + 规划器 + 事实选择器)"]
    end

    subgraph OnlineCommits["2. 在线 2-Commit 轻量交接"]
        START["① 受理: 写 started (state=open)<br/>原话 / 租户属主线程 / 协议格式"]
        TERM["② 封口 (finalize_once):<br/>清洗并批量写 terminal + 置 started=sealed<br/>覆盖成功/失败/超时/取消"]
        DELIV["SSE mark_dispatched / disconnect / close<br/>独立追加交付事件"]
    end

    subgraph Postgres["3. PostgreSQL 独立归档表（无在线 TTL）"]
        OUT[("chat_archive_outbox<br/>started(open→sealed) + terminal")]
        ARC[("chat_turn_archive<br/>严格 Append-Only (DO NOTHING)")]
        DEV[("chat_turn_delivery_events<br/>(run_id, action_id, source_seq) 唯一")]
    end

    subgraph AsyncWorker["4. 后台异步汇总与离线导出"]
        AGG["ArchiveAggregator<br/>唤醒队列 + 定时扫描 + 指数退避重试<br/>同事务写正文并清理已消费 outbox"]
        REC["启动恢复扫描<br/>稳定游标扫 state='open' 的 started<br/>补写 restart_recovery 中断归档"]
        CLI["python -m meta_agent.archive.export<br/>租户收敛 + thread_id 隔离 + JSONL 导出"]
    end

    HTTP --> CTX
    TOOL --> CTX
    LLM --> CTX
    START --> OUT
    CTX --> TERM
    TERM --> OUT
    DELIV --> DEV
    OUT --> AGG
    AGG --> ARC
    OUT --> REC
    REC --> OUT
    ARC --> CLI
    DEV --> CLI
```

### 同一轮「生成训练报告」的采集树结构示例
```text
run R1
└─ model M1（awrap_model_call，原始 AIMessage，tool_call_id=T1）
   └─ logical C1  generate_irego_single_session_report（保留原始 arguments）
      ├─ backend B1  POST get_irego_session_analysis（TracedAsyncTransport + 关联 evidence E1）
      ├─ backend B2  POST generate_irego_single_session_report（关联 evidence E2）
      └─ backend B3  HEAD report.png → 405
         └─ backend B4  GET Range report.png → 206（fallback_of=B3，仅记状态/类型/字节数）
```
* **清晰分离计数**：`metrics.tool_calls` 维持现有在线口径；归档内独立统计 `logical_tool_count`、`http_attempt_count`、`cache_hit_count`、`model_call_count`。

---

## 3. 数据库表结构与约束

由 [migrate.py](file:///D:/Project/metaAgent/src/meta_agent/infrastructure/migrate.py) 在 LangGraph 表初始化之后执行幂等 `setup_archive_schema(dsn)` 创建以下三张表：

### 表 1：`chat_archive_outbox`（可靠交接表，确认归档后清理）
| 列名 | 类型与约束 | 说明 |
| --- | --- | --- |
| `id` | `BIGSERIAL PRIMARY KEY` | 稳定游标扫描主键 |
| `run_id` | `TEXT NOT NULL` | 运行 ID |
| `kind` | `TEXT NOT NULL CHECK (kind IN ('started', 'terminal'))` | 仅两类关键提交 |
| `state` | `TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'sealed', 'archived', 'quarantined'))` | 受理为 `open`；终态提交同事务置 `started` 为 `sealed`；汇总落库后删除或置 `archived` |
| `event_id` | `TEXT NOT NULL UNIQUE` | 幂等事件键 |
| `scope_key` / `request_key` / `request_digest` | `TEXT NOT NULL` | 作用域与请求幂等摘要 |
| `request_expires_at` | `TIMESTAMPTZ NOT NULL` | 原幂等窗口截止时间（不延长线上幂等） |
| `payload` | `JSONB NOT NULL` | 已清洗凭据的受理或终态整包载荷 |
| `payload_hash` | `TEXT NOT NULL` | 规范化内容 SHA-256，用于重复提交冲突核验 |
| `attempts` / `next_retry_at` / `last_error_code` | `INT` / `TIMESTAMPTZ` / `TEXT` | 后台汇总退避重试状态 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT now()` | 提交时间 |

* **关键唯一索引（解决动态 TTL 冲突问题）**：
  * `UNIQUE (run_id, kind)`：每个 run 最多 1 条 `started` 和 1 条 `terminal`。
  * `CREATE UNIQUE INDEX idx_archive_outbox_open_req ON chat_archive_outbox (scope_key, request_key) WHERE kind = 'started' AND state = 'open'`：仅对**尚未封口**的活动受理占位；终态提交瞬间将 `started` 置 `sealed`，**后台清理积压绝不阻塞 30 分钟后复用同名 `request_id`**。
  * `CREATE INDEX idx_archive_outbox_pending ON chat_archive_outbox (kind, state, next_retry_at, id)`：供后台汇总与启动恢复按 `id` 稳定游标分批扫描。

### 表 2：`chat_turn_archive`（永久不可变归档正文表）
* 主键 `run_id TEXT PRIMARY KEY`，写入强制 **`INSERT ... ON CONFLICT (run_id) DO NOTHING`**。
* 检索索引列：`request_id`, `thread_id`, `conversation_id`, `owner_key`, `tenant_id`, `end_user_id`, `role`, `client_id`, `branch`, `agent_id`, `profile_version`, `orchestration_mode`, `task_category`, `protocol`, `response_mode`, `response_format`, `status`, `has_error`, `error_code`, `archive_source` (`normal | cancelled | restart_recovery`), `trace_complete` (`BOOLEAN`), `created_at`, `completed_at`, `elapsed_ms`, `logical_tool_count`, `http_attempt_count`, `cache_hit_count`, `model_call_count`, `tool_names` (`TEXT[]`), `schema_version`, `content_hash`。
* JSONB 载荷列：`query` (`TEXT`, 未截断)、`raw_inputs`、`decision`、`plan`、`logical_tool_calls`、`backend_calls`、`llm_calls`、`turn_messages`、`clinical_steps`、`evidence_snapshots`、`events`、`answer_views`、`answer_raw_llm` (`TEXT`, `model_text` 改写前)、`answer_legacy` (`TEXT`)、`structured_response`、`metrics`、`missing_steps`。
* 索引：`created_at DESC`、`(thread_id, created_at ASC, run_id)`、`(conversation_id, owner_key, created_at ASC)`、`(tenant_id, role, branch, status, created_at DESC)`、`USING GIN (tool_names)`。

### 表 3：`chat_turn_delivery_events`（动作交付轨迹追加表）
* `event_id TEXT PRIMARY KEY`、`run_id TEXT NOT NULL`、`action_id TEXT NOT NULL`、`source_seq INT NOT NULL`、`kind TEXT NOT NULL CHECK (kind IN ('state', 'transport_closed'))`、`status TEXT` (`delivery_unknown | dispatched`)、`elapsed_ms DOUBLE PRECISION`、`transport TEXT` (`sse | blocking | recovery`)、`recorded_at TIMESTAMPTZ NOT NULL`。
* 唯一约束：`UNIQUE (run_id, action_id, source_seq)`；索引：`(run_id, action_id, source_seq ASC)`。
* 交付事件可早于或晚于正文入库，绝不回写修改 `chat_turn_archive`；重启恢复仅对尚未出现 `kind='transport_closed'` 的动作补记一次 `delivery_unknown` 并闭合。

---

## 4. 详细代码改动方案

### 组件 1 · 配置与归档包骨架

#### [MODIFY] [config.py](file:///D:/Project/metaAgent/src/meta_agent/config.py) & [.env.example](file:///D:/Project/metaAgent/.env.example)
```python
    # M2：永久 Eval 归档配置。
    turn_archive_enabled: bool = True
    # best_effort：在线 2-commit 异常时告警降级不阻断线上问诊；strict：强审计模式，受理/终态提交失败拒单或报错。
    turn_archive_mode: Literal["best_effort", "strict"] = "best_effort"
    turn_archive_queue_maxsize: int = Field(default=512, ge=16, le=10000)
    turn_archive_online_timeout_seconds: float = Field(default=1.5, gt=0, le=10)
    turn_archive_write_timeout_seconds: float = Field(default=5.0, gt=0, le=60)
    turn_archive_shutdown_flush_seconds: float = Field(default=5.0, gt=0, le=60)
    turn_archive_retry_interval_seconds: float = Field(default=30.0, gt=0, le=600)
```
* 内存模式测试另支持注入 `InMemoryTurnArchiveStore`（不依赖 Postgres，不写容器临时文件）。

#### [NEW] [archive/scrub.py](file:///D:/Project/metaAgent/src/meta_agent/archive/scrub.py)
* **持久化前清洗**（所有写往 `chat_archive_outbox`、`chat_turn_archive`、`chat_turn_delivery_events` 与导出的对象先清洗再算哈希）：
  1. 剥离认证密钥与凭据键（不区分大小写）：`authorization`、`cookie`、`set-cookie`、`password`、`passwd`、`token`、`access_token`、`refresh_token`、`identity_context_token`、`resource_context_token`、`api_key`、`apikey`、`apitoken`、`api_token`、`secret`、`bearer_token`、`access_grant`、`dsn`、`webyun_login_password` → `"[REDACTED]"`。
  2. 文本与嵌套 JSON 字符串、URL 查询参数（含重复参数与编码变体）剥离 `access_grant=`、`token=`、`apikey=`、`apitoken=`；完整保留患者业务原话、训练指标、病历与处方内容。
  3. **动态记忆保护**（对齐 [MySQL记忆设计.md](file:///D:/Project/metaAgent/docs/患者记忆系统/MySQL记忆设计.md#L81)）：在模型输入消息与系统提示词采集中，对动态注入的偏好块、健康记忆自述块与报告回源页块仅记录 `{"source_id", "version", "used": true, "omitted_reason": "dynamic_memory_policy"}`，不落盘受限动态块原文。
  4. **载荷状态标记 `payload_state`**：`full | redacted | scoped | metadata_only | truncated | unavailable`，附 `omitted_reason`、原始与保留字节数；单次业务响应沿用 `max_tool_response_bytes=2_000_000` 上限，二进制（如报告图片探测）仅记 `content_type` 与长度。

#### [NEW] [archive/models.py](file:///D:/Project/metaAgent/src/meta_agent/archive/models.py)、[store.py](file:///D:/Project/metaAgent/src/meta_agent/archive/store.py)、[writer.py](file:///D:/Project/metaAgent/src/meta_agent/archive/writer.py)
* `PostgresTurnArchiveStore` + `InMemoryTurnArchiveStore`：实现 `commit_started`、`commit_terminal`（同事务插入 `terminal` 并置 `started` 为 `sealed`）、`append_delivery_event`、`fetch_ready_outbox_batch`（按 `id` 稳定游标领取）、`materialize_archive_batch`（同事务 `INSERT INTO chat_turn_archive ... ON CONFLICT (run_id) DO NOTHING` + 冲突哈希核对 + 删除已消费 outbox 行）、`scan_open_started`（启动恢复用，按 `id` 稳定游标扫完）。
* `ArchiveAggregator`（`writer.py`）：
  * 在线侧提交 `terminal` 后发送非阻塞唤醒信号 `notify(run_id)`（队列满时直接丢弃通知，靠定时扫库补齐，不阻塞请求）。
  * 后台协程按批汇总，失败按 `0.5s / 2s / 5s` 退避，之后按 `turn_archive_retry_interval_seconds` 重试，不丢弃待办；超过安全字节阈值或内容哈希冲突时置 `quarantined` 并告警，不阻塞其他 run。
  * 优雅停机（`container.close()`）先等活动任务完成，再限时 `turn_archive_shutdown_flush_seconds` 排空汇总队列。

---

### 组件 2 · 低侵入调用期采集（传输层收口 + 4 个逻辑入口 + 模型统一封装）

#### [NEW] [archive/trace.py](file:///D:/Project/metaAgent/src/meta_agent/archive/trace.py)
* **`RunTrace`（挂在 `RunContext.trace`，不进入 Checkpoint 或 `RunRecord.metrics`）**：
  * 线程/协程安全内存记录器，配合两个 `ContextVar`：`CURRENT_RUN_TRACE` 与 `CURRENT_CALL_ID`（进入作用域 `set`，`finally` 中 `reset(token)`；显式传入线程池/并发子任务）。
* **`TracedAsyncTransport(httpx.AsyncBaseTransport)`（集中捕获全部真实出站 HTTP I/O）**：
  * 包装 [ai_webapi.py](file:///D:/Project/metaAgent/src/meta_agent/tools/ai_webapi.py#L109) 的共享 `httpx.AsyncClient`（自动覆盖 `AIWebApiClient` POST/目录、`artifact_available` HEAD+405 Range GET、`platform/scene.py` 1+4、`platform/doctors.py` 登录与查询、`ConsultationClient` 登录/GET/`fetch_details`）以及 [maxkb_native.py](file:///D:/Project/metaAgent/src/meta_agent/integrations/maxkb_native.py#L171)、`remote_knowledge.py`、`portfolio.py` 的 `httpx.AsyncClient`。
  * 自动记录每次真实网络尝试：`backend_call_id`、`parent_call_id`（取 `CURRENT_CALL_ID`）、`method`、无签名 `route_template`、耗时、HTTP 状态、`content_type`、响应字节数、错误类型；**不额外发请求、不提前耗尽流、不复制图片二进制**；匹配登录 URL（如 `/Login/Login`、MaxKB 登录）自动标 `payload_state="metadata_only"`，严禁采集登录响应体。
  * 领域层完成患者归属、机构范围、MaxKB 发布复核校验后，调用 `trace.attach_validated_payload(backend_call_id, evidence_id, scrubbed_payload, payload_state)` 关联已授权业务正文；未通过校验的响应仅保留 `payload_state="metadata_only"` 与拒绝原因。
* **`invoke_traced_model(ctx, model, prompt_or_messages, *, component, config=None)`**：
  * 增量记录模型调用起止、`component`、脱凭据输入、**`model_text()` 修改前的原始返回**、`tool_calls`、供应商 `usage_metadata`（缺失记 `None` 不补 `0`）、耗时与异常（含 `asyncio.CancelledError` 在收尾后继续向上传播）。

#### 精准接入点（最小改动面）
1. **[application/context.py](file:///D:/Project/metaAgent/src/meta_agent/application/context.py)**：新增运行时字段 `trace: RunTrace | None`、`protocol`、`response_mode`、`response_format`；在 `RunContext.call()` 记录网关步骤并关联 `CURRENT_CALL_ID`。
2. **[agent/tools.py](file:///D:/Project/metaAgent/src/meta_agent/agent/tools.py) & [execution/dispatcher.py](file:///D:/Project/metaAgent/src/meta_agent/execution/dispatcher.py)**：
   * `invoke_tool` 入口绑定 `CURRENT_CALL_ID`，**在 `_adapter` 替换 `TaskResult` 前深拷贝原始 `args`**，退出时记录逻辑工具结果、压缩给模型的 `compact_output`、`evidence_ids`、事实与异常；
   * `_read()` 缓存命中与 [domains/doctors.py](file:///D:/Project/metaAgent/src/meta_agent/domains/doctors.py#L67) 缓存命中记录 `cache_hit=True`（实际 HTTP 数为 0）。
3. **[agent/runtime.py](file:///D:/Project/metaAgent/src/meta_agent/agent/runtime.py)**：
   * `RoleContextMiddleware.awrap_model_call` 逐轮增量记录系统提示词（剥离动态记忆原文块）、输入消息、可用工具名、原始 `AIMessage`、用量与异常；
   * `RoleContextMiddleware.awrap_tool_call` 记录绕过 `invoke_tool` 的 `manage_patient_preference` / `manage_patient_health_memory` 工具状态、条目 ID 与版本（遵守动态记忆边界）；
   * `SingleAgentRuntime._run()` 在追加 `HumanMessage` **之前**记录 `input_count`，在 `model_text(answer)` **之前**采集 `answer_raw_llm`。
4. **9 处直调 `model.ainvoke()` 统一走 `invoke_traced_model`**：
   * 问诊：`consultation_room/__init__.py`（分类器）、`medical_record.py`、`invite_doctor.py`、`medical_order.py`、`prescription.py`（3 处）、`scale_assessment.py`（2 处）；
   * 计划分支：`planning/parser.py`、`application/composer.py`。

---

### 组件 3 · 受理、统一封口、交付事件与启动恢复

#### [MODIFY] [service.py](file:///D:/Project/metaAgent/src/meta_agent/application/service.py) & [events/stream.py](file:///D:/Project/metaAgent/src/meta_agent/events/stream.py)
* **受理（`start()`）**：通过鉴权、幂等与会话选择并保存 `RunRecord` 后，提交轻量 `started` 到 `chat_archive_outbox`（`best_effort` 下超 `1.5s` 或 DB 报错记指标降级继续；`strict` 下返 503）。
* **统一封口（`finalize_once(ctx)`）**：按 `run_id` 串行执行，统一覆盖 `_complete`、`cancel`（含启动前取消）、超时、失败、澄清与关机：
  1. 冻结终态与 `completed` 事件；
  2. 基于内存中已完整的 `ctx.trace` 与双格式纯函数投影组装 `terminal` 载荷（无外部调用、不回查可能过期的 `evidence`），提交 `commit_terminal`（同时置 `started` 为 `sealed`），再发出 `completed` 与唤醒 `archive_writer.notify(run_id)`。
* **启动恢复（`recover_interrupted_runs()`）**：在 [container.py](file:///D:/Project/metaAgent/src/meta_agent/infrastructure/container.py) 取得单实例租约后、开放流量与启动 `cleanup_loop` 前执行：
  * 按 `id` 稳定游标扫完 `chat_archive_outbox WHERE kind = 'started' AND state = 'open'`；
  * 对未闭合运行核对在线 `runs` 与 `run_views`，生成 `status="cancelled", error_code="process_interrupted", archive_source="restart_recovery", trace_complete=False` 的 `terminal` 提交封口；若原 `request_expires_at > now()` 同步修正对应在线 `runs` 与未闭合动作交付状态（补记一次 `delivery_unknown` + `transport_closed`）。
  * `start()` 命中重启后重试分支复用同一恢复函数，确保不重复收尾。
* **交付事件（`events/stream.py`）**：
  * 动作发射时记录 `source_seq=1, kind='state', status='delivery_unknown'`；
  * SSE 帧 `yield` 后由 `mark_dispatched` 追加 `source_seq=2, kind='state', status='dispatched'`；
  * 正常结束追加 `kind='transport_closed'`，断线追加 `kind='state', status='delivery_unknown'` + `kind='transport_closed'`。

#### [MODIFY] [migrate.py](file:///D:/Project/metaAgent/src/meta_agent/infrastructure/migrate.py) & [container.py](file:///D:/Project/metaAgent/src/meta_agent/infrastructure/container.py)
* `migrate.py` 建三张归档表与索引；`container.py` 通过 `AsyncExitStack` 管理独立小连接池（`min_size=1, max_size=4`）、`ArchiveAggregator` 生命周期与启动恢复。

---

### 组件 4 · 离线受控导出 CLI 与数据治理

#### [NEW] [archive/export.py](file:///D:/Project/metaAgent/src/meta_agent/archive/export.py)
* 命令：`uv run python -m meta_agent.archive.export`
* 筛选参数：`--since`、`--until`、`--tenant-id`、`--end-user-id`、`--owner-key`、`--thread-id`、`--conversation-id`、`--run-id`、`--role`、`--branch`、`--status`、`--tool`、`--has-error`、`--trace-complete`、`--limit`、`--format {full,summary}`、`--out <path.jsonl>`。
* **跨用户隔离硬规则**：
  * 先按导出者被授权租户范围过滤，CLI 参数只能继续收窄；
  * 若指定 `--conversation-id` 且命中多个 `owner_key` 或 `thread_id`，**在创建输出文件前直接报错退出**，要求补充 `--thread-id` 或 `--owner-key`；
  * 按 `(thread_id, created_at, run_id)` 稳定排序，每行必含完整隔离键与按 `kind='state'` 最大 `source_seq` 归并后的 `final_action_delivery`；
  * `summary` 模式省略患者原文、模型消息与后端正文，`full` 模式输出已清洗的完整允许载荷；
  * 每次执行输出不含原话与凭据的结构化导出审计日志。

#### 数据库权限与运维治理
> [!WARNING]
> 上线前须在 PostgreSQL 完成权限隔离与运维配置：
> 1. **账号分权**：应用账号 `meta_agent_app` 仅对 `chat_turn_archive` 授 `INSERT, SELECT`（禁止 `UPDATE/DELETE`），对 `chat_turn_delivery_events` 授 `INSERT, SELECT`，对 `chat_archive_outbox` 授正常领取与确认删除权限；离线导出专用只读账号 `meta_agent_eval_ro` 仅授 `SELECT`。
> 2. **加密与目录保护**：PostgreSQL 数据卷、备份文件及导出目录开启加密并限定访问权限（`0600`）。
> 3. **受控主体删除 SOP**：由 DBA 按 `(tenant_id, end_user_id)` 或 `(thread_id, run_ids)` 联表清理，覆盖 `chat_archive_outbox`、`chat_turn_archive`、`chat_turn_delivery_events` 及 M1 在线表，禁止仅凭 `conversation_id` 跨户误删。

---

## 5. M2 验证计划

### 新增自动化测试
1. **`tests/test_turn_archive.py`**：
   * **传输层独立对账**：通过 `httpx.MockTransport` 统计真实出站次数，分别验证报告（2 POST + HEAD 405 + Range GET）、场景（1+4）、医生（登录缓存 + 名单缓存 + 未命中）、问诊（登录脱敏 + GET + `fetch_details`）、MaxKB（并行召回 + 发布复核过滤）与归档 `backend_calls` 数量及 `parent_call_id` 1:1 吻合；纯缓存命中时 `http_attempt_count == 0`。
   * **全量逻辑参数与增量 LLM 轨迹**：验证 `_adapter` 覆盖 `TaskResult` 后归档仍保留原始 `arguments`；验证本轮 `HumanMessage` 完整存在、中途超时/取消前已完成的模型轮次不丢失、`answer_raw_llm` 为 `model_text()` 修改前原文、问诊 9 处直调与规划/事实选择器均入档、缺失用量记 `None`。
   * **凭据与动态记忆零泄漏**：人工植入 Bearer Token、`access_grant`、问诊登录密码/JWT、越权候选与动态偏好/健康记忆块，扫描 `outbox`、`chat_turn_archive`、`delivery_events`、日志与 `full/summary` 两种导出，确认零敏感凭据泄漏、动态记忆仅留元信息，且 >2000 字符的患者原话与业务正文完整保留。
   * **CLI 跨属主隔离导出**：两个不同属主使用相同 Native `conversation_id`，验证仅传 `--conversation-id` 时拒绝输出且不创建空文件，补 `--thread-id` 后隔离导出并准确归并 `final_action_delivery`。
2. **`tests/infrastructure/test_archive_recovery.py`**（隔离 PostgreSQL 测试库）：
   * **崩溃与恢复**：模拟在受理后、终态提交前、终态提交后（汇总前）强杀进程，验证启动恢复扫描补写 `restart_recovery` 归档（`trace_complete=False`）、已提交终态精确落入 `chat_turn_archive`（`DO NOTHING` 幂等不覆盖）、未闭合传输补记一次 `delivery_unknown` + `transport_closed`。
   * **故障降级与无阻塞**：模拟 `chat_archive_outbox` 超时/断开，验证 `best_effort` 模式下在线聊天仍正常返回（延迟受 `1.5s` 上限收敛），`strict` 模式下拒绝受理返回 503；模拟后台汇总人工延迟 2 秒与队列满，验证在线响应 p95 不受后台汇总拖累，待办通过定时扫库全部补齐。
   * **幂等窗口解耦**：终态 `sealed` 后即使后台未清理 outbox，超过 30 分钟复用相同 `request_id` 不触发唯一索引冲突。

### 执行命令
```powershell
uv run pytest tests/test_turn_archive.py tests/infrastructure/test_archive_recovery.py
uv run pytest
uv run ruff check src tests
```

### 上线前压测与交付物
* 隔离 PostgreSQL 压测对比 `turn_archive_enabled=false` vs `true` 的首帧/终帧 p50、p95、p99 延迟增量，确认 2-Commit 在线开销在可接受预算内；
* 交付：`migrate` 建表与分权验证记录、独立 I/O 计数对账表、强杀恢复报告、合成线程的 `full`/`summary` 导出样例。
