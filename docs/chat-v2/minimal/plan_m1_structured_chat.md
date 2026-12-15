# 方案 M1：v1 聊天接口结构化改造与在线历史安全分层实施方案

> **M1 存储决策**　MySQL 保存长期聊天记录、会话目录、归属与桥接别名。PostgreSQL 负责有期限的运行状态、Context 和恢复数据。患者目前按单会话串行交互，复用现有会话锁。先在 MySQL 提交本轮消息和目录，再保存 PostgreSQL Context。两侧通过 `last_turn_id` 核对版本。结构化动作统一由首次业务 `message` 交付，上线后采用一级配置回滚。

---

配置、停写迁移、客户端示例和验证命令见 [M1 启用指南](README.md)。[MySQL 三表建表脚本](chat_history.sql)随方案保留，与[源码脚本](../../../src/meta_agent/infrastructure/chat_history.sql)同步。

## 1. 目标与范围

1. **同一 v1 地址开关切换结构化报文**：
   * 保持 `POST /v1/chat-messages`、`POST /compat/dify/v1/chat-messages`、`POST /v1/chat`（Dify 分支）、`GET /v1/messages`、`POST /v1/messages/query` 的 URL、请求体、消息外层与既有 `metadata.*` 透传字段不变。
   * 通过单一环境变量 `META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED`（默认 `false`）控制输出：开启时 `answer` 仅含纯文字，结构化业务字段放入 `metadata.{input_timestamp, actions, artifacts, clinical_events, table_markdown}`，响应头附加 `X-Chat-Response-Format: structured`（并配置 CORS 暴露）。
   * 遵循 [answer-extension.schema.json](answer-extension.schema.json) 与 [content.schema.json](../content.schema.json)，原生 `/v1/chat`、`/v1/runs/{run_id}/status`、`/v1/runs/{run_id}/cancel` 逐键保持原契约不变。
2. **MySQL 长期历史与 PostgreSQL 短期状态**
   * MySQL 采用三张表。`agent_conversation` 合并会话目录和授权绑定，`agent_conversation_turn` 每轮保存一行问答，`agent_conversation_alias` 维护桥接映射。用户查询列表和消息详情时以 MySQL 为准。
   * PostgreSQL 延续现有 LangGraph Store 和 Checkpoint。Context 默认保留 7 天，`runs`、`requests`、`evidence` 及新增的轻量 `run_views` 默认保留 30 分钟。详细边界见[存储矩阵](#31-数据保存位置和保留期)。
   * 存量回填与在线初始化共用规则。先按授权核对会话归属，再在 `_dispatch` 前用同一次读取的有效快照回填旧轮。新轮以 `run_id` 作为 `turn_id`。MySQL 末轮与 PostgreSQL 热态标记不一致时保留已提交的展示历史，本轮用空 `ConversationState` 安全冷启动。
   * 长期历史只保存获准展示的文字、表格和安全报告引用。报告成品归业务后端管理。聊天表过滤签名、令牌、可执行动作及临床原对象。
3. **受保护会话越权收口**：
   * 无论开关开/关，问诊会话、患者绑定会话、医院运营及资源授权会话均须严格校验当前授权范围，无权时列表隐藏、详情返回 404。

### M1 明确不做（留给 M2 或后续规划）
* 不建设 `chat_archive_outbox`、`chat_turn_archive`、`chat_turn_delivery_events` 及离线 CLI 导出（归入 **M2**）。
* 不改造全仓库 20+ 适配器的底层 HTTP/LLM APM 追踪埋点（归入 **M2**）。
* 本期使用 MySQL 三张常规表和基础索引承接现有 HTTP 分页。分库分表、冷热分层、自动清退及独立备份迁出留待容量评审。
* 多会话、多终端同时续聊的并发控制留待相应场景上线前评审。本期沿用单实例和现有按 `thread_id` 加锁的方式。

---

## 2. 知识空间严格隔离

**启用知识空间隔离后，`GET /v1/conversations` 必须显式提供当前 `space_id`。** 缺失、空串或全空白按缺少必填参数处理，返回 HTTP 422。此时直接结束请求，跳过历史迁移、索引检索和标题读取。即使旧会话本身缺少空间标识，也不能凭两个空值相等放行。

隔离启用条件与 [bind_access_scope](../../../src/meta_agent/orchestration/capabilities.py#L84) 一致。`knowledge_sources`、`knowledge_corpus_path` 或 `portfolio_enabled` 任一生效即启用。GET 从查询参数取 `space_id`，POST 从 `inputs` 按[现有别名规则](../../../src/meta_agent/orchestration/identity.py#L209)归一化。隔离关闭时沿用空间参数可选的行为。

| 请求 | 启用隔离后缺少有效空间参数 | 已提供当前空间 |
| --- | --- | --- |
| `GET /v1/conversations`、`POST /v1/conversations/query` | 422 | 先按当前空间和授权过滤，再计算游标与 `has_more`。无可见会话时返回 200 空页 |
| `GET /v1/messages`、`POST /v1/messages/query` | 422 | 仅返回获准的目标会话。跨空间或无权读取目标会话时返回 404 |

[历史查询入口](../../../src/meta_agent/api/routes.py) 先完成身份、角色与显式授权校验，再检查本次空间。由当前可信请求计算 `scope.scope_hash`，核对属主与 `binding.authorization_scope`。`owner_key` 只用于查找候选，禁止通过 `owner_match`、历史 `inputs` 或上次使用的空间补足权限。含业务目标的问诊、患者绑定和运营会话还须核验对应的患者、就诊或机构授权。普通问答在同一身份、角色、接入方和授权范围内可回看。位于问诊场景的普通问答还要重算目标指纹，证明未绑定患者或就诊。单凭手机号、位置或旧目录无法取得受保护的历史。格式开关两种取值共用这一规则。

---

## 3. 核心架构与数据分层

### 3.1 数据保存位置和保留期

#### MySQL 业务库

M1 新增以下三张 InnoDB 表，建议与[患者长期记忆](../../../src/meta_agent/memory/mysql.py#L31)共用现有 `project` 库，聊天仓储使用独立账号和连接池。实际库名由聊天 DSN 指定。三表共同维护一份用户可见的历史，本期长期保留。聊天记录和患者偏好、健康记忆分别管理。

| 表 | 主查询条件 | 数据与用途 |
| --- | --- | --- |
| `agent_conversation` | `owner_key + conversation_id` 或已核验的 `thread_id` | 会话标题、公开输入、授权绑定、分支、问诊上下文、创建与更新时间、`next_seq`、`last_turn_id`。供会话列表、鉴权和续聊定位 |
| `agent_conversation_turn` | `thread_id + seq`，按 `thread_id + turn_id` 去重 | 一行存一轮清洗后的问答、时间及 `display_json`。供消息页按顺序读取，支持相同内容的真实重复提问 |
| `agent_conversation_alias` | `owner_key + alias_key` | 外部应用会话到内部 `conversation_id` 的映射，普通与问诊分支各自定位 |

`owner_key` 由租户、用户、角色和接入方计算。`scope_hash` 表示当前授权范围，对应运行记录的 `scope_key` 和绑定的 `authorization_scope`。`thread_id` 由授权范围、Agent 类型、问诊上下文和会话 ID 组成的指纹定位。读写前核对当前访问权限。见[身份与授权范围](../../../src/meta_agent/orchestration/identity.py#L96)及[线程标识](../../../src/meta_agent/orchestration/identity.py#L225)。

#### PostgreSQL 运行库

生产沿用 [AsyncPostgresStore、AsyncPostgresSaver 和单实例租约](../../../src/meta_agent/infrastructure/container.py#L90)。[Repository](../../../src/meta_agent/infrastructure/repository.py#L82) 通过 `("metaagent-v1", kind, scope)` 与 `key` 访问 `store` 表，Checkpoint 由 LangGraph 单独管理。下表给出默认保留期。短期数据按各自写入时间与用途清理，历史回看不会续期。

| 运行对象 | `scope` / `key` | 默认保留期 | 保存边界 |
| --- | --- | --- | --- |
| `runs` | `scope_hash` / `run_id` | 每次保存后 30 分钟 | 原 `RunRecord` 所需的运行状态、事件、任务结果和交付状态。只支持本轮执行、状态、取消与短期重试 |
| `requests` | `scope_hash` / `fingerprint(request_id)` | 创建映射后 30 分钟 | 仅映射到 `run_id`。请求摘要校验和复用窗口沿用原规则 |
| `evidence` | `scope_hash` / `evidence_id` | 自采集起 30 分钟 | 保留原工具响应限制内、事实核验和报告恢复所需的 `EvidenceEnvelope.payload`、来源和版本。缓存只引用它 |
| `run_views`（M1 新增） | `scope_hash` / `run_id` | 每次保存后 30 分钟，随 `runs` 联动删除 | 本轮需要展示的事件对应的 `AnswerView`，存精简展示字段和引用，供两种 Dify 格式及只读重试使用 |
| `conversations` | `thread_id` / `state` | 成功保存 Context 后 7 天 | 存储外层记录 `expires_at` 和 `last_turn_id`，`value` 保存 `ConversationState`，含 `agent_messages`、问诊变量、`current_record` 和 `turns` 滑窗。默认最多 100 轮，每轮用户与助手文本各限 2,000 字符，模型消息按原预算裁剪 |
| Checkpoint | 运行级 `run_id` | 随运行清理 | 工作流执行与恢复状态。删除运行时联动清理对应检查点 |
| `cache` | `scope_hash` / 业务缓存键 | 档案、康复概览 300 秒，在线医生 30 秒 | 保存证据 ID 等临时复用信息。缓存和证据都有效时才命中。TTL 为 0 表示禁用 |
| `audit` | `runtime` / `run_id` | 7 天 | 原有运行状态、耗时、调用数等有限审计信息 |

**轻量化边界**　PostgreSQL 仅保留运行协议和恢复所需的有界数据。短期事件、证据和 Context 可能含本轮业务文本。禁止把全量历史、长期目录、报告文件、额外的原始响应副本或归档轨迹写入运行库。普通访问遵循现有 TTL，旧目录、绑定与别名仅供迁移读取，按原时限退出。

### 3.2 `run_views` 保存哪部分展示信息

一次运行可能有多个答复事件。`run_views` 按 `event_id` 保存这些事件的 `AnswerView`，包含正文展示所需的纯文字、时间戳、报告链接映射、表格或跳转任务引用。优先从现有事件与任务引用恢复数据，省略空值及可重复推导的内容。`EventEmitter` 在当前运行内维护视图，短期持久化仅服务于重试。历史页依赖保存当时投影到 MySQL 的 `display_json`。

| 用户操作 | 读取路径 |
| --- | --- |
| 首次接收 SSE | `EventEmitter.answer_views[event_id]` 与当前事件一起参与编码 |
| 在幂等窗口内用相同请求号重试 | `requests → runs + run_views`，按事件 ID 生成只读结果。旧运行或视图缺失时只提取能确认的展示内容，禁止从旧文本重建动作 |
| 刷新会话历史 | 先在 MySQL 核验 `agent_conversation`，再读取当页 `agent_conversation_turn`。仅需恢复报告地址时读取 PostgreSQL 有效证据。短期视图过期后仍能显示已保存的文字、时间和表格 |
| 在原会话继续提问 | 用 MySQL 绑定定位线程，比较 MySQL 主表与 PostgreSQL `conversations` 外层的 `last_turn_id`，再选择有效 Context 或安全冷启动 |

### 3.3 运行与历史数据流

```mermaid
flowchart TD
    AUTH["核验请求身份、当前空间与权限"] --> SEL["MySQL 定位会话绑定和桥接别名"]
    SEL --> LOCK["按 thread_id 加锁，读取热态快照并按需回填"]
    LOCK -->|读库异常或归属冲突| STOP["停止处理，返回对应错误"]
    LOCK -->|读取成功| CHECK{"Context 有效且末轮 ID 一致？"}
    CHECK -->|是| HOT["加载本线程 Context"]
    CHECK -->|否| COLD["空 Context 续聊"]
    HOT --> RUN["执行本轮 Agent、问诊或计划"]
    COLD --> RUN
    RUN --> EVT["事件与展示视图"]
    EVT --> TEMP[("PostgreSQL 短期运行、证据与视图")]
    EVT --> MSG["首次业务 message 交付获准动作"]
    RUN -->|正常保存| TX["MySQL 在同一事务中追加消息、更新目录与末轮 ID"]
    TX -->|已确认提交| CTX[("PostgreSQL 保存 Context 和同一末轮 ID")]
    TX -->|提交失败或待核实| ERR["停止推进 Context，按 turn_id 核实结果"]
    TX -->|提交成功| MYSQL[("MySQL 会话主表、逐轮表")]
    SEL -->|历史回看| PAGE["按授权读取当页"]
    MYSQL --> PAGE
    TEMP -->|可选的报告证据| PAGE
    PAGE --> HISTORY["只读历史响应"]
```

### 3.4 一次请求如何完成交付和留档

下图展开接口和工作流。上图展示两端的提交顺序。流式业务帧可能先于历史事务发出，客户端需要继续处理错误帧和最终状态。

```mermaid
flowchart TD
    IN["校验接入方、角色、患者或资源授权"] --> MODE{"请求类型"}
    MODE -->|回看| SPACE{"启用隔离且缺少当前空间"}
    SPACE -->|是| DENY["直接返回 422"]
    SPACE -->|否| AUTH["MySQL 核对归属、授权与空间，按需持锁补迁"]
    AUTH -->|无权| HIDE["列表隐藏，详情返回 404"]
    AUTH -->|通过| HIST["按游标读取当页，凭当前有效证据恢复报告"]
    HIST --> READ["只读展示，切换格式也不重放动作或临床事件"]
    MODE -->|聊天| REQ{"请求号与摘要匹配已有运行"}
    REQ -->|匹配| RETRY["读取运行，Dify 同时读取短期视图"]
    RETRY --> READ
    REQ -->|同号不同内容| CONFLICT["幂等冲突，停止执行"]
    REQ -->|新请求| SELECT["MySQL 定位会话与桥接别名，按需迁移有效旧窗口"]
    SELECT --> LOCK["持有线程锁，读取 MySQL 进度和 PostgreSQL 快照"]
    LOCK -->|读取或校验失败| STOP["停止执行并返回错误"]
    LOCK -->|读取成功| VER{"Context 有效且双方末轮 ID 一致"}
    VER -->|是| HOT["使用当前线程的上下文"]
    VER -->|否| COLD["保留会话 ID 和历史，用空状态续聊"]
    HOT --> DISPATCH["_dispatch"]
    COLD --> DISPATCH
    DISPATCH --> DEFAULT["普通问答，默认后处理收集报告、表格与跳转引用"]
    DISPATCH --> ROOM["问诊分类，基础问答或场景指令"]
    DISPATCH --> CLINICAL["病历、邀请医生、处方、量表、医嘱、结束问诊"]
    DISPATCH --> PLAN["计划分支 ResponseComposer，保留回复修订关系"]
    DEFAULT --> EMIT["EventEmitter 核验来源，冻结动作 ID 和顺序"]
    ROOM --> EMIT
    CLINICAL -->|按处理器白名单校验| EMIT
    PLAN --> EMIT
    EMIT --> RUN[("PostgreSQL 分开保存 runs 与 run_views")]
    RUN --> NATIVE["Native 维持原事件协议，快照过滤可执行动作"]
    RUN --> PROJ["chat_content 净化、投影和展示摘要"]
    PROJ --> LIVE["adapters/dify.py 增量 SSE"]
    PROJ --> FINAL["events/dify.py 阻塞或定稿 SSE"]
    LIVE --> MSG["结构化动作仅在首次业务 message 交付"]
    FINAL --> MSG
    MSG --> ENDING["流式发送后标记，收尾帧不再携带动作"]
    PROJ --> SAVE["正常完成后在会话锁内保存本轮"]
    SAVE --> TX["MySQL 事务追加逐轮记录并更新主表和 last_turn_id"]
    TX -->|结果未知| VERIFY["用同一 turn_id 回查主库，仅重试存储"]
    VERIFY -->|仍无法确认| FAIL["报告保存失败，停止推进 Context，不重跑业务"]
    TX -->|已确认| PG["PostgreSQL 保存 Context 与同一末轮 ID"]
    VERIFY -->|已确认| PG
    PG -->|保存失败| NEXT["保留已提交的历史，下轮重新核对版本"]
```

问诊基础分支与六个专门处理器均进入服务端 M1 流程。沿用上游工作流的业务行为和事件名，量表仍按现有 `prescription_*` 事件处理。旧格式下继续生成原有的兼容报文。实时链路已经发送的消息无法撤回，后续保存失败时通过 `chat_history_save_failed` 提示核实，未交付的数据和只读重试不会再下发动作。

---

## 4. 详细代码改动方案

> [!NOTE]
> 所有新增 `.py` 文件前 5 行须包含 `创建日期：YYYY-MM-DD` 与 `文件功能：...`，满足 [test_source_headers.py](../../../tests/test_source_headers.py)。

### 组件 1 · 配置、CORS 与 Schema

#### [MODIFY] [config.py](../../../src/meta_agent/config.py) & [.env.example](../../../.env.example)
* 保留单一输出格式开关。新增一项独立的聊天历史 MySQL 连接配置，生产环境通过 `META_AGENT__CHAT_HISTORY_MYSQL_DSN` 注入。`.env.example` 只给占位值。PostgreSQL 仍使用原有连接和 TTL 配置。

```python
    chat_structured_response_enabled: bool = False
    chat_history_legacy_read_enabled: bool = True
    chat_history_mysql_dsn: SecretStr = SecretStr("")
```

#### [MODIFY] [container.py](../../../src/meta_agent/infrastructure/container.py) 与 [migrate.py](../../../src/meta_agent/infrastructure/migrate.py)

* 通过 `AsyncExitStack` 管理独立的 `aiomysql` 连接池，注入 `MySQLChatHistoryRepository`。采用 `utf8mb4` 和 UTC。聊天历史连接独立于 `patient_memory_enabled` 及其凭据。患者记忆功能关闭时，聊天历史仍正常工作。
* 生产要求两端可用。启动和就绪检查验证 PostgreSQL 运行存储以及 MySQL 聊天表和所需字段。MySQL 不可用时，历史与会话选择返回明确的依赖故障，禁止回退到旧 PostgreSQL 绑定放行。开发及单元测试可显式注入内存历史仓储。
* 既有 `migrate` 入口负责 PostgreSQL 运行表和 Checkpoint。MySQL 增量 DDL 由部署账号在目标库执行，应用账号仅授聊天表所需的查询、写入、更新权限。

#### [MODIFY] [app.py](../../../src/meta_agent/app.py)
* `CORSMiddleware` 补充 `expose_headers=["X-Chat-Response-Format", "X-Run-ID"]`。

#### [MODIFY] [answer-extension.schema.json](answer-extension.schema.json)
* 第 45 行补 `"input_timestamp": false`；第 100–101 行给 `display_url`、`page_url` 补 `"minLength": 1`。

---

### 组件 2 · 内部视图与在线展示历史模型（零改动旧严格模型）

#### [MODIFY] [contracts.py](../../../src/meta_agent/contracts.py)
* **`RunRecord`、`ConversationState`、`ConversationBinding` 保持原字段零修改**。
* 新增内部模型：
```python
class ReportLinks(StrictModel):
    display_url: str | None = None
    page_url: str | None = None


class AnswerView(StrictModel):
    text: str
    input_timestamp: str | None = None
    report_links: dict[str, ReportLinks] = Field(default_factory=dict)
    table_markdown: str | None = None
    open_history_task_id: str | None = None
    open_history_action_id: str | None = None
    open_history_command_order: int | None = None
    clinical_event_name: str | None = None


class TurnArtifactRef(StrictModel):
    """在线展示历史中的安全报告引用：不存签名 URL，读取时从当前有效 evidence 恢复。"""

    artifact_ref: str
    evidence_id: str
    expires_at: str | None = None
    page_url: str | None = None


class TurnDisplaySummary(StrictModel):
    text: str = ""
    input_timestamp: str | None = None
    table_markdown: str | None = None
    artifacts: list[TurnArtifactRef] = Field(default_factory=list)


class HistoryTurn(StrictModel):
    turn_id: str  # 新轮用 run_id；迁移旧轮由来源、线程、原序号和快照摘要派生
    seq: int      # 从 0 单调递增，兼容外部游标 conversation_id:seq
    user: str
    assistant: str
    created_at: int
    display: TurnDisplaySummary | None = None


class ConversationProgress(StrictModel):
    source: Literal["bound_v2", "pre_v2", "new", "unavailable"] = "new"
    source_count: int = 0
    next_seq: int = 0
    last_turn_id: str | None = None  # 空会话为 None，已有轮次时指向最新已提交轮次
```

---

### 组件 3 · MySQL 聊天仓储与 PostgreSQL 短期状态

#### 3.1 新增 MySQL 三表与聊天仓储

[三表 DDL](../../../src/meta_agent/infrastructure/chat_history.sql) 和[聊天仓储](../../../src/meta_agent/infrastructure/chat_history.py) 独立于患者记忆。`MySQLChatHistoryRepository` 负责会话选择、别名解析、目录查询、逐轮追加、消息分页和存量导入。`ConversationProgress` 是主表中几个字段的读写模型，`HistoryTurn` 对应一行消息。两者都按当前线程读取。

| 表 | 主要字段 | 唯一性与索引 |
| --- | --- | --- |
| `agent_conversation` | `id, owner_key, conversation_id, thread_id, authorization_scope, access_version, agent_kind, consultation_context, consultation_id, position, origin_default_conversation_id, source_app, caller_conversation_id, space_id, name, public_inputs, status, source, source_count, next_seq, last_turn_id, created_at, updated_at`。按已核验信息补充 `tenant_id, end_user_id, role, client_id` | 主键 `id`，唯一 `(owner_key, conversation_id)` 和 `thread_id`。目录索引 `(owner_key, authorization_scope, updated_at, id)` |
| `agent_conversation_turn` | `id, thread_id, turn_id, seq, user_text, assistant_text, display_json, created_at`。`display_json` 对应可选的 `TurnDisplaySummary` | 主键 `id`，唯一 `(thread_id, seq)` 和 `(thread_id, turn_id)`。序号从 0 递增 |
| `agent_conversation_alias` | `owner_key, alias_key, conversation_id, created_at`。`alias_key` 沿用外部应用、调用方会话号、分支、问诊上下文与授权范围的指纹 | 主键 `(owner_key, alias_key)`，通过 `(owner_key, conversation_id)` 关联同一属主的主表记录 |

* 主表 `owner_key` 对应 `ConversationBinding.owner`。按[现有会话模型](../../../src/meta_agent/application/chat_sessions.py)还原其余字段。新建会话从可信请求写入身份列。旧记录只有指纹时，无法反推的明文字段允许为空，待同一属主且通过授权的访问补齐。权限判定始终核验主表绑定和当前请求。
* `id`、`seq` 与 `next_seq` 使用无符号大整数。`conversation_id` 支持现有 160 字符上限和 Native 自定义值，桥接字段按原 256 字符上限处理。外部标识区分大小写并精确比较。`public_inputs`、`display_json` 使用 JSON。时间以 UTC 保存，HTTP 层沿用原 Unix 秒格式。
* `name` 和 `public_inputs` 逐项清洗后保存，标题沿用首次提问前 50 字符。`user_text`、`assistant_text`、`display.text` 各最多 2,000 字符，`input_timestamp` 最多 30 字符，`table_markdown` 最多 12,000 字符，`artifacts` 最多 10 项。超长表格明确标记内容有省略。`display_json` 只保留可展示字段和安全引用，禁存整份模型消息、运行对象、附件字节和临床操作对象。

##### `agent_conversation`

| 字段 | MySQL 类型 | 允许空值 | 用途 |
| --- | --- | --- | --- |
| `id` | `BIGINT UNSIGNED` | 否 | 主键，兼作同一更新时间的分页排序键 |
| `owner_key` | `CHAR(64)` | 否 | 租户、用户、角色和接入方对应的属主指纹 |
| `tenant_id` | `VARCHAR(256)` | 是 | 租户 |
| `end_user_id` | `VARCHAR(160)` | 是 | 终端用户 ID |
| `role` | `VARCHAR(32)` | 是 | 活动角色 |
| `client_id` | `VARCHAR(256)` | 是 | 接入方 |
| `conversation_id` | `VARCHAR(160)` | 否 | 外部可见的会话号，与属主共同唯一 |
| `thread_id` | `CHAR(64)` | 否 | 唯一的内部线程指纹，与运行态的存储键一致 |
| `authorization_scope` | `CHAR(64)` | 否 | 本次授权范围指纹 |
| `access_version` | `INT UNSIGNED` | 否 | 绑定规则版本 |
| `agent_kind` | `VARCHAR(32)` | 否 | 普通或问诊分支 |
| `consultation_context` | `CHAR(64)` | 否 | 问诊目标指纹，普通会话为空串 |
| `consultation_id` | `VARCHAR(256)` | 是 | 就诊标识 |
| `position` | `VARCHAR(256)` | 是 | 场景位置 |
| `origin_default_conversation_id` | `VARCHAR(160)` | 是 | 从普通会话进入问诊时的来源会话 |
| `source_app` | `VARCHAR(256)` | 是 | 桥接应用标识 |
| `caller_conversation_id` | `VARCHAR(256)` | 是 | 调用方原会话号 |
| `space_id` | `VARCHAR(256)` | 是 | 知识空间 |
| `name` | `VARCHAR(50)` | 否 | 首问清洗后的标题 |
| `public_inputs` | `JSON` | 否 | 仅公开的路由参数 |
| `status` | `VARCHAR(16)` | 否 | 待首轮、正常或已删除 |
| `source` | `VARCHAR(32)` | 否 | 新建、旧绑定、早期会话或原热态缺失 |
| `source_count` | `INT UNSIGNED` | 否 | 首次迁入的轮数 |
| `next_seq` | `BIGINT UNSIGNED` | 否 | 下一轮序号，从 0 开始 |
| `last_turn_id` | `VARCHAR(128)` | 是 | 最新已提交的轮次标识，空会话为 NULL |
| `created_at` | `DATETIME(6)` | 否 | 创建时间，UTC |
| `updated_at` | `DATETIME(6)` | 否 | 目录更新时间，UTC |

##### `agent_conversation_turn`

| 字段 | MySQL 类型 | 允许空值 | 用途 |
| --- | --- | --- | --- |
| `id` | `BIGINT UNSIGNED` | 否 | 主键 |
| `thread_id` | `CHAR(64)` | 否 | 引用主表线程 |
| `turn_id` | `VARCHAR(128)` | 否 | 运行 ID 或旧轮稳定标识，与线程联合去重 |
| `seq` | `BIGINT UNSIGNED` | 否 | 线程内唯一的顺序号 |
| `user_text` | `TEXT` | 否 | 清洗后的用户文本 |
| `assistant_text` | `TEXT` | 否 | 清洗后的答复文本 |
| `display_json` | `JSON` | 是 | 有界的展示摘要和安全报告引用 |
| `created_at` | `DATETIME(6)` | 否 | 该轮时间，UTC |

##### `agent_conversation_alias`

| 字段 | MySQL 类型 | 允许空值 | 用途 |
| --- | --- | --- | --- |
| `owner_key` | `CHAR(64)` | 否 | 属主指纹，与别名组成主键 |
| `alias_key` | `CHAR(64)` | 否 | 桥接应用、原会话、分支、问诊目标和授权范围的指纹 |
| `conversation_id` | `VARCHAR(160)` | 否 | 与属主共同指向主表会话 |
| `created_at` | `DATETIME(6)` | 否 | 建立映射时间，UTC |

#### 3.2 PostgreSQL 短期仓储

在 [repository.py](../../../src/meta_agent/infrastructure/repository.py) 保留原 `put/get/delete/cleanup` 的 TTL 语义。`ttl=0` 立即失效。切换后所有新会话的目录、授权绑定、别名和逐轮历史直接由 MySQL 负责。

1. 新增 `get_raw(kind, scope, key)` 返回完整存储外层。只有键缺失时返回 `None`。调用方从一次读取的快照核对 `value`、`expires_at` 和可选的 `last_turn_id`。读取保留原记录和到期时间，数据库异常向上传播。后台扫描到过期 Context、运行或视图后，在对应的写锁内重新核对到期时间再删除，保护扫描期间已经刷新的状态。
2. `save_conversation(thread_id, memory, *, last_turn_id)` 在一次 `aput` 中写入 `expires_at`、`last_turn_id` 和 `value`。`value` 使用原 `ConversationState`，`turns` 仅保留清洗后的 `user/assistant/created_at`。净化同时覆盖 `agent_messages` 内的凭据，保留消息配对和 [健康记忆确认](../../../src/meta_agent/memory/health.py#L262)所需的正常原话与 `[Answer:]` 分隔符。`last_turn_id` 放在外层，模型输入与 API 均不携带。
3. 新增 `save_run_views(scope, run_id, views)` 与 `run_views(scope, run_id)`。以运行 ID 为键保存按事件 ID 索引的展示字段。只写有视图的事件，复用原运行中的任务与证据引用。TTL 取 `run_ttl_seconds`。`delete("runs", scope, key)` 联动删除相应的 `run_views` 和 Checkpoint。
4. `evidence` 仍支持 JSON Pointer 事实核验、版本检查和短期报告恢复。沿用各工具已有的响应大小上限，PG 不额外保存工具原文副本。MySQL 仅保留安全引用。仅当授权通过、报告和证据均有效时才恢复访问地址，过期后只展示已保存的内容。

#### 3.3 会话选择与历史查询

* [ConversationSelector](../../../src/meta_agent/application/conversations.py) 及其[会话读写方法](../../../src/meta_agent/application/chat_sessions.py)、桥接别名和历史接口改用聊天仓储。既有绑定先比对属主、授权指纹、分支、目标及空间。直接请求、Native 自定义 ID、普通会话进入和退出问诊、同一外部会话跨分支的选择规则均沿用现有契约。
* 按会话号或桥接别名查找时，先查 MySQL，再按第 3.4 节判断是否需要迁移。确认是新会话后，才在一个 MySQL 短事务内建立主表绑定和可选别名，设置 `next_seq=0`、`last_turn_id=NULL` 和 `status=pending`。首轮消息提交时一并改为 `normal` 并显示在目录。已迁移的旧会话保留原目录的可见性和排序时间。
* 列表通过 `owner_key` 和本次授权范围查找候选，核验可见性后按 `updated_at DESC, id DESC` 排序。列表游标 `last_id` 沿用外部会话号，在获准集合中解析为 `(updated_at, id)` 边界，无效时返回空页。按该边界向后取数，直到收集 `limit + 1` 条可见记录或读完，以此计算 `has_more`。仅凭 `conversation_id` 不得跨属主读取。别名查到的目标也要重新验权。
* 详情经授权后按 `thread_id` 和 `seq` 倒序读取，沿用 `limit` 上限 100、`first_id/last_id` 和消息 ID `conversation_id:seq`。按已知会话前缀解析游标，兼容包含冒号的自定义 ID。无效游标返回空页。有效游标从 `seq < cursor_seq` 取 `limit + 1` 条，首屏省略序号条件。只对当页恢复展示信息。沿用原有九字段响应及结构化扩展。

#### 3.4 迁移已有 PostgreSQL 会话

[迁移入口](../../../src/meta_agent/infrastructure/migrate_history.py) 的三个模式均会获取 PostgreSQL 实例锁，执行前须停止旧服务。离线回填和首次访问共用迁移规则。迁移只使用仍在有效期且归属可证明的数据，已过期或已被滑窗裁掉的历史无法通过本次迁移恢复。对可识别的缺口单独计数，无法证明完整的记录标明仅覆盖现存窗口。

| PostgreSQL 迁移来源 | MySQL 目标与规则 |
| --- | --- |
| `conversation_bindings_v2` 和 `conversation_index` | 合并到 `agent_conversation`。核对属主、会话号、授权版本和重算后的 `thread_id`，保留原创建、更新时间及清洗后的目录字段。沿用现有绑定校验，拒绝缺少有效 `access_version` 的旧问诊绑定，忽略已废弃的 `authorized_patient_binding` |
| `conversation_aliases_v2` | 导入 `agent_conversation_alias`，校验别名与会话属于同一属主且映射一致 |
| `conversations` 的未过期 `turns` | 逐条清洗后按原顺序导入 `agent_conversation_turn`。既有 `seq` 从 0 起，旧 `turn_id` 由来源、线程、原序号与原始快照摘要稳定派生，避免在问答文本相同但问诊变量已经变化的情况下误补标。缺失时间戳时沿用 `int(binding.created_at) + i` 并计数。原短期状态保留在 PostgreSQL |
| 更早的普通会话 | 沿用 [load_legacy_conversation](../../../src/meta_agent/application/legacy_conversations.py#L56) 的接入方、原线程、角色及无临床状态校验。缺少可信范围时等首次合法访问。原 ID 和有效文本迁入新线程，保留旧状态的剩余有效期 |

1. `--dry-run` 按 PostgreSQL `store(prefix, key)` 稳定游标分批只读清点绑定、目录、别名和关联状态。报告可迁移、已存在、过期、缺失、冲突与拒绝数量，覆盖超过 1,000 个会话的场景。
2. `--apply` 在停写窗口按线程执行。每个线程用一个 MySQL 事务提交主表、可核验别名和现有轮次，同时设定 `source`、`source_count`、`next_seq` 与 `last_turn_id`。绑定和目录仍有效、原热态已缺失时，标记 `source=unavailable` 并保留可核验的归属，允许冷启动。归属冲突的记录隔离待查。
3. MySQL 提交确认后，仅为同一份有效 Context 快照在 PostgreSQL 外层补写末轮 ID，保留原 `expires_at`、`value.updated_at` 和轮数。`--resume` 核对导入来源、轮数、逐轮稳定 ID、清洗后内容及时间，确认没有新增轮次。补标只在可证实为原快照时执行，无法确认时保留原标记，下一轮安全冷启动。
4. 切换期间，已完成迁移的 MySQL 会话优先。只有成功查库确认缺失且具备可信旧来源时，才进入存量初始化。已有主表、明确删除的会话或跨空间请求均跳过旧数据导入。若 PostgreSQL 已有 M1 的末轮标记但 MySQL 主表缺失，按数据异常中止并告警，禁止用短期滑窗重建长期历史。切换后停止向 PostgreSQL 旧目录、绑定和别名写入，原记录按旧 TTL 自然清理。`META_AGENT__CHAT_HISTORY_LEGACY_READ_ENABLED` 默认开启，供兼容期受控补迁。完成对账并经过原有效窗口后置为 `false`，停止在线扫描旧目录。该配置独立于响应格式开关。

#### 3.5 读取 Context 与保存本轮

[ApplicationService._run](../../../src/meta_agent/application/service.py#L254) 复用现有 `conversation:<thread_id>` 锁。请求锁、属主和线程的申请顺序沿用现有流程。调用方已经持有会话锁时走内部方法，避免重复获取或反向申请属主锁。模型执行和外部工具调用期间不持有 MySQL 事务。

1. **执行前**在会话锁内读取一次 PostgreSQL Context 快照。已有 MySQL 会话直接核验绑定和进度。待迁移的线程先核验旧归属，再用这份快照在 `_dispatch` 前完成导入与补标，防止运行期间跨过旧 TTL 而丢失历史。详情首读需要补迁时复用同一会话锁。
2. **选择上下文**时先确认 MySQL 主表 `last_turn_id` 与末轮 `turn_id` 一致，再比较 PostgreSQL 外层的 `last_turn_id`。非空历史的三个标识一致且 Context 有效时，按原有上下文预算和证据校验恢复。成功读取后，若历史为空、Context 缺失或过期，或两库标记不一致，则安全冷启动。数据库读取失败或 MySQL 自身数据矛盾时按下表阻止追加。核对过程禁止重放旧工具或从展示文字还原操作。
3. **保存聊天记录**时固定本轮 `turn_id=run_id`、时间和清洗后的展示内容。取得同一 MySQL 连接，显式开启短事务，按线程锁定主表行并复核绑定。按 `(thread_id, turn_id)` 去重，核验当前末轮仍与执行前一致。新轮用 `next_seq` 插入一轮，首轮确定标题并激活目录，后续保留原标题和创建时间。同步更新公开输入、`updated_at`、`next_seq` 和 `last_turn_id`，在同一次提交中生效。提交前任何一步失败都回滚整个事务。
4. **保存运行状态**时，只有 MySQL 已确认提交且本轮仍是最新轮，才将本轮 Context 和相同 `last_turn_id` 一次写入 PostgreSQL。正常保存按 7 天 TTL 刷新，再释放会话锁。MySQL 与 PostgreSQL 分别提交，跨库一致性由版本核对与安全冷启动处理。

| 场景 | 处理结果 |
| --- | --- |
| 任一数据库读取失败、授权冲突或 MySQL 主表与末轮不符 | 终止本次追加。数据库故障返回可重试错误，权限冲突按授权规则拒绝，数据不一致记录告警并待核实 |
| MySQL 消息插入或目录更新失败 | 回滚本次历史事务，禁止推进 PostgreSQL Context。沿用请求失败语义，已发 SSE 帧不重放 |
| MySQL 提交结果未知 | 重新连接主库，按 `thread_id + turn_id` 核实末轮、序号和内容。确定未提交时只重试同一存储操作。无法确认时停止推进热态，禁止重跑模型、工具或业务副作用 |
| MySQL 已提交，PostgreSQL 热态保存失败或进程中断 | 已提交问答和目录可查。若可继续响应，记录热态保存失败并保留本轮业务结果。下次续聊重新读双方版本，实际一致时正常恢复，版本不一致时安全冷启动 |
| Context 过期、缺失或与 MySQL 版本不符 | 以空 `ConversationState()` 续聊，保留原会话 ID 与 MySQL 历史。清空旧模型消息、问诊变量、`previous_category`、记录锚点、待处理目标与确认状态。按本轮授权重新查询，指代不明时要求澄清或重新确认 |
| 重复运行或迟到写入 | 同一 `turn_id` 和内容复用原序号，内容冲突告警。旧轮不得倒退末轮标记或覆盖较新的 Context。相同 `request_id` 的 HTTP 重试沿用原只读窗口，两次真实提问按各自 `run_id` 留存 |

例如第 21 轮已在 MySQL 提交，而 PostgreSQL 仍是 `run_020`。用户可回看 21 轮，下一轮用空 Context 开始。第 22 轮保存成功后两端都是 `run_022`，MySQL 保留 22 轮，新的热态从第 22 轮开始。

---

### 组件 4 · 共享内容净化、签名剥离与结构化投影核心

#### [NEW] `src/meta_agent/adapters/chat_content.py`

同一套净化规则覆盖新消息、存量导入和双格式投影。写入 MySQL 时，先清洗问答、目录标题、公开输入和展示摘要中的凭据、签名及执行指令，再做长度裁剪。PostgreSQL Context 保留问诊与健康记忆核验所需的语义，写入时剥离凭据。
1. **`strip_signed_report_urls(text: str) -> str`**：
   * 仅剥离旧标签/Markdown 中的签名报告地址（带 `access_grant=` 或认证查询参数的 `[Cweb]<url>` 与 `![...](<url>)`），**严格保留 `[Answer:]` 分隔符**且不对普通文本引入前导 `[` 字符，确保 [health.py](../../../src/meta_agent/memory/health.py#L262-L285) 的 `_asked_to_save` 正常匹配。
   * 对用户原文 `user`：仅当真正匹配到敏感 token/URL 签名参数时才脱敏替换，普通患者原话逐字节不变，保证 [health.py](../../../src/meta_agent/memory/health.py#L306) 的 `query_hash` 校验完全不受影响。
2. **`sanitize_display_text(text: str) -> str`**：
   * 剥离全文任意位置的 Markdown 图片 `![alt](url)` → `alt`；
   * 中和以 [content.schema.json](../content.schema.json#L12) 全部禁止前缀开头的文本（`[Answer:]`、`[Telepor:]`、`[ScenePoint:]`、`[ClickPoint:]`、`[GamePoint:]`、`[DoctorRecommend:]`、`[Cweb]`、`[cweb]`、`[web]`、`[timestamp=...]`、`[answer]`、`[mode]`、`[image]`）为全角 `［...］`，保留 `[AI生成草稿]` 等合法方括号；
   * 阻断原始临床 JSON 对象泄漏到 `answer`。
3. **`strip_executable_web_prefix(text: str, *, has_open_history: bool) -> str`**：
   * 用于 `structured=False` 的 `reused=True` 只读重试、Native `snapshot()` 与旧格式历史回看：跳过合法 `[timestamp=...]` 后，剥离非 `[Cweb]` 配套的独立 `[web]<url>` 可执行跳转前缀，彻底杜绝 `结构化→切回旧格式→重试` 导致前端二次跳页。
4. **`extract_legacy_text(raw, *, is_consultation=False)`**：兼容无视图的旧运行与 2000 字符截断的旧历史/残缺临床 JSON，仅提取可确认文字，不反推动作或附件。
5. **`build_clinical_view(result_text, allowed_events)` 与 `checked_clinical_object(raw_text, *, expected_event)`**：按处理器白名单校验临床对象，外层正文剥 `[Answer:]` 与尾部换行；处理 `_NO_PRESCRIPTION_RESULT` / `_NO_SCALE_RESULT` 纯文本降级与损坏 JSON 安全兜底。
6. **`normalize_artifact_item(payload, links, settings)`**：安全序列化 `datetime` 型 `expires_at`；`display_url` 缺失时自动按 `normalize_artifact_url(settings, url)` 兜底（覆盖计划分支与孤立报告补发）；省略空 `page_url`。
7. **`select_settled_events(record)` & `project_event(record, event, views, *, readonly, settings)`**：统一修订替换、`clarification`、失败补遗、`readonly` 只读裁剪与 `open_chat_history` 二次核验。
8. **`filter_legacy_action_delivery(record)`**：仅排除 `action_open_*` 前缀的键（**保留无 `action_ready` 的旧合成记录**，兼容 [test_chat_compat.py](../../../tests/test_chat_compat.py#L194-L203)），不修改源 `record.action_delivery`。
9. **`build_turn_display_summary(record, views, *, settings)` & `project_history_row(row, turn, *, repository, scope, binding, settings, structured)`**：
   * 写入只保存无签名的 `TurnArtifactRef(artifact_ref, evidence_id, expires_at, page_url)`、有界 `text`、`input_timestamp`、`table_markdown`。
   * 读取时（仅在已通过授权校验且 `scope.scope_hash == binding.authorization_scope` 后）按本地 `expires_at > utcnow()` + `repository.evidence(scope.scope_hash, eid)` 恢复有效报告 URL（康复报告读 `data.image_url`，运营报告复用 [hospital_report_urls](../../../src/meta_agent/domains/hospital.py#L256)，不发远程 HEAD）：
     * `structured=True`：写纯文字 `row["answer"]` 并按需附 `row["metadata"]`（`input_timestamp`、`table_markdown`、`artifacts`）；
     * `structured=False`：对有 `turn.display` 的记录在响应内按 `[timestamp=...]` + 有效报告 `[Cweb]<display_url>[web]<page_url>` + `[Answer:]<text>` 重建非执行展示标签（绝不重建 `open_chat_history` 的 `[web]`），对升级前旧记录顺带剥离残留 `access_grant` 与可执行 `[web]`。

---

### 组件 5 · 生产侧、事件发送器、双 Dify 适配器与路由

#### [MODIFY] [post_process.py](../../../src/meta_agent/flows/default/post_process.py) & [flows/default/\_\_init\_\_.py](../../../src/meta_agent/flows/default/__init__.py)
* 防御读取 `getattr(ctx.record, "results", None) or {}`（兼容 [test_default_post_process.py](../../../tests/test_default_post_process.py#L20-L21)）。
* `open_chat_history` 过滤 `status == "succeeded"` 且 `legacy_web/web_url` 非空后记录 `open_history_task_id`。
* 移除多报告与多运营表的提前 `break`：优先按 `item["task_id"]` 匹配 `TaskResult`，收集所有 `report_links`（`page_url` 取不含 `[web]` 前缀的原始 `web_url`）与 `"\n\n".join(tables)`；保持旧版 `result["answer"]` 首份报告行为兼容。
* `flows/default/__init__.py` 传递 `answer_view=result.get("view")`。

#### [MODIFY] [subtasks.py](../../../src/meta_agent/flows/consultation_room/subtasks.py)
* `_basic_or_command` 传递 `answer_view=result.get("view")`（继续 `include_timestamp=False`）。
* 6 个专门问诊处理器共享 `_emit_clinical_answer(ctx, result_text, *, goal_id, allowed_events)`，显式绑定各自允许的事件白名单（量表保留 `prescription_*` 命名）。

#### [MODIFY] [stream.py](../../../src/meta_agent/events/stream.py)
* `EventEmitter` 持有 `answer_views: dict[str, AnswerView]`；`emit(..., answer_view=...)` 在锁内验证 `open_chat_history` 成功结果，冻结 `open_history_action_id = "action_open_" + fingerprint([run_id, task_id, "open_page"])[:24]` 与 `open_history_command_order = max(action_ready orders, default=0) + 1`，登记 `record.action_delivery[open_id] = "delivery_unknown"`，在 `queue.put(event)` 前落盘 `save_run_views`。
* `mark_dispatched(event, *, dispatched_action_ids=None)` 接收本次实际发送的动作 ID。仅场景 `action_ready` 记录 `record.metrics["action_transport_ms"]`，跳转动作的状态使用 `action_delivery`。

#### [MODIFY] [adapters/dify.py](../../../src/meta_agent/adapters/dify.py) 与 [events/dify.py](../../../src/meta_agent/events/dify.py)

**结构化动作统一在首次业务 `message.metadata.actions[]` 中下发。** 同一 `action_id` 在一次响应中只交付一次。前端按 `action_id` 去重。`workflow_finished` 汇总纯文字，`message_end` 按既有白名单汇总元数据和最新 `action_delivery`。两个收尾帧均排除 `actions` 和 `clinical_events`。

| 输出路径 | 业务消息与动作规则 |
| --- | --- |
| 增量 SSE | `DifyEventFactory.message` 支持可选非空 `metadata`。`action_ready` 生成空正文 `message`，携带 `scene_command` 及原顶层 `action_id/command_order`。已核验的 `open_page` 随对应 `answer_part` 或 `clarification` 生成的 `message` 一次交付。仅有动作时也发送 `answer=""` 的 `message` |
| 计划 SSE | `frames()` 按 `goal_id/replaces` 选择最终回复，仅由定稿的业务 `message` 交付获准的 `open_page`。沿用 `include_scene_actions=False`。失败或取消时以 `failure.payload["text"]` 兜底，错误帧只报告错误 |
| 首次阻塞响应 | 结构化 `message` 在 `metadata.actions` 汇总本轮获准的动作。仅旧格式在路由层把原场景指令拼入 `answer`。阻塞响应的动作交付状态为 `delivery_unknown` |
| 重试、历史及只读快照 | 复用 `select_settled_events` 与 `project_event(..., readonly=True)`，只返回展示信息。旧格式重试剥离可执行 `[web]` 前缀并过滤 `action_open_*`。纯动作或纯问诊的只读结果允许空正文 |

增量分支用 `model_dump(mode="json")["payload"]` 暂存 `artifact_ready`，在业务消息中按 `artifact_ref` 合并制品并收集非空正文。`completed` 补发尚未展示的制品，使用 `normalize_artifact_item` 规范地址。报告的 `page_url` 属于展示字段，单独核验的 `open_page` 才构成主动跳转，即使两者 URL 相同也按各自用途处理。

**SSE 交付状态**由两条流式路径按帧更新。编码时取该 `message` 实际携带的动作 ID，执行 `yield` 并恢复后才调用 `mark_dispatched`。`dispatched` 表示服务端已把帧交给传输层。空帧、汇总帧和仅含制品的消息跳过标记。传输中断沿用 `delivery_unknown` 处理。计划分支发送 `message_end` 前重新读取交付状态，避免沿用生成首帧时的旧值。关闭结构化开关时按 `filter_legacy_action_delivery` 投影旧格式。

以下 JSON 数组按发送顺序展示增量 SSE 的三个事件，省略通用信封字段。

```json
[
  {
    "event": "message",
    "answer": "正在为您打开历史聊天记录。",
    "metadata": {
      "actions": [
        {
          "type": "open_page",
          "action_id": "action_open_0123456789abcdef01234567",
          "command_order": 1,
          "url": "/chat/history"
        }
      ]
    }
  },
  {
    "event": "workflow_finished",
    "data": {"outputs": {"answer": "正在为您打开历史聊天记录。"}}
  },
  {
    "event": "message_end",
    "metadata": {"action_delivery": {"action_open_0123456789abcdef01234567": "dispatched"}}
  }
]
```

#### [MODIFY] [service.py](../../../src/meta_agent/application/service.py)、[routes.py](../../../src/meta_agent/api/routes.py) & [parser.py](../../../src/meta_agent/planning/parser.py)
* `service.py` 的 `start()` 在复用时从 PostgreSQL 加载 `repository.run_views`。`_run` 在会话锁内、`_dispatch` 前完成存量初始化与版本核对。`_save_memory` 先调用 MySQL 聊天仓储在同一事务中追加问答并更新主表，提交确认后再保存 PostgreSQL Context。
* `routes.py`：
  * `scope_for` 成功后，先按[第 2 节](#2-知识空间严格隔离)校验空间，再访问 MySQL 聊天仓储或调用兼容期迁移入口。列表与详情统一使用 `_binding_accessible` 验证目标会话权限。
  * `snapshot()`（Native 接口）过滤 `action_open_*` 并剥离 `reused` 可执行 `[web]`，保证 `metrics` 与外层键集零变化；
  * `dify_chat`、`stream_dify` 和 `conversation_history` 从请求入口取得本次格式，结构化响应携带 `X-Chat-Response-Format: structured`。两条 SSE 路径按业务 `message` 中实际交付的动作 ID 更新状态。历史查询按授权从 MySQL 取当页数据。详情首次补迁时持会话锁，释放后再投影并按需核验报告证据。
* `parser.py`：第 456 行防御性只读 `("user", "assistant", "created_at")`。

---

## 5. M1 验证计划

### 新增自动化测试
1. **`tests/test_chat_structured.py`**（使用 `Draft202012Validator` + `referencing.Registry` 校验全部结构化响应）：
   * 同址开关 `False/True` 对照（阻塞、实时 SSE、计划分支 SSE、历史九字段、`knowledge_retrieval`、节点输出）；
   * CORS 验证：`OPTIONS` 预检验证 `Access-Control-Allow-*`，**实际跨域** `POST /v1/chat-messages` 与 `GET /v1/messages`（带 `Origin`）验证 `Access-Control-Expose-Headers` 含 `X-Chat-Response-Format`；
   * P0-1 受保护会话越权（`patient_identity_require_token=False` 下问诊/患者绑定/运营会话在两种开关下均列表隐藏、详情 404）；
   * 严格隔离回归覆盖 GET 与 POST 列表和详情、两种格式开关。分别启用远程知识源、本地语料、组合知识库，缺失、空串和空白 `space_id` 均返回 422，断言未访问历史索引、迁移入口或消息正文。构造同一属主在 A、B 和无空间的三组历史，传 A 仅见 A，B 的详情返回 404，分页及 `has_more` 以获准结果计算。关闭隔离时验证空间参数可选。
   * P0-2 检查 MySQL 主表标题、公开输入、逐轮问答和展示 JSON，以及 PostgreSQL 的 `memory.turns` 与 `agent_messages` 均无 `access_grant` 或其他凭据。有效期内仅从获准证据恢复报告地址，过期后保留文字和表格，省略失效链接且不发 HEAD。旧格式历史响应按需重建 `[Cweb]...[web]`。
   * 健康记忆确认回归（`memory/health.py` 的 `_asked_to_save` 与 `query_hash` 在清洗后完全通过）；
   * `cache_ttl_seconds=0` 和 `doctor_ttl_seconds=0` 均禁用对应缓存。PostgreSQL 的 TTL 清理不影响 MySQL 会话及消息。
   * 多报告与打开历史共存、`datetime` 型 `expires_at`、计划分支 `display_url`、场景顺序有空洞时的 `open_page.command_order`、问诊六分支与损坏 JSON、多运营表、Markdown 图片与伪造标签净化。
   * 增量 SSE、计划 SSE 和首次阻塞分别检查 `open_page`。按 `action_id` 统计每个获准动作在业务 `message.metadata.actions` 中恰好出现一次。检查场景动作、纯动作空正文、同址 `page_url` 和 `open_page` 及被替换的旧答复。`workflow_finished`、`message_end`、历史和重试的可执行动作与问诊操作数均为 0。
   * 两条 SSE 分别覆盖交付前断流、实际交付和收尾。断流按未知处理，正常交付后 `message_end` 反映最新状态。结构化阻塞正文仅含文字，动作状态为 `delivery_unknown`。
   * 验证一级回滚。开启结构化输出后发送带跳转的请求，切回 `false` 后使用相同 `request_id` 重试，确认旧格式只读返回、无二次跳页。检查 Native 键集和 `RunRecord`、`ConversationBinding`、`ConversationState` 的严格校验。

2. **`tests/test_history_migration.py`**

   * 存量 20 轮直接续聊或先查看历史再续聊，两条路径都可见 21 轮。旧游标连续，模型输入只包含一份既有上下文。模拟加载后在 `_dispatch` 期间跨过 TTL，验证旧 20 轮已在执行前回填。
   * 覆盖 `bound_v2` 和 `pre_v2` 的首次补标、补标中断及迁移重跑。检查双方标记一致、原 `expires_at` 和 `updated_at` 保留。核对空历史、到期记录与缺失标记各自的处理。
   * 在第 21 轮插入后、主表更新后分别模拟事务中断，确认 MySQL 仍只有 20 轮且 PostgreSQL 版本不变。MySQL 提交后、保存 Context 前中断，历史可见 21 轮，第 22 轮安全冷启动。两库均成功后中断，下一轮正常恢复。模拟提交应答丢失，核查主库对账、同一轮去重及无重复工具调用。
   * 版本不一致或热态过期时，验证历史可读，模型输入中没有旧消息、问诊变量、记录锚点和待确认操作。核对期间旧工具调用次数为 0。注入读取异常，验证请求可重试，原有历史和版本保留。
   * 已有 100 轮再追加 2 轮，展示 102 轮、热态 100 轮，双方末轮 ID 一致。相同 `run_id` 重复处理保留原序号，两个真实运行的相同提问各留一条。一级回滚期间新增轮次同样写入双方标记。
   * `migrate_history --dry-run` 只读，`--apply` 与 `--resume` 幂等。验证超过 1,000 个会话的游标扫描、仅有指纹的旧绑定、受限旧会话、别名冲突、热态存在新标记而主表缺失、明确删除后禁止回填。核对旧目录到期清理后仍能回看和按别名续聊。

3. **`tests/infrastructure/test_chat_history_mysql.py`**

   * 用临时 MySQL 验证三表 DDL、事务回滚、并发重复插入的唯一约束、同名会话跨属主隔离、区分大小写和含冒号的外部 ID、相同时间的目录翻页、逐轮翻页及可见行 `has_more`。验证关闭患者记忆时仍可工作，缺少聊天表或数据库不可用时就绪检查失败。
   * 联合独立测试 PostgreSQL 验证两端版本、短期视图和 Checkpoint 清理、证据过期、访问历史不续期。检查新会话在 PostgreSQL 中没有新增长期目录、绑定、别名或全量历史副本。

### 开发完成后的验证命令

沿用项目测试约定。集成测试使用临时 MySQL 容器，并通过 `META_AGENT_TEST_POSTGRES_DSN` 指向独立测试库。缺少环境时明确报告跳过的用例，上线前完成两库联测。

```powershell
$env:META_AGENT_TEST_MYSQL_CONTAINER = "1"
uv run --locked --extra dev --extra postgres --extra llm-deepseek pytest tests/infrastructure/test_chat_history_mysql.py tests/infrastructure/test_chat_dual_store.py tests/infrastructure/test_postgres_runtime.py
uv run --locked --extra dev --extra postgres --extra llm-deepseek pytest tests/test_chat_structured.py tests/test_chat_projection.py tests/test_history_migration.py tests/test_chat_compat.py tests/test_default_post_process.py tests/test_dify_history.py tests/test_chat_history.py tests/test_legacy_conversations.py tests/test_consultation_sessions.py tests/test_role_isolation.py tests/test_patient_contract_v2.py tests/test_patient_health_memory.py tests/test_source_headers.py
uv run --locked --extra dev --extra postgres --extra llm-deepseek pytest
uv run --locked --extra dev --extra postgres --extra llm-deepseek ruff check src tests
```

### 上线与一级回滚

1. 备份 PostgreSQL 和目标 MySQL 库。部署账号执行 `chat_history.sql`，配置 `META_AGENT__CHAT_HISTORY_MYSQL_DSN` 并验证权限。暂停旧服务写入，使用 M1 维护入口 `uv run --locked --extra postgres python -m meta_agent.infrastructure.migrate_history --dry-run` 清点存量，核对缺口与冲突后改用 `--apply` 导入。中断后用 `--resume` 对账续跑。
2. 抽查 MySQL 的会话归属、目录、桥接别名、首末轮与轮数，核对 PostgreSQL 原到期时间和两侧 `last_turn_id`。以 `META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED=false` 启动 M1，验收就绪检查、旧前端、历史回看、续聊和健康记忆。确认新记录写入 MySQL，旧 PostgreSQL 目录、绑定和别名停止更新。
3. 前端就绪后将格式开关切至 `true` 并重建容器，验证首次动作交付、只读重试和知识空间隔离。
4. **本期只采用一级回滚。** 使用同一 M1 镜像和数据库配置，将格式开关设回 `false` 并重建容器。继续执行 MySQL 历史读写、PostgreSQL 短期状态保存、授权和版本核对。保留已迁入的聊天记录，无需反向迁移。
5. 回滚后确认同一会话可用旧格式回看，重复请求只读返回。新增一轮，核对 MySQL 的序号、标题、末轮 ID 以及 PostgreSQL 外层标记。重新开启结构化输出后，验证回滚期间的轮次连续可见。
