# M1 聊天结构化响应与在线历史启用指南

> 已启用 [M2 患者访问限制和独立归档能力](archive_runtime.md)的版本请先核对 `PATIENT_HISTORY_RESTRICTED`。默认禁止患者通过目录、详情和工具自由回看历史，当前会话续聊及原请求恢复仍可用。M2 归档默认关闭。

> 本页对应当前 MySQL 直连版本。下一版的[业务数据统一由 AI_WebApi 读写方案](plan_m1_ai_webapi_data_access.md)已单独列出服务接口、权限、数据迁移与切换步骤。该方案尚未实施。

M1 保留 v1 地址和请求格式。**先迁移历史，再用关闭结构化输出的 M1 服务验证旧客户端，最后切换响应格式。** 两种格式都从 MySQL 读取在线历史，都使用 PostgreSQL 恢复短期 Context，也执行相同的授权检查。只关闭输出开关不能绕过 MySQL 故障。

- 接口契约见[增量 Schema](answer-extension.schema.json)和[正文约束](../content.schema.json)。字段对应关系及阻塞示例见下文。
- 开发范围见[M1 方案](plan_m1_structured_chat.md)。[早期代码草案](implementation.md)保留了原始拆分思路，其中把展示数据写入 Context 的伪代码已由 MySQL 三表方案取代。
- 以下命令在仓库根目录执行。示例使用 PowerShell 和[基础 Compose](../../../compose.yaml)。已有环境应沿用实际项目名、覆盖文件、网络和密钥配置，先确认 PostgreSQL 指向原有数据卷。另建空卷会漏掉存量会话。

## 配置与数据边界

先按[项目部署说明](../../../README.md)准备服务鉴权、上游地址、模型和制品白名单等配置。对照[配置示例](../../../.env.example)与[启动校验](../../../src/meta_agent/config.py)设置下列变量。示例中的主机、库名与凭据均需替换，密码中的 URI 保留字符需编码。生产凭据通过部署环境注入。

```dotenv
META_AGENT__APP_ENV=production
META_AGENT__DRY_RUN=false
META_AGENT__WORKER_COUNT=1
META_AGENT__PLANNER_MAX_RETRIES=0
META_AGENT__PERSISTENCE_BACKEND=postgres
META_AGENT__AUTO_SETUP_PERSISTENCE=false
META_AGENT_POSTGRES_PASSWORD=<postgres-password>
META_AGENT__POSTGRES_DSN=postgresql://meta_agent:<postgres-password>@postgres:5432/meta_agent
META_AGENT__CHAT_HISTORY_MYSQL_DSN=mysql://chat_app:<mysql-password>@mysql-host:3306/project
META_AGENT__CHAT_HISTORY_LEGACY_READ_ENABLED=true
META_AGENT__LEGACY_CONVERSATION_CLIENT=
META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED=false
```

| 配置项 | 生效范围 |
| --- | --- |
| `CHAT_HISTORY_MYSQL_DSN` | 生产必填。基础 Compose 仅提供 PostgreSQL，另备从服务及维护容器可访问的 MySQL 8.0 库。聊天历史独立建池，可加 `?ssl=true`。关闭患者记忆也须配置聊天库，`PATIENT_MEMORY_MYSQL_DSN` 不会代填。未提供聊天 DSN 时，仅内存后端或测试环境允许内存历史，重启即失效 |
| `CHAT_HISTORY_LEGACY_READ_ENABLED` | 默认 `true`。过渡期在 MySQL 未命中时按权限查找旧绑定、别名或会话，列表可扫描当前属主的旧目录并按需回填。关闭后线上不再回查旧目录、绑定与别名。CLI 仍可独立运行 |
| `LEGACY_CONVERSATION_CLIENT` | 默认为空，禁用缺少接入方记录的 `pre_v2` 旧会话导入。只有确认旧实例的唯一接入方后才填 `primary` 或 `secondary`。已有可核验 v2 绑定不依赖此项 |
| `CHAT_STRUCTURED_RESPONSE_ENABLED` | 默认 `false`，保留旧标签格式。`true` 时 Dify 聊天和消息详情返回结构化内容。每个请求只取一次配置，同一 SSE 连接沿用该格式。客户端不能通过请求头选择格式 |

表中配置项均使用 `META_AGENT__` 前缀。生产沿用单实例、单 worker 及 PostgreSQL 独占租约。聊天读写须连接同一 MySQL 主库，以便提交结果不明时用新连接核实。

| 位置 | 保存内容 | 默认保留与使用方式 |
| --- | --- | --- |
| MySQL `agent_conversation` | 会话标题、公开输入、归属、授权范围、问诊绑定、目录时间、`next_seq`、`last_turn_id` | 按 `owner_key + conversation_id` 定位。经核验的 `thread_id` 唯一 |
| MySQL `agent_conversation_turn` | 一行一轮，按 `thread_id + seq` 分页，`thread_id + turn_id` 去重。新轮的 `turn_id` 为 `run_id` | 问答各最多 2,000 字符。`display_json` 保留只读摘要、时间戳、最多 12,000 字符的表格和最多 10 条报告引用 |
| MySQL `agent_conversation_alias` | 按 `owner_key + alias_key` 找到外部会话对应的内部会话 | 普通和问诊分支各有映射。三张表本期均无自动 TTL |
| PostgreSQL `conversations` | `ConversationState`、问诊变量、Agent 消息、当前记录和最近轮次，外层含 `expires_at`、`last_turn_id` | 自成功保存 Context 起默认 7 天，默认最多 100 轮。读历史和迁移补标不续期 |
| PostgreSQL `runs`、`requests`、`evidence`、`run_views` | 运行记录、请求映射、短期证据及按 `event_id` 索引的 `AnswerView`。视图保存答复的展示文字和投影所需标记，供 Dify 转换格式和重试 | 默认 30 分钟。删除运行时清理对应视图和 Checkpoint。Native 不返回 `run_views` |

长期历史仅保存清洗后的可展示内容和安全引用，排除访问凭据、签名图片地址、可执行动作和临床事件原对象。历史详情按当前授权核对当页报告引用、过期时间和短期证据。证据缺失、失效或读取失败时仍可回看已提交文字。报告成品由业务后端管理。M1 没有独立归档、导出、自动淘汰或完整调用留档能力。

## 部署与迁移

### 1. 备份、建表与停写

[MySQL 三表建表脚本](chat_history.sql)随 M1 文档保留，可单独交给部署人员。它与[源码中的脚本](../../../src/meta_agent/infrastructure/chat_history.sql)内容一致，部署时任选一份执行即可。后续修改源码脚本时，请同步更新本目录的副本，仓库测试会核对两份 SQL。

先备份原 PostgreSQL 和目标 MySQL，并确认可恢复。使用部署账号连接聊天 DSN 指定的 MySQL 8.0 库，在**从仓库根目录启动的 mysql 客户端**内执行以下命令。部署账号负责建表和外键。应用账号可在三张聊天表上授予 `SELECT`、`INSERT`、`UPDATE` 权限，验证事务中的 `SELECT ... FOR UPDATE` 能正常锁定会话和别名。

```sql
SELECT DATABASE();
SOURCE src/meta_agent/infrastructure/chat_history.sql
SHOW CREATE TABLE agent_conversation;
SHOW CREATE TABLE agent_conversation_turn;
SHOW CREATE TABLE agent_conversation_alias;
```

对照[建表脚本](../../../src/meta_agent/infrastructure/chat_history.sql)检查字段、唯一键、外键及 `utf8mb4_0900_bin` 排序规则。脚本使用 `CREATE TABLE IF NOT EXISTS`，已存在的同名表不会自动升级。服务就绪检查读取三表列，不能替代写权限和索引检查。

先构建镜像。升级时停止接入新请求，等待在途请求和 SSE 结束，再停止所有使用目标库的旧实例及后台写入进程。新环境没有旧实例时可跳过 `stop`。

```powershell
$Project = "metaagent-runtime"
docker compose --project-name $Project build meta_agent
docker compose --project-name $Project stop meta_agent
docker compose --project-name $Project up -d --wait postgres
docker compose --project-name $Project --profile maintenance run --rm migrate
```

最后一条命令只初始化 [PostgreSQL Store 和 Checkpoint](../../../src/meta_agent/infrastructure/migrate.py)。MySQL 建表和历史回填分别执行。使用外部 PostgreSQL 时沿用实际部署路径和 DSN。

### 2. 清点与导入存量

[历史迁移 CLI](../../../src/meta_agent/infrastructure/migrate_history.py)的三种模式互斥，都必须配置两库 DSN，使用与线上相同的租户、接入方和访问策略。**即使是 `--dry-run`，也要停写并释放 PostgreSQL 实例租约。** 若提示已有在线实例或迁移任务，先核实运行中的服务和维护进程。首次部署且确认没有旧数据时可直接进入启动验证。

使用刚构建的 M1 镜像运行只读预检。下列 `run` 命令用一次性容器覆盖服务启动命令，不启动 API。

```powershell
docker compose --project-name $Project run --rm --no-deps meta_agent python -m meta_agent.infrastructure.migrate_history --dry-run
```

命令按 PostgreSQL 的 `(prefix, key)` 游标扫描旧绑定、目录和别名，检查来源和目标库的绑定、线程、别名及末轮一致性。预检不写入业务数据，不删除过期项，也不验证实际写入权限。输出为 JSON 分类计数，多个计数可能描述同一条记录。

| 指标 | 解释与检查 |
| --- | --- |
| `eligible`、`existing`、`imported` | 分别表示处理前通过检查的新增候选、已有目标和本次实际新建数。预检的 `imported` 为 0 |
| `conflicts`、`rejected` | 前者包含绑定、别名或进度冲突，批次完成后退出码为 2。后者含无法核验归属、格式无效、标识过长或含凭据等数据，跳过后继续。退出码为 0 也要检查拒绝项 |
| `expired`、`missing`、`expired_state`、`window_only` | 过期扫描项、缺少有效快照、仍可辨认的过期快照、已达到当前滑窗上限的会话。达到上限只能提示可能存在截断 |
| `missing_index`、`orphan_index`、`missing_alias`、`orphan_alias`、`verified_alias` | 分别核对缺目录、缺绑定的目录、缺别名、缺绑定的别名及已验证别名。孤立引用不能单独证明归属 |
| `synthesized_times`、`deleted`、`deleted_bindings` | 缺时间的旧轮按绑定创建时间加轮次序号补秒。已删除的数据跳过。部分补充计数仅在遇到对应情况时出现 |

核对冲突、拒绝项和缺口后执行导入。

```powershell
docker compose --project-name $Project run --rm --no-deps meta_agent python -m meta_agent.infrastructure.migrate_history --apply
```

数据库异常会中止任务。每个会话单独提交，后续异常或退出码 2 不会回滚先前已提交的会话。修复故障或冲突后，在同一停写窗口运行以下命令。

```powershell
docker compose --project-name $Project run --rm --no-deps meta_agent python -m meta_agent.infrastructure.migrate_history --resume
```

`--resume` 与 `--apply` 共用幂等导入流程，从头重扫并核对已存在记录，按需补齐已核验的别名和原快照标记。CLI 没有持久化断点，也不会覆盖已追加的新轮。可在已安装 PostgreSQL 依赖、能直接访问两库的环境中用 `uv run --extra postgres python -m meta_agent.infrastructure.migrate_history --dry-run` 等价预检，另两种模式只替换末尾参数。容器内的主机名未必能从宿主机解析。

**能恢复多少取决于旧快照。** 有效 v2 绑定可迁移仍保留的历史滑窗。缺失或过期快照的来源会标为 `unavailable`，可核验的目录仍能保留。`pre_v2` 只接纳接入方、租户、用户、患者或医生角色以及旧线程均可核验的无业务绑定普通问答。带患者、资源或权限策略绑定，或含问诊变量、业务记录的旧会话不走该路径。迁移不会重放模型、工具或动作，无法找回已裁剪的轮次，也无法从文本补出原始制品和临床对象。

### 3. 启动、启用与一级回滚

保持 `META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED=false`，启动同一套 M1 服务。示例端口对应基础 Compose 的宿主机映射。

```powershell
docker compose --project-name $Project up -d --force-recreate --wait meta_agent
Invoke-RestMethod http://localhost:5080/health/live
Invoke-RestMethod http://localhost:5080/health/ready
```

1. 首先验证旧格式聊天、历史翻页、问诊切换及重试。抽查迁入会话的归属、桥接别名、首末轮、`next_seq`、两侧 `last_turn_id` 和原 Context 到期时间。确认新轮进入 MySQL，旧 PostgreSQL 目录、绑定和别名不再新增。`/health/live` 只表明进程存活，`/health/ready` 还会检查持久化连接和聊天表。
2. 客户端能同时识别两种响应后，将部署环境的 `META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED` 改为 `true`。排空在途请求，重新执行上面的 `up -d --force-recreate --wait meta_agent` 和健康检查。只执行 `docker compose restart` 不会重载变更后的容器环境变量。
3. 存量已对账、缺口已确认且已过旧会话的原始 TTL 后，可单独把 `META_AGENT__CHAT_HISTORY_LEGACY_READ_ENABLED` 改为 `false` 并重建容器。抽查既有会话的回看和续聊，确认不依赖旧目录。
4. **一级回滚**保留 M1 镜像、两库连接和已迁数据，仅把输出开关改回 `false`，排空请求并重新执行上面的重建、健康检查命令。使用同一会话回看并追加一轮，验证序号和末轮标记连续，重新开启后仍可回看。不要切回只写旧 PostgreSQL 目录的镜像，也不需要反向迁移。

### 4. 异常处理

同一 `thread_id` 在锁内核对 MySQL 主表、实际末轮和 PostgreSQL 快照。MySQL 主表与轮次表不一致、读取失败或归属冲突时停止处理，先检查连接、权限和两表进度。若 MySQL 正常而 Context 缺失、过期或末轮不符，则保留展示历史，用空 `ConversationState` 续聊，避免沿用上一次问诊变量。仅当旧快照和已导入轮次仍能核验为同一版本时，才会按原过期时间补标。

保存时先在 MySQL 同一事务中追加本轮、更新目录和末轮 ID，再保存 PostgreSQL Context。MySQL 提交应答丢失时，仓储用新连接按 `turn_id` 核实并幂等重试一次，不重跑模型或工具。若仍无法确认，停止推进 Context，检查 `chat_history_save_failed` 和运行终态。若只有 PostgreSQL 保存失败，MySQL 已提交记录仍可回看。两库之间没有分布式事务，增量 SSE 可能早于落库，客户端收到帧不能证明该轮已写入历史。

## 历史查询与绑定规则

四个查询入口均要求服务身份。按部署要求传入 `user`、当前租户和活动角色，使用与原会话相同的接入方。GET 用查询参数，POST 用 JSON 请求体 `{"user":"demo","inputs":{"role":"patient","space_id":"demo-space"}}`，分页参数和 `conversation_id` 仍放在 URL 查询串中。身份票据和资源令牌只放在受保护的请求体中。

| 接口 | 查询参数和翻页方式 |
| --- | --- |
| `GET /v1/conversations`、`POST /v1/conversations/query` | 按更新时间和主键降序。下一页的 `last_id` 取本页最后一条会话的 `id` |
| `GET /v1/messages`、`POST /v1/messages/query` | 必传 `conversation_id`。按 `seq` 降序，下一页的 `first_id` 取本页最后一条消息的 `id`，形如 `conversation_id:seq`。仅 GET 还兼容 `last_id`，同时提供时优先 `first_id` |

两类接口的 `limit` 默认 20，限制在 1 到 100，返回 `limit/has_more/data`。只有当前授权范围内的可见记录参与翻页。无效游标返回空页，不能跨会话复用消息游标。

- **知识空间隔离适用于全部历史入口**。配置 `knowledge_sources`、`knowledge_corpus_path` 或启用 `portfolio_enabled` 后，四个查询入口都要求显式指定当前空间。GET 使用 `space_id`，POST 使用 `inputs.space_id`，兼容 `spaceId` 和 `spaceid`。缺失、空白或多个别名值冲突时返回 422。缺失空间会在读取历史或执行回填前结束请求。不同空间以及没有可核验空间的旧会话均不可见。
- **会话归属和当前业务权限须同时符合**。`owner_key` 由租户、终端用户、角色和接入方确定。还须校验当前授权范围、患者解析结果、机构与资源授权。绑定患者、就诊或医院的历史应通过 POST 提交对应的患者身份、身份票据或 `resource_context_token` 等原业务输入。仅凭服务令牌、用户标识、手机号或已知会话 ID 无法恢复这些权限。未获授权的会话从列表隐藏，详情返回 404。显式凭据或请求校验失败按原接口返回 403、422 或 503。
- **问诊和运营中的无绑定普通问答可只读回看**。服务须能证明该会话未绑定患者、就诊或机构，且当前授权范围一致。问诊还要按已存位置、就诊 ID 和患者范围重算问诊指纹。仅有位置的问诊房间与绑定患者的房间分开。问诊续聊须带当前 `inputs.pos`。桥接调用须同时给出 `source_app`、`caller_conversation_id` 和 `pos`，相同外部会话在普通、问诊及不同问诊目标下分别定位，客户端保存服务返回的内部 `conversation_id`。

具体规则见[身份计算](../../../src/meta_agent/orchestration/identity.py)、[会话选择](../../../src/meta_agent/application/conversations.py)、[授权、分页及提交协调](../../../src/meta_agent/application/chat_sessions.py)和[旧会话核验](../../../src/meta_agent/application/legacy_conversations.py)。

## 客户端接入

首选 `POST /v1/chat-messages`，兼容别名 `POST /compat/dify/v1/chat-messages`。`POST /v1/chat` 按[请求模型](../../../src/meta_agent/api/schemas.py)分流，JSON 含 `request_id` 时进入 Native，省略该字段才进入 Dify。需要明确幂等键的 Dify 调用使用前两个地址。Native、运行状态及取消接口延续原生契约。

在线问诊通过现有聊天入口的 `consultation_room` 分支交付结构化消息。独立的 `POST /compat/dify/v1/workflows/run` 仍返回 501。开启输出开关后，Dify 聊天与两个消息详情入口在成功响应中返回 `X-Chat-Response-Format: structured`，CORS 暴露该头。关闭时该响应头缺省。会话列表保持原外层结构。

| 原来混在 `answer` 的内容 | 开启后的放置位置 |
| --- | --- |
| `[Answer:]` 后的文字、正常问答和澄清 | `answer`。没有可读文字时为 `""` |
| `[timestamp=…]` | `metadata.input_timestamp`，按旧逻辑决定是否输出，保留字符串精度 |
| 场景编码 | `metadata.actions[]` 中的 `scene_command`。直接保留已验证的 `command_code`、`action_id`、`command_order`，如 `command_code="[ClickPoint:]0"`。实时 SSE 保留原动作帧顶层 ID 和顺序。前端仅从此数组派发一次 |
| 用户要求打开历史的 `[web]` | `metadata.actions[]` 中的 `open_page`，附 `url`。仅依据本轮成功的 `open_chat_history` 工具结果生成动作，并固定动作 ID 和顺序 |
| 报告的 `[Cweb]` 和配套 `[web]`、适配器补的 Markdown 图片 | `metadata.artifacts[]`。客户端优先显示 `display_url`，缺省时用 `url`。配套页 `page_url` 供点击。用 `artifact_ref` 去重 |
| 问诊 JSON 字符串 | `metadata.clinical_events[]`，每项沿用已核验的问诊原对象，`answer` 取去掉旧协议前缀的 `display_text`。仅有文字的降级结果走正文 |
| 医院运营 Markdown 报表 | `metadata.table_markdown` 保留已清洗的渲染结果，`answer` 给出简要说明。前端按 Markdown 展示 |

同轮既生成报告又要求打开历史时，即使两个页面的 URL 相同，也分别保留报告的点击入口和用户要求的跳转动作。汇总多个独立目标时，按原顺序保留各项制品和正文修订后的结果。若同一条消息确有多张运营表，则将各表按原顺序以空行连接到 `table_markdown`。

例如首次阻塞报告可返回以下完整消息。图片、证据引用和调用统计保留在原位置。

```json
{
  "event": "message",
  "task_id": "run_demo",
  "id": "message_demo",
  "message_id": "message_demo",
  "conversation_id": "conv-demo",
  "mode": "chat",
  "created_at": 1800000000,
  "answer": "单次训练报告已生成，请查看下方图片。",
  "metadata": {
    "request_id": "req-demo",
    "reused": false,
    "status": "succeeded",
    "tool_calls": 2,
    "llm_calls": 1,
    "knowledge_retrieval": [],
    "action_delivery": {},
    "input_timestamp": "150.260",
    "artifacts": [{
      "artifact_ref": "report-01",
      "url": "https://example.test/reports/01.png",
      "evidence_id": "ev-01",
      "expires_at": null,
      "page_url": "https://example.test/chatPage/"
    }]
  }
}
```

### 首次交付和重试

- 前端只从首次执行的业务 `message.metadata.actions` 派发，按 `command_order` 排序并按 `action_id` 去重。正文为空也可能携带合法动作。报告的 `page_url` 仅供点击。普通模型文本、工具预览和历史字符串不能触发操作。
- Agent 和问诊走实时 SSE，动作随对应的业务 `message` 下发。计划分支等修订定稿后汇总，只在业务 `message` 交付获准的 `open_page`，沿用原有不额外派发 `action_ready` 场景命令的行为。`workflow_finished` 和 `message_end` 不重复交付动作或问诊操作。`action_delivery` 是交付状态，`delivery_unknown` 不能证明客户端已执行。
- Dify 未传 `request_id` 时每次生成新编号。同一授权范围和默认 30 分钟幂等窗口内，以原请求体和原 `request_id` 重试，按当前格式返回只读快照。运行中为 202，已结束为 200，相同编号对应不同请求内容为 409。即使首次请求是 SSE，命中复用也返回 JSON。切换格式不会触发二次执行，超出窗口后不能依赖原编号去重。
- 历史和重试均不下发可执行动作或问诊原对象。旧轮缺少展示摘要时仅返回可核验的清洗文字。新轮在旧格式下按存量展示字段恢复标签，结构化模式按需补 `metadata`。表格及报告附件以本页可恢复内容为准。

## 验证命令

以下回归使用合成数据，覆盖开关切换、增量和定稿 SSE、问诊、跨格式重试、空间隔离、旧会话导入和版本核对。在仓库根目录运行。

```powershell
uv run --locked --extra dev --extra postgres --extra llm-deepseek pytest -rs tests/test_chat_structured.py tests/test_chat_projection.py tests/test_chat_compat.py tests/test_dify_history.py tests/test_chat_history.py tests/test_consultation_sessions.py tests/test_history_migration.py tests/test_legacy_conversations.py
uv run --locked --extra dev --extra postgres --extra llm-deepseek ruff check src tests
```

两库联测需要 Docker、已存在的本地 `mysql:8.0` 镜像，以及专用临时 PostgreSQL 库 `metaagent_test`。测试会写入数据。请在独立测试终端中让 `META_AGENT_TEST_POSTGRES_DSN` 指向该临时库，禁止使用业务库。MySQL 测试夹具使用 `--pull=never` 启动临时容器。缺少开关或 DSN 时相应用例会跳过，检查 `-rs` 输出区分通过与跳过。

```powershell
$env:META_AGENT_TEST_MYSQL_CONTAINER = "1"
uv run --locked --extra dev --extra postgres --extra llm-deepseek pytest -rs tests/infrastructure/test_chat_history_mysql.py tests/infrastructure/test_chat_dual_store.py tests/infrastructure/test_postgres_runtime.py
```

上线抽查使用合成用户，至少覆盖一次旧格式与结构化格式的同会话续聊、同一请求重试、缺空间的 422、跨授权详情的 404、动作只交付一次及切回旧格式后的历史连续性。详见[响应与权限测试](../../../tests/test_chat_structured.py)、[迁移用例](../../../tests/test_history_migration.py)和[双库恢复用例](../../../tests/infrastructure/test_chat_dual_store.py)。

## 附录 · v1 字段覆盖核查

上层完整 Schema 草案曾通过其自带示例校验，但会拒绝部分 v1 兼容字段。下表记录选择[增量 Schema](answer-extension.schema.json)的依据，来自本地代码和合成数据，无法据此推断线上出现频率。

| 现有接口的内容 | 完整草案的覆盖情况 | M1 的处理方式 |
| --- | --- | --- |
| 聊天请求 | `user/query/inputs/conversation_id/response_mode/request_id/files/auto_generate_name` 八个顶层字段齐全。Schema 并不完全复刻运行时的兼容转换，例如旧实现可识别全角数字的版本字符串 | 继续通过现有请求模型和角色、资源校验。无需新增请求参数或为请求更换校验器 |
| 阻塞消息、重复请求的快照 | `event/task_id/id/message_id/conversation_id/mode/answer/metadata/created_at` 九个外层字段齐全。完整草案还强制新增三个数组 | 保留九个外层字段和原 `metadata`，按本轮实际内容添加可选属性 |
| 报告 | 现有 `metadata.artifacts[]` 里的 `artifact_ref/url/expires_at/evidence_id` 对外可见。完整草案迁到顶层并要求 `type`，会拒绝 `evidence_id` | 报告保留原路径和源字段。只补配套的 `page_url`。如实际展示地址经公开前缀改写，再补 `display_url` |
| 时间戳 | 已有后处理接受 Unicode 十进制数字，例如 `１２.３`。完整草案使用 ASCII 数字，会拒绝这类原值 | 复用原有时间戳校验，通过后将原字符串写入 `metadata.input_timestamp`，保留尾零 |
| 检索来源 | `metadata.knowledge_retrieval` 名称保留，子对象被收窄。Portfolio 的 `kb_ids/query_decisions/policy_version` 和引用的 `source_locator/version_id/release_id/chunk_id/content_hash/score` 等会被拒绝。Remote 引用的 `id/locator/ref` 同样不在允许列表 | 复用已有响应里的检索元数据，仅在同一授权范围内交付。现有来源不重新建模 |
| 消息历史 | `limit/has_more/data` 和行内 `id/conversation_id/query/answer/created_at` 已覆盖。行内 `inputs/feedback/retriever_resources/message_files` 四项遗漏，哪怕原值为 `{}/null/[]/[]` 也不能通过封闭 Schema | 保留九项和游标格式，按权限分页，按需投影清洗后的正文及可回看的展示信息 |
| 增量 SSE 和节点 | 七种生命周期及业务帧都有定义。原动作帧的顶层 `action_id/command_order` 在完整草案中移入数组。`node_finished.data.outputs` 当前携带工具实际的输出对象，而草案只允许 `tool_name/artifact_ref/action_id`。例如普通医生查询的 `has_results/no_results/cache_hit` 会被拒绝 | 保留既有动作帧标识、节点输出和生命周期。仅在应交付的业务 `message` 上将动作码移出 `answer` |
| 汇总后发送的 SSE | 计划分支第一条 `message` 来自阻塞适配器，本来就有含 `status/reused/tool_calls/knowledge_retrieval/artifacts` 等的完整 `metadata`。草案的增量 `message.metadata` 只允许 `input_timestamp`。该分支 `message_end.metadata` 同样可能有 `artifacts` | 两条流式路径分别保留自己的元数据。终态只作汇总，新增的可执行内容只交付于首次业务消息 |
| 问诊 | 病历、医嘱、医生推荐、处方、量表、结束确认均有承载位置。但量表子流程实际使用 `prescription_*` 事件名及载荷键，完整草案改成 `scale_*`。有些上游透传值也比草案宽，例如数字型医生 `phone`、数组型训练明细 `GameImg`。后两项为合成输入下代码可达，并非线上出现频率结论 | 从可信问诊子流程核验的 `{event, display_text, payload}` 原样作为对象交付。保留事件名、候选 ID 和载荷键。正文仅取用于显示的文字 |
| 错误、原生状态和会话索引 | `error` 帧和典型 HTTP 错误外壳均有覆盖。当前 FastAPI 的 422 字段错误可带 `input/ctx`，草案只接纳公开的 `constraints` 等属性。Native 状态、取消和会话列表属于另外的现有契约 | 聊天输出改造只处理含答复的业务对象。沿用现有错误处理和原生接口。错误脱敏可单独实施，避免为了通过新 Schema 复制或扩大敏感输入的可见范围 |

证据见[阻塞与汇总流式输出](../../../src/meta_agent/events/dify.py)、[增量 SSE 与节点输出](../../../src/meta_agent/adapters/dify.py)、[聊天及历史路由](../../../src/meta_agent/api/routes.py)、[制品字段](../../../src/meta_agent/contracts.py)、[标签后处理](../../../src/meta_agent/flows/default/post_process.py)、[医生推荐](../../../src/meta_agent/flows/consultation_room/invite_doctor.py)、[量表选择](../../../src/meta_agent/flows/consultation_room/scale_assessment.py)、[Portfolio 引用](../../../src/meta_agent/domains/portfolio.py)和[Remote 引用](../../../src/meta_agent/domains/remote_knowledge.py)。完整草案中的相应限制见[消息](../message.schema.json)、[SSE](../stream.schema.json)、[历史](../history.schema.json)、[问诊](../clinical.schema.json)和[HTTP 错误](../error.schema.json)。

不同出口保留各自的消息 ID 和拼接方式。实时 SSE 生成独立的消息 ID，阻塞及重试则由运行 ID 派生。对于两个独立目标的正文 `A`、`B`，增量片段直接拼接、工作流汇总、阻塞汇总分别可能得到 `AB`、`A\nB`、`A\n\nB`。对照两种格式时，应按各出口自身的修订替换、去重和分段规则核验正文。

增量 Schema 只检验含 `answer` 的对象及本次扩展。它允许原有的其他字段，因此还要用既有回归测试核对透传完整性。节点、终态、HTTP 错误等不含 `answer` 的报文沿用各自契约。工作流汇总的 `data.outputs` 可用增量 Schema 的 `#/$defs/ReadOnlyAnswer` 校验。业务来源、授权与单次交付由应用层检查，具体实现见[共享内容投影](../../../src/meta_agent/adapters/chat_content.py)、[事件发送器](../../../src/meta_agent/events/stream.py)和[聊天仓储](../../../src/meta_agent/infrastructure/chat_history.py)。
