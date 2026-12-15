# M2 实施规划 · MetaAgent 全链路 Trace 与 MySQL 对话归档

**实施版，2026-12-14**　[上线说明与实现入口](archive_runtime.md) · [三表 DDL](archive.sql) · [手工迁出、校验和单轮复盘](archive_export.md)。下文保留开发前的设计依据与验收条件，源码行号对应 `codex/mem` 的 `20116dd` 及当时工作区中的 M1 终态修正。M2 已按此基线实现，当前源码以函数名和上线说明中的模块链接定位。保留[原 M2 方案](plan_m2_eval_archive.md)和[当前 M1](plan_m1_structured_chat.md)供追溯。

**接口边界**　工作流、工具、模型调用和响应组装均由 MetaAgent 执行。项目借用 Dify 的接口格式，本部署没有请求经过 Dify 平台。源码中的 `DifyChatRequest`、`DifyEventAdapter` 和 `protocol="dify"` 仅标识[本地兼容协议](../../../src/meta_agent/api/routes.py#L171)。本文称为“兼容接口”，不增加外部平台、回调、凭据或平台侧埋点。

本地请求路径为 [聊天路由](../../../src/meta_agent/api/routes.py#L200) → [共用 start_chat](../../../src/meta_agent/api/routes.py#L156) → [ApplicationService.start](../../../src/meta_agent/application/service.py#L126) → [_run](../../../src/meta_agent/application/service.py#L293) → [_dispatch](../../../src/meta_agent/application/service.py#L392)。兼容请求在[本地路由](../../../src/meta_agent/api/routes.py#L228)进入同一条执行路径。归档只建一次运行，协议名用于解释输出差异。

**开发导航**　[八个问题与 Trace 契约](#trace-v1) · [M1 源码埋点](#trace-hooks) · [计时与封存](#trace-lifecycle) · [复盘样例与验收](#trace-checks) · [14 天人工迁出](#trace-export)

## 1. 本轮决定

- M1 负责判定一轮请求的最终结果。M2 按同一个 `run_id` 复制已确认的结果，记录执行过程及交付事实。
- **已确认的中断规则**　若历史已经提交，服务却在持久化最终完成事件前崩溃，同一请求在原幂等窗口内重试时告知本轮中断。已保存的回答留在 M1，回看须另有授权。禁止重跑模型、生成报告、重新下发动作或重复写记忆。
- 归档使用当前聊天历史 DSN 指向的 MySQL 库。DSN 省略库名时 M1 默认使用 `project`。只增加归档表，保留 M1 三张聊天表、两张记忆表、原医疗证据和 PostgreSQL 运行数据的保留规则。
- 正常运行时全量采集授权范围内的内容。M2 默认关闭，启用后以聊天可用性优先。异常缺口独立标记，禁止为了补档重放业务。暂按每 14 天人工同步一次，源库清理单独确认。
- 患者不能自由查询个人聊天记录。保留当前会话续聊和原请求恢复，M2 仅供受控离线评估。开发完成后再验证 20 和 30 并发。

### 从原始方案到 MySQL 三表

原稿将受理和终态整包先后写入 PostgreSQL 的 `chat_archive_outbox`，后台再写入不可变正文 `chat_turn_archive`，后到的交付事件追加至 `chat_turn_delivery_events`。当前方案保留受理、终态确认和动作交付三步，将受理清单、正文块、交付事件直接持久化到 MySQL。两套归档表择一部署。运行期间可多次写入正文块，原稿“每轮两次归档事务”的估算不再适用。

```mermaid
flowchart LR
    P[患者端] -->|当前请求| A[MetaAgent]
    A -->|受理与完成事件| R[(PostgreSQL 运行记录)]
    A -->|可展示问答| H[(MySQL M1 聊天历史)]
    A -->|获准的执行轨迹| W[M2 后台写入器]
    R -->|核对已确认终态| W
    W --> M[(运行主表)]
    W --> B[(正文分块表)]
    A -->|实际传输事件| D[(交付事件表)]
    M --> E[按清单人工迁出]
    B --> E
    D --> E
    E --> F[加密归档包]
    F -->|授权选样| V[离线评估]
```

三张 M2 表由 `run_id` 关联。一轮业务失败也要有归档，所以归档不依赖 M1 已经产生可展示的消息。患者请求和在线 Agent 都没有从评估档案读回原文的路径。

## 2. 统一运行结果的判定

### 2.1 当前流程存在两个容易混淆的状态

1. [Agent](../../../src/meta_agent/agent/runtime.py#L359) 可以先算出业务目标成功，[默认流程](../../../src/meta_agent/flows/default/__init__.py#L37) 随后发出 answer_part，[历史保存](../../../src/meta_agent/application/service.py#L310) 发生在后面。工作区 M1 已在 [Repository.save_run](../../../src/meta_agent/infrastructure/repository.py#L362) 按 [confirmed_status](../../../src/meta_agent/contracts.py#L541) 保存已确认的运行状态。无完成事件时仍为 running。采集器不得把执行中的临时 status 当作最终结果。
2. [本地兼容事件适配器](../../../src/meta_agent/adapters/dify.py#L29) 会将内部 `partial` 映射成兼容工作流状态 `succeeded`。两者分别保留，Eval 使用内部原值，前端继续遵循现有协议。

### 2.2 每个事实只指定一个来源

| 事实 | 权威来源 | M2 记录和用途 |
|---|---|---|
| 本轮最终结果 | PostgreSQL `runs` 中唯一已持久化的 `completed.payload.outcome` | `run_outcome` 原样复制，包括 partial、clarification、unavailable 等。未确认时为空 |
| 哪些业务目标完成 | 同一完成事件中的 `goal_statuses`、`task_statuses` 和实际工具轨迹 | 区分工具成功、工作流部分成功、整轮失败。恢复时保留已观测的业务结果 |
| 历史是否提交 | MySQL `agent_conversation_turn` 中经属主校验的 `(thread_id, turn_id=run_id)` | `history_state` 取 committed、not_committed、not_applicable、unknown。查库失败不推断未提交 |
| 归档是否写全 | M2 主表清单与正文分块校验结果 | `archive_state` 管写入进度，`trace_complete` 管原始轨迹完整性 |
| 动作是否发送 | 服务端传输事件 | 按动作保留 dispatched、delivery_unknown、transport_closed。客户端是否收到、执行仍需独立证据 |

**一致性约束**　同一个 run 的在线完成结果和归档中已确认的 `run_outcome` 必须相等。其他维度允许不同。M1 的 `record.status` 在执行中可作为内部计算值，向外查询时只按完成事件投影。PG 到期后，已校验的 MySQL 终态副本供离线分析，不能用于延长请求幂等期或恢复在线访问权限。

### 2.3 正常路径

```mermaid
sequenceDiagram
    participant C as 患者端
    participant A as M1 应用服务
    participant P as PostgreSQL 运行记录
    participant H as MySQL 聊天历史
    participant W as M2 后台写入器
    participant M as MySQL 归档表
    C->>A: 发起聊天
    A->>P: 沿用原有受理与幂等映射，保存 run_id
    A-->>W: 提交受理标识和已清洗的本轮输入
    W->>M: 按 run_id 建立 open 清单
    loop 模型、工具、后端请求
        A-->>W: 交接已授权的轨迹片段
        W->>M: 压缩、分块、幂等写入
    end
    A-->>C: 按 M1 协议发送可用的流式业务消息
    opt 本轮需要保存历史
        A->>H: 原事务提交本轮及目录
        H-->>A: 已确认或提交结果不确定
        A->>P: 按 M1 规则更新短期 Context
    end
    A->>P: finalize_once 一次保存最终 status 与 completed
    P-->>A: 提交确认或回读确认
    A-->>C: 连接仍可用时交付终帧或阻塞回复
    A-->>W: 交接同一份完成快照
    W->>M: 核对并冻结完成摘要，继续接收本次响应帧
    A-->>W: 独立交接动作发送与传输关闭事件
    W->>M: 追加交付轨迹，首次传输终结后核对末序号和哈希
```

终态交接和通知客户端均以 PG 提交确认为前提，二者互不等待。连接断开也要执行收尾。定稿式 SSE 可能在业务结束后才发送动作，必须留出记录实际发送结果的时间。完整正文等待运行和传输两个条件后封存，详见[第 7.3 节](#trace-lifecycle)。

## 3. 工作区 M1 的现有实现与 M2 接入边界

| 位置 | 工作区 M1 实现 | 未开启 M2 时的价值 |
|---|---|---|
| [application/service.py](../../../src/meta_agent/application/service.py#L170) | 受理重试、正常结束、异常、取消、启动前取消和重启恢复统一检查完成事件，统一使用 `finalize_once` | 消除提前返回成功、重复取消或重复结束 |
| [events/stream.py](../../../src/meta_agent/events/stream.py#L58) 和 [repository.py](../../../src/meta_agent/infrastructure/repository.py#L381) | 将持久化完成事件与向 SSE 队列投递分开。按 run 加锁，持久化成功后才发布。后到的交付更新只合并动作状态 | 断线、队列关闭和旧对象写回都不能抹掉终态 |
| [api/routes.py](../../../src/meta_agent/api/routes.py#L102) 和 [events/dify.py](../../../src/meta_agent/events/dify.py#L62) | 原生和兼容接口的重试、状态查询共用运行投影。活动且无完成事件时，同键重试返回 202，状态查询仍按原接口返回 running。恢复中断时优先展示中断提示 | 保留现有 URL、格式、鉴权和首次流式交付行为 |
| [get_for_turn](../../../src/meta_agent/infrastructure/chat_history.py#L526) 和 [has_committed_turn](../../../src/meta_agent/application/chat_sessions.py#L359) | 按属主、绑定和精确轮次只读核验；M2 另在保存点采集追加、进度读取与 Context 结果 | 旧轮的存在性不依赖 last_turn_id |

M2 开启时才接入轨迹采集。请求入口记录实际协议、流式或阻塞模式、输出格式、授权隔离键及版本。仅把必要的小型关联信息随原 PG 运行记录保存，不在 PG 保存长期轨迹或第二份归档正文。新增内部字段不通过公共 metrics 返回。

### 3.1 M2 接入收尾流程的伪代码

```python
async def finalize_once(self, payload, *, interruption=None):
    async with self.lock:
        if existing := self.record.completed:
            return existing
        candidate, event = prepare_completion_as_in_m1(self.record, payload, interruption)
        saved, created = await self.repository.commit_completion(
            candidate, recovery=interruption is not None
        )
        apply_saved_fields_as_in_m1(self.record, saved)
    # 唯一新增的观察点。只冻结已确认结果，观察器内部隔离异常并按事件 ID 去重
    self.trace.try_offer_terminal(saved.run_id, saved.completed)
    if created and interruption is None and not self.closed:
        await self.queue.put(event)
    return saved.completed
```

上例以两个 `*_as_in_m1` 函数简写 M1 原有的事件构造和结果回填。提交未确认时保留原异常路径，不进入归档确认。实际接入放在 [finalize_once](../../../src/meta_agent/events/stream.py#L58) 中 [commit_completion 返回](../../../src/meta_agent/events/stream.py#L83) 之后。沿用 M1 已有锁和确认逻辑，禁止重新持锁调用 save_run，禁止再次构造 completed。完成摘要取 `run_id、event_id、seq、outcome、goal_statuses、task_statuses` 的规范化内容，排除后续变化的交付字段。错误码从失败事件或恢复原因单独采集，保持对外协议不变。

上线时先排空旧实例的在途请求。原有记录按 `events` 中的完成事件兼容读取，不批量改写历史。启动恢复、同键重试、主动取消三条路径必须在锁内重新核实完成事件和活动任务。恢复写回保留既有过期时间，不重建请求映射。历史查证只决定历史提示和归档标记，不能取代运行结果。

### 3.2 重试与修正矩阵

| 观察到的情况 | 在线处理 | 归档处理 |
|---|---|---|
| 已有完成事件，同键重试 | 原作用域与请求摘要核对通过后复用结果，不再发动作 | 只补缺失项，已确认结果不变 |
| 已有业务成功值，尚无完成事件，任务仍活动 | 仍为 running，同键重试 202 | 保持 open |
| 业务目标成功，历史提交未确认 | 沿用 M1 的 failed 和 chat_history_save_failed，不重跑工具 | 保存目标成功和运行失败。后续核实已落库时只修正 history_state |
| 历史已提交，仅 PG Context 写失败 | 保留原运行结论，下一轮版本不匹配时冷启动 | 保留 committed，单记 Context 故障 |
| **历史已提交，写完成事件前崩溃** | 在持有实例租约、确认无活动任务、PG 可读且仍有效后，补一次 cancelled / process_interrupted。重试提示中断，历史保留 | run_outcome=cancelled，history_state=committed，来源为恢复，缺失轨迹明确标记 |
| PG 已提交，发送终帧前崩溃 | 复用已存结果，不改为 cancelled | 用同一完成事件补齐，未闭合动作独立标为交付不确定 |
| MySQL 归档写失败或回执丢失 | 不改变运行结果 | 先按键和哈希读回，再补写缺块。无法重建的内容标 incomplete |
| PG 暂时不可读 | 保持未知，禁止把数据库故障当作中断 | 退避复核，不凭历史行推断成功 |
| PG 已过期，无可信完成副本 | 不延长原请求期限，不恢复失效运行 | run_outcome 留空，记录 terminal_unknown，从基于终态的评分中排除 |
| 已确认的终态摘要冲突 | 在线只信 M1 已落库完成事件 | 隔离冲突并告警，保留旧摘要和核对依据，人工核验后修正归档，禁止反向覆盖在线结果 |

无历史回看权限时，建议提示“本轮处理中断，请先核实操作结果，避免重复提交。”只有历史行已核实且本次回看已获授权，才提示“本轮处理中断，已保存的回答可在授权页面查看。”重试响应不返回旧命令、临床动作或签名地址。保留同键不同摘要冲突处理，超出原幂等窗口后按原 M1 语义处理。

## 4. M2 只在 MySQL 保存一份完整正文

沿用[现有 MySQL 8.0 表约定](chat_history.sql)的 UTC 时间、标识符大小写和属主隔离。归档表使用独立权限，逻辑关联 M1，避免外键把聊天历史和归档的生命周期绑在一起。取消原方案中 PostgreSQL 整包 outbox 再转存正文的步骤。MySQL 主表兼作写入清单，分块写入即为最终存储位置。

| 新表 | 主键与关键列 | 写入规则 |
|---|---|---|
| `agent_run_archive` | 主键 run_id。含 thread_id、conversation_id、owner_key、tenant_id、space_id、role、client_id、scope_key、请求摘要、创建及完成时间、协议与版本、终态摘要、run_outcome、history_state、archive_state、trace_complete、missing_reason、分块数、原始及存储字节数、正文 SHA-256、transport_closed_at | 每轮一行。受理时建 open，终态和正文可分别到达。按归档状态和时间、线程和时间、租户和空间及时间建立索引 |
| `agent_run_archive_part` | 联合主键 (run_id, part_no)。含 codec、schema_version、payload MEDIUMBLOB、raw_bytes、stored_bytes、part_hash | 已清洗内容按序无损压缩、分块。重复写入同一块先核对哈希，内容不一致则隔离 |
| `agent_run_delivery_event` | 联合主键 (run_id, action_id, source_seq)。含 kind、status、transport、recorded_at | 同一动作按单调序号追加，事件重试使用原序号。正常关闭和异常关闭均留痕。无动作的轮次只记主表传输结束时间 |

**归档状态**　`open` 接收分块、已确认终态和首次请求的传输观察。收齐第 7.3 节规定的封存条件后，完整轮次进入 `complete`。轨迹无法重建时进入 `incomplete`，记录缺失范围和原因。摘要冲突进入 `conflict`。封存后正文只读，后到的动作状态独立追加。不得使用 request_id 抢占归档写入权，同名请求在幂等窗口外可对应新 run。

**分块建议**　以约 1 MiB 为初始分段大小，逐块无损压缩并复查实际编码后的大小。记录格式版本、压缩前后字节数以及 SHA-256，编码和重组规则见第 5.2 节。不对整个正文建 JSON 索引。建表前核对连接双方 `max_allowed_packet`，限制转义后的单条 SQL 和批量写入总大小，详见 [MySQL 通信包限制](https://dev.mysql.com/doc/refman/8.0/en/packet-too-large.html)。

### 4.1 最小可靠交接

1. 启用归档的运行随 M1 的 PG 快照带上采集版本、可信关联键和完成摘要所需的小型信息。运行中只在内存中维护当前批次，优先把已结束的模型和工具调用交给后台写入。队列不承担持久化承诺。
2. 后台按 run_id 有序写块，不同 run 可并发。只有分块收到 MySQL 确认才释放对应待写内容。短暂故障在字节预算内退避重试。超时后先查原主键及哈希，避免重复写入。
3. 进程取得[现有单实例租约](../../../src/meta_agent/infrastructure/container.py#L114)后，在原清理循环前启动恢复。运行期间定时小批核对未完成清单，并反向核对仍有效且启用采集的 PG 运行，覆盖 MySQL 连受理行都没写成的情况。仅扫描有效记录，恢复读取不续期。活跃任务不按超时猜定终态。
4. 独立检查尚未闭合的交付，覆盖 M1 已完成而首次传输尚未终结的运行。先排除仍在线发送的连接，中断后仅为未闭合动作补一次 delivery_unknown 和关闭事件。阻塞响应缺少客户端确认，保持交付未知。
5. 停机先停止受理，完成运行收尾，再限时排空写入器。持续故障时告警并记录未确认范围。PG 运行记录默认保留 30 分钟，跨过整个保留期的故障可能连受理标识也丢失。已在内存中但尚未落盘的原始轨迹无法凭历史摘要重建。

这是优先保障在线聊天的方案。若未来硬性要求任何故障下都不丢完整轨迹，需要另行评审持久化交接以及写入不可用时是否允许拒单。本期不引入此依赖。

### 4.2 采集清单与数据边界

| 采集层 | 当前 M1 接入点及规则 |
|---|---|
| 请求与回复 | 记录本轮允许留存的完整输入、业务决策、原始模型答复、后处理答复、实际输出模式和双格式投影。明确区分“可生成的投影”和“实际已发送的帧” |
| 模型 | [Agent 中间件](../../../src/meta_agent/agent/runtime.py#L68)、问诊直调、规划器、事实选择器。保存每次调用输入输出、异常、用量及模型、提示词、工具 Schema、代码版本。缺失用量留空 |
| 工具 | 在 [invoke_tool](../../../src/meta_agent/agent/tools.py#L400) 覆盖原参数前采集。记录 logical_call_id、父子关联、缓存命中、重试、工具结果和已授权的证据引用。缓存命中不虚构 HTTP 请求 |
| 实际后端请求 | 捕获 AIWebApiClient、医生、场景、问诊、MaxKB、组合知识服务，以及[普通远程知识](../../../src/meta_agent/integrations/knowledge.py#L166)和[报告回源独立客户端](../../../src/meta_agent/infrastructure/container.py#L144)。仅统计 MetaAgent 实际可见的请求。逐一登记客户端，按真实请求次数独立核对 |
| 记忆与安全 | 保存调用状态、条目 ID、版本和使用原因。动态注入块、记忆工具自述参数、报告回源页块不进入归档。同步检查原始 AIMessage、tool_calls、additional_kwargs、异常、嵌套 JSON 和签名 URL，按来源过滤，保留获准的本轮用户原话 |

未授权候选和登录请求响应只保留安全元数据。图片和报告文件不复制到调用轨迹。过滤在进入队列、压缩、计算哈希和写库前执行。工具的既有读取上限及业务授权继续生效。策略性省略明确标记，区别于系统故障导致的轨迹缺失。对外不提供归档查询接口。Eval 仅通过受控导出读取，并基于授权租户、知识空间、属主、线程限制范围，不能仅凭 conversation_id 导出。

### 4.3 用一轮训练报告说明三张表如何配合

患者发出“请把上次 IReGo 训练的报告生成图片给我”。假设本轮标识为 `R1`，有两次模型调用、一次逻辑工具调用、四次真实后端请求。详见[第 8 节复盘示例](#trace-checks)。

1. 主表创建 `R1`，记录授权范围与工作流，正文按次记录模型和提示词版本。患者重复提交相同请求，命中 M1 的幂等记录时仍使用 `R1`，不生成第二份业务档案。
2. 正文记录第一次模型调用选择报告工具并给出参数。工具先读取分析，再生成报告。若图片探测先发 HEAD 收到 405，再用 Range GET 收到 206，就保留四个请求的关联与耗时。图片探测只记类型、字节数和状态码。
3. 正文继续记录第二次模型调用、后处理前文本、最终允许展示的回复和受控报告引用。主表可直接筛选“一次工具、四次请求、两次模型调用”的样本，无须扫描所有压缩块。
4. M1 持久化 completed 后，M2 确认运行结果。实际存在动作时，交付表按动作记录发送前状态、服务端发送和连接关闭。普通图片只需关联响应帧。断线时允许交付未知，已确认的运行结果保持不变。
5. 离线复盘可判断问题发生在选错工具、上游返回错误、模型解读偏差、后处理改写或客户端传输哪个环节。授权评估使用固定依赖结果，不重新生成患者报告。

### 4.4 患者历史访问边界

**拟议策略**　患者能在当前会话聊天，系统可按现行授权使用有限的当前会话上下文。聊天历史留存、历史回看授权和离线评估授权分别管理。患者身份、会话属主匹配或提供标识，均不足以单独授予历史读取权。

| 入口 | 建议行为 |
|---|---|
| 当前聊天与续聊 | 校验当前接入方、用户、空间及会话范围。保留必要的上下文，不因要求“把以前的对话都找出来”而扩大范围 |
| M1 会话目录与详情 | 患者默认无权列举、翻页、搜索或导出。若产品批准单次回看，由可信后端核验允许的会话、动作、有效期和调用方。未授权时不返回标题、摘要或正文 |
| Agent 工具和报告链接 | 患者默认不暴露历史页工具。后端执行入口和目标页面独立校验权限。生成报告可返回已获准的报告，不附带聊天历史入口 |
| 状态、取消与同键重试 | 限原授权会话、请求和有效窗口。保留当前请求必要的结果恢复，禁止仅凭 run_id 读取其他轮次的答案。无历史权限时，状态与取消仅给必要状态，不提供旧对话原文 |
| M2 三表和迁出包 | 禁止患者、前端及运行中的 Agent 查询。应用内写入器仅做入库和核对。人工迁出和离线分析分权，按租户、空间、属主及用途限制访问，记录操作审计 |

**当前 M1 仍需调整**　患者角色继承 [history.open](../../../src/meta_agent/roles/__init__.py#L54)。[工具](../../../src/meta_agent/domains/chat_history.py#L40)负责生成历史页面链接，[报告后处理](../../../src/meta_agent/flows/default/post_process.py#L133)也会附加页面地址。[历史路由](../../../src/meta_agent/api/routes.py#L367)已校验服务身份和数据归属，需要再加患者回看授权。同步检查 [运行快照](../../../src/meta_agent/api/routes.py#L102)、[中断提示](../../../src/meta_agent/application/service.py#L238)及聊天页自身的数据接口，避免从其他入口读取相同内容。禁止只隐藏前端按钮。

<a id="trace-v1"></a>

## 5. Trace v1 数据契约

**一条运行轨迹对应一次新受理的 MetaAgent 运行。** 复盘入口是 `run_id`。先从主表看分支、模型、耗时和完整性，再按下面的证据路径展开正文与动作事件。所有新增字段均用于内部归档，不改变聊天接口响应。

### 5.1 八个复盘问题与证据路径

| 编号 | 复盘问题 | 按什么顺序查 | 判断边界 |
|---|---|---|---|
| Q1 | 当时收到了哪些上下文？ | 按 `model_call_id` 找 `model.input`，还原有序消息、提示词、工具定义及每个来源的裁剪记录 | 只据本次实际提交给模型适配层的内容作答。未注入、已过期、受限省略单列 |
| Q2 | 为什么选择这个工具？ | `decision` → 当时可见工具及规则 → `model.output.tool_calls` → `tool.begin` | 区分模型选择、固定路由、预取、兜底和重试。模型未给可见理由时只展示可核验线索 |
| Q3 | 参数正确吗？ | 按逻辑调用逐字段比较模型提议、校验结果、绑定后的业务参数、实际请求参数 | 区分格式有效、授权有效和符合用户意图。最后一项需要对照用户请求或评估标注 |
| Q4 | 后端实际返回了什么？ | `tool` → `gateway` → 每次 `http` → 已核验业务响应 → `evidence_id` | 区分网络失败、业务失败、缓存、过滤和模拟响应。禁止将摘要当作完整返回 |
| Q5 | 模型是否正确理解数据？ | 源字段 → 解析结果 → 压缩结果 → 下一次模型输入 → 模型答复中的具体陈述 | 找出首次偏差。缺少证据、单位不一致或对象不明时留待核验 |
| Q6 | 原始答复和最终展示有何不同？ | 原始公开输出 → 文本提取 → 业务改写 → 协议投影 → 实际下发帧 | 只证明服务端发送的内容。前端实际渲染需要前端回执 |
| Q7 | 报告生成成功了吗？ | 按 `report_id` 独立追踪分析、生成、引用、探测、投影、发送 | 分别回答是否生成、能否访问、是否随响应发送。客户端未回执时保持未知 |
| Q8 | 哪个环节最慢？ | 按时间轴比较等待、执行、关键路径、首个业务响应和最后发送 | 并行子调用不能直接相加。提供耗时最大的单步和实际阻塞返回的步骤 |

### 5.2 关联标识与物理存储

| 标识 | 定义和基数 | 建立时机 |
|---|---|---|
| `trace_id = run_id` | 一轮一个，沿用 M1 的 run 标识。历史落库后可按 `(thread_id, turn_id=run_id)` 核对 | 进入接口先创建临时请求计时器，新 run 受理后绑定。鉴权失败不保存业务正文 |
| `request_id / ingress_id` | 前者按作用域幂等，后者标识一次 HTTP 到达。相同请求重试可对应多次到达 | 重试命中原 run 时按原规则读状态，不新建归档、不重放动作、不把重复 GET/重试的耗时算入首轮 |
| `span_id / parent_span_id` | 一次可计时操作一个 ID。根段父 ID 为空，父子关系表示执行嵌套 | 在进入操作前分配。并行子任务分别分配，名称相同仍是不同段 |
| `links[]` | 每项含 `rel、target_id`。跨段引用允许 `selected_by、consumes、retry_of、fallback_of、depends_on、revises` | 模型返回后才执行的工具以链接指向该模型轮次。禁止把工具运行时间算进已结束的模型调用 |
| `model_call_id / logical_call_id / backend_call_id` | 分别取 model、tool、http 段自身的 `span_id`，便于跨表和导出检索 | 模型一次实际调用、工具一次逻辑执行、一次 HTTP 发送各自计数 |
| `tool_call_id / task_id / goal_id` | 原样保留供应商工具调用 ID、M1 任务和目标 ID。工具调用 ID 与模型调用 ID 联合定位 | 缺 ID 时用模型轮次和输出数组下标分配本地关联号，无法唯一配对时记 `unresolved`，不按工具名猜 |
| `evidence_id / fact_id / report_id / artifact_ref` | 引用 M1 的证据、事实、制品。每个待生成报告另分配内部 `report_id` | 发起报告流程时先分配，生成失败或无引用也能追踪。仅有引用不能证明报告可用 |
| `event_id / frame_seq / action_id` | M1 内部事件、一次传输内的帧序号和实际动作。一个事件可能产生零到多帧，一帧也可汇合多个事件 | 本地适配器投影时关联。普通报告图片不人为生成动作 ID |

**三表映射。** 主表增加可检索摘要，正文表存按顺序编码的 JSONL，交付表只存动作状态变化。下列逻辑记录均存入现有三表方案，不为每种调用再建一张表。

| 位置 | Trace v1 补充字段及类型建议 |
|---|---|
| 主表 · 标识与版本 | `request_id VARCHAR(160)`、`schema_version SMALLINT`、`code_revision VARCHAR(64)`、`agent_id / profile_version`、`branch / orchestration_mode`、`protocol / response_mode / response_format`、`policy_version`。多模型、提示词及工具版本按次保存在正文 |
| 主表 · 运行结果 | `completed_event_id`、`terminal_digest CHAR(64)`、`archive_source`、`error_code`、`trace_complete BOOLEAN`、`missing_steps JSON`、`last_seq BIGINT UNSIGNED`、`transport_state`、`completed_at / transport_closed_at / sealed_at DATETIME(6)`。确认不了的终态和时间为 NULL |
| 主表 · 调用摘要 | `model_call_count / logical_tool_count / http_attempt_count / cache_hit_count / report_count INT UNSIGNED`、`tool_names JSON`。模型调用按真正进入 handler 或直调计，预算拒绝单列。工具只按已进入执行的逻辑段去重，拒绝与跳过单列，调度重试不增逻辑数。HTTP 按实际可观测的业务传输尝试计，模型 SDK 及鉴权单独统计 |
| 主表 · 时延摘要 | `run_elapsed_ms / first_frame_ms / first_business_ms / first_text_ms / transport_elapsed_ms / slowest_leaf_ms DECIMAL(15,3)`、`slowest_leaf_span_id`。无观测即 NULL |
| 正文分块 | 延续 `(run_id, part_no)`，从 1 开始。每块补充 `raw_offset BIGINT UNSIGNED`，表示压缩前首字节在 JSONL 中的位置。先按 `seq` 输出规范化 UTF-8 JSONL，以 LF 分隔，再按原字节流分段、各段独立 gzip。`part_hash` 校验存储字节，`content_hash` 校验按序解压拼接的完整 JSONL。重组字节后再解码，允许单行跨块 |
| 动作交付 | 延续 `(run_id, action_id, source_seq)`，关联 `event_id、frame_seq、ingress_id`。每个动作按实际状态变化递增，重复写入沿用旧序号。没有动作时零行，通过正文记录响应和关闭 |

### 5.3 正文记录格式

一行代表一个发生过的事件。下例将一条合成记录展开排版，展示工具参数校验完成后如何回指原模型输出。ID 为缩写。

```json
{
  "v": 1,
  "run_id": "R1",
  "seq": 12,
  "clock_id": "C1",
  "offset_us": 1850000,
  "type": "tool.validated",
  "span_id": "T1",
  "parent_span_id": "W1",
  "links": [{"rel": "selected_by", "target_id": "L1"}],
  "data": {
    "tool_call_id": "call_01",
    "task_id": "agent_tool_1",
    "name": "generate_irego_single_session_report",
    "validation": "passed",
    "proposed_ref": "8#/data/tool_calls/0/args",
    "validated_args": {"session_ref": "synthetic_session_01"}
  },
  "capture": {"state": "full", "policy_version": "p1"}
}
```

| 通用字段 | 规则 |
|---|---|
| `v, run_id, seq` | 整数版本、字符串运行标识、从 1 递增的整数。按同一 run 的接收顺序编号，`(run_id, seq)` 唯一。序号用于重组，时间和 links 用于分析并行因果 |
| `clock_id, offset_us` | 进程内时钟标识和自本次计时原点起的单调微秒数。根事件另含 UTC 时间。重启恢复使用新 clock_id 与 UTC 时间，禁止跨进程相减 |
| `type, span_id, parent_span_id, links[]` | `span.start` 打开计时段，`span.end` 结束。中间各条业务事件归属同一 span。开始时记录 `kind、name、attempt`，结束时记录 `status、duration_us、error_code?` |
| `data` | 业务事件类型决定结构。`?` 表示可选，`[]` 表示数组，`*_ref` 在正文数据引用中使用 `记录序号#JSON Pointer`，只指向同一 run 已清洗的早期记录。业务标识 `artifact_ref`、`session_ref` 等保持原契约 |
| `capture` | `state = full / redacted / scoped / metadata_only / truncated / unavailable`。不完整时附 `reason、omitted_paths[]、raw_bytes?、kept_bytes?`。敏感原文不做可反推的指纹，不可测字节数留空 |

每段状态为 `ok / error / timeout / cancelled / denied / skipped / unknown`，与 M1 的业务 outcome 分开。例如 HTTP 200 可以对应业务失败，取消前成功的模型轮次仍是 ok。发生进程崩溃时，保留已有 start，追加恢复记录说明缺失的 end，不虚构运行时长。

### 5.4 业务事件字典

下表为 `data` 的关键字段。每次调用均捕获独立快照，拒绝、异常或不可观测字段显式标明原因。不允许在收尾时把最后一次结果复制给先前各轮。

| type | 关键数据 | 捕获点 |
|---|---|---|
| `run.accepted` | `started_at_utc, clock_origin, ingress_id, query, allowed_inputs, role, branch, profile_version, code_revision, protocol, response_mode, response_format` | 新请求已通过校验和幂等检查、受理事件保存成功后 |
| `context.built` | `turn_start_index, before_count, after_count, source_blocks[], dropped_groups[], replaced_evidence_ids[], token_budget, estimated_tokens, prompt_version` | 每轮组装与裁剪完成。来源块记录 `kind、source_id、version、included、reason` |
| `decision` | `origin, decision_kind, rule_id?, candidates[], excluded[], selected[], visible_reason?, fallback_code?, goal_ids[]` | 路由、模型工具选择、程序预取、策略拒绝和兜底分别追加。`origin = model / rule / planner / prefetch / fallback` |
| `model.input` | `component, model_name, model_version?, provider, parameters, system_prompt, messages[], tools[], tool_choice?, context_ref?, prompt_hash, tool_schema_hash` | 最后一次请求覆盖完成、调用前。消息保留顺序、角色、公开内容、消息 ID 及工具关联。工具记录实际顺序、名称、描述和有效 Schema |
| `model.output` | `response_id?, public_content, tool_calls[], invalid_tool_calls[], usage?, finish_reason?, ttft_us?, parsed?` | handler 返回后、任何解析或文本改写前。结构化返回区分原始公开消息与 parsed，无法获取原始消息就标明限制 |
| `tool.begin / tool.validated` | `name, origin, tool_call_id?, task_id?, model_call_id?, proposed_args, schema_version, validation, executed?, validation_errors?, validated_args?, field_sources[]` | 工具入口与参数校验前后。`field_sources` 每项含路径、来源与来源引用，来源包括模型、默认值、规则、可信身份和前一步结果 |
| `gateway.request / cache.lookup` | `endpoint, provider, bound_args, changed_paths[], auth_result, cache_layer, hit, evidence_id?, stale_reason?` | 网关参数绑定完成、缓存实际判定后。命中记录来源，未发网络请求不创建 http 段 |
| `http.request / http.response` | `method, route_template, request_payload?, status_code?, business_status?, response_capture?, media_type?, bytes_read?, read_complete, attempt, rejection_code?` | 每次进入业务传输层及响应消费结束时记录元数据。正文通过领域授权后由 `evidence.accepted` 关联，无法授权的路径不保留候选正文 |
| `evidence.accepted / transform` | `backend_call_ids[], evidence_id?, source_version?, payload?, stage, input_refs[], output?, rule_ids[], changed_paths[], facts[]` | 授权业务响应、解析投影、压缩、工具回执等每个有损变化前后。保留事实值、单位、状态与源路径 |
| `report.stage` | `report_id, stage, result, reason?, analysis_evidence_id?, generation_evidence_id?, artifact_ref?, backend_call_ids[], frame_seq?` | 每个报告每个阶段独立记录，失败短路也给下游阶段留下跳过原因 |
| `answer.version` | `stage, input_refs[], rule_ids[], text?, structured?, goal_id?, revision?, replaces?, event_ids[], projection_kind` | 原文、提取、场景处理、后处理、内部事件、协议投影和历史摘要分别取值。`projection_kind = observed / derived` |
| `transport.frame / transport.closed` | `ingress_id, frame_seq?, frame_kind?, event_ids[], action_ids[], artifact_refs[], payload?, send_state, closed_reason?, bytes?` | 记录真实帧的候选、发送结果和连接终结。携带多个动作时逐个关联，不能把服务端发送视为客户端确认 |
| `history.commit / context.save / run.terminal` | `thread_id, turn_id, history_state, context_state, completed_event_id, outcome, goal_statuses, task_statuses, error_code?, terminal_digest, archive_source` | 历史提交、短期上下文写入和运行完成分别采集。`run.terminal` 只认已提交或回读确认的完成事件 |
| `trace.gap / trace.recovery` | `stage, missing_seq_ranges[], reason, affected_questions[], observed_at_utc, prior_clock_id?` | 队列积压、崩溃、超限、提交不确定、引用缺失等显式留痕 |

数据复用时用引用指向前一条已清洗的等值记录。若重复裁剪、重新排序、单位换算或覆写了字段，另记转换。未出现的事件与合法的空数组、空字符串或数值 0 要能区分。

**敏感内容的处理顺序**　先识别受限来源，再生成允许归档的字段副本，最后计算摘要。动态记忆按块在副本中替换，实际模型调用使用原始请求。结构化参数、转为字符串的嵌套 JSON、上下文回显和答复复用同一规则。无法可靠隔离受限内容时，整段降为 `metadata_only` 并记录原因。`prompt_hash`、版本差异和导出仅基于清洗后的内容。

<a id="trace-hooks"></a>

## 6. M1 采集时机与具体埋点

下表链接指向本次核对的工作区源码。函数名是定位依据，行号用于本次评审。每个埋点只观察原有调用，不重复请求模型、工具和业务服务。`→` 左右表示同一操作的前后边界。

### 6.1 请求、授权、运行绑定与工作流

| 代码位置 | 采集时机和内容 | 问题 |
|---|---|---|
| [app.create_app](../../../src/meta_agent/app.py#L18)、[routes.start_chat](../../../src/meta_agent/api/routes.py#L156) | 新增纯 ASGI 包装，仅为首次聊天请求建立临时计时和响应观察器。路由在 scope_for 前读取本次接入协议、请求模式和已确定的格式开关，放入请求级对象。复用原请求解析，禁止二次消费 body | Q1、Q6、Q8 |
| [scope_for](../../../src/meta_agent/api/routes.py#L42)、[身份核实](../../../src/meta_agent/api/routes.py#L71)、[资源核验](../../../src/meta_agent/orchestration/resources.py#L124) | 分开计身份解析和授权请求耗时。此时没有 run_id，只保留不含身份凭据的计时摘要。鉴权失败释放临时对象；受理前的网络尝试与业务 HTTP 分开计 | Q1、Q8 |
| [ApplicationRequest](../../../src/meta_agent/application/service.py#L56)、[ApplicationService.start](../../../src/meta_agent/application/service.py#L126)、[会话选择](../../../src/meta_agent/application/service.py#L182) | 请求对象目前只有 protocol，拟增加 response_mode、response_format 与内部观察器。量取请求锁等待、幂等检查及选会话时间。重复请求沿用旧结果并退出采集；新建记录后以实际选定的 scope、thread_id、branch 建立关联 | Q1、Q2、Q8 |
| [保存与受理](../../../src/meta_agent/application/service.py#L200)、[RunContext](../../../src/meta_agent/application/context.py#L31) | 在保存新 run 时带上非公开采集版本和必要关联键。accepted 成功后交接 run.accepted，并在创建运行协程前挂接 trace。让请求 transport、ctx 与 emitter 共享同一运行 ID | 全部 |
| [ApplicationService._run](../../../src/meta_agent/application/service.py#L293)、[ChatSessions.load_context](../../../src/meta_agent/application/chat_sessions.py#L553) | 拆开原复合 async with 的计时点，保持请求槽→会话锁的顺序。记录历史进度、PG 末轮标记是否相同及冷启动原因。此处仅证明读取，不能证明模型已看到 | Q1、Q8 |
| [_dispatch](../../../src/meta_agent/application/service.py#L392)、[默认 Flow.execute](../../../src/meta_agent/flows/default/__init__.py#L32)、[问诊分类](../../../src/meta_agent/flows/consultation_room/__init__.py#L48) | 记录角色允许的流程、实际 branch、Agent / 图 / 计划执行、拒绝及回退。图调用只记 orchestration 段；内层每次真实模型调用分别计数 | Q2、Q8 |

### 6.2 模型、上下文与决策

| 代码位置 | 在哪一个值发生变化之前或之后采集 |
|---|---|
| [SingleAgentRuntime._run](../../../src/meta_agent/agent/runtime.py#L295)、[fresh_history](../../../src/meta_agent/agent/context.py#L122)、[bounded_history](../../../src/meta_agent/agent/context.py#L112) | 按历史组记录进入、因预算丢弃、证据过期被替换的消息位置。在追加本轮 HumanMessage **之前**记录历史长度；在组装后标记当前提问。程序自动获取患者档案记 prefetch |
| [角色上下文](../../../src/meta_agent/agent/role_context.py#L14)、[记忆拼接](../../../src/meta_agent/memory/service.py#L125)、[可选工具](../../../src/meta_agent/agent/tools.py#L197) | 生成 prompt 时标出来源块，受限块在采集副本中就地替换为来源、版本和使用状态。记录知识工具动态描述、参数 Schema、角色过滤和接入方禁用原因 |
| [RoleContextMiddleware.awrap_model_call](../../../src/meta_agent/agent/runtime.py#L68)、[预算和实际请求](../../../src/meta_agent/agent/runtime.py#L163) | 原模型请求经过场景、路由引导、记忆可用性及预算处理。把 `request.override(...)` 的结果赋给局部变量，交给同一个 handler 前立即取 Q1 快照。预算失败记录拒绝原因和估算值，不记已调用模型 |
| [handler 返回](../../../src/meta_agent/agent/runtime.py#L171)、[最终消息提取](../../../src/meta_agent/agent/runtime.py#L312) | 对 response.result 中每条 AIMessage 逐次存公开内容、有序 tool_calls、无效调用、usage 和失败状态。区分“模型请求了工具”和“程序实际执行了工具”。在列表内容提取与 model_text 前保存原始公开内容，避免后续异常丢失早期调用 |
| [程序兜底](../../../src/meta_agent/agent/runtime.py#L385)、[患者资料补充](../../../src/meta_agent/application/service.py#L406) | 记录具体命中规则、触发前置条件及自动调用，使用 `origin=fallback / prefetch`。没有相应的模型 tool_call_id 时留空 |
| [ApplicationService.plan](../../../src/meta_agent/application/service.py#L458)、[StructuredIntentPlanner.parse](../../../src/meta_agent/planning/parser.py#L449)、[模型调用](../../../src/meta_agent/planning/parser.py#L492) | 记录 operator 规则、计划模型候选、历史裁剪、每次实际调用的消息及结果、解析错误、修复提示和确定性回退。编译后存任务 ID、能力、参数绑定和依赖边。规则直接得出计划时不创建虚构的模型记录 |
| [ResponseComposer.answer_goal](../../../src/meta_agent/application/composer.py#L123)、[事实选择](../../../src/meta_agent/application/composer.py#L185) | 记录允许选择的 fact_id 集合、实际输入、原始公开返回、解析后的选择和模板回退。模型仅返回事实 ID 时，后续模板文本标为程序生成 |
| [运行时装配](../../../src/meta_agent/infrastructure/container.py#L161)、[模型配置](../../../src/meta_agent/llm/models.py#L23) | 记录被实际注入的模型与可获取的参数、重试配置、组件版本。无法观测 SDK 内部尝试时只统计外部调用，禁止据 max_retries 推算请求数。未装配的历史实现不计入覆盖率 |

**边界。** `model.input` 代表 MetaAgent 在模型适配层提交的有序消息和工具契约。供应商内部追加的模板、不可见推理及内部重试没有可核验证据时留空。仅保留本来就向应用公开的决策字段，不采集隐藏思维过程，不增加事后追问模型的调用。

**问诊分支九处直接调用。** 这些调用绕过 Agent 中间件，统一接入拟新增的 `invoke_traced_model`。包装器透传原 prompt、config、超时及取消语义，先记模型原始公开返回，再在各业务解析点取结果。特别是 [_extract_content](../../../src/meta_agent/flows/consultation_room/medical_record.py#L350) 内已做文本转换。

| component | 当前源码 | 必须关联的后续决定 |
|---|---|---|
| consultation.classify | [Flow.execute](../../../src/meta_agent/flows/consultation_room/__init__.py#L48) | 分类值、允许类别、非法值回退和 [route 选择的处理器](../../../src/meta_agent/flows/consultation_room/subtasks.py#L294) |
| consultation.record | [run_medical_record](../../../src/meta_agent/flows/consultation_room/medical_record.py#L622) | 模板版本、结构化提取结果、实际返回的草稿类型 |
| consultation.invite | [run_invite_doctor](../../../src/meta_agent/flows/consultation_room/invite_doctor.py#L250) | 允许的候选集合引用、所选候选、复核结果 |
| consultation.order | [run_medical_order](../../../src/meta_agent/flows/consultation_room/medical_order.py#L138) | 解析、校验、生成草稿或回退 |
| prescription.disease / recommend / intent | [疾病提取](../../../src/meta_agent/flows/consultation_room/prescription.py#L844)、[推荐](../../../src/meta_agent/flows/consultation_room/prescription.py#L952)、[意图](../../../src/meta_agent/flows/consultation_room/prescription.py#L1011) | 三个独立调用点，按实际执行顺序关联，不假设每次都调用三处 |
| scale.recommend / intent | [推荐](../../../src/meta_agent/flows/consultation_room/scale_assessment.py#L578)、[意图](../../../src/meta_agent/flows/consultation_room/scale_assessment.py#L619) | 意图、候选复核、推荐结果和未执行原因 |

[基础问答子 Agent](../../../src/meta_agent/flows/consultation_room/subtasks.py#L64) 调用 execute_sub，沿用中间件。外层只建子流程段，禁止重复计数。问诊输出的草稿、建议和确认消息不代表业务已提交。

### 6.3 从工具提议到模型实际可见结果

| 顺序 | M1 埋点 | 采集值及关联 |
|---|---|---|
| 1 | [awrap_tool_call](../../../src/meta_agent/agent/runtime.py#L48) | 用本轮 AIMessage 中的 tool_calls 作为原始提议，保留 tool_call_id。外层记录拒绝、校验失败和最终 ToolMessage。记忆工具在 [wrap_tool_call](../../../src/meta_agent/memory/service.py#L159)、[wrap_health_call](../../../src/meta_agent/memory/service.py#L195) 与 [tool_result](../../../src/meta_agent/memory/service.py#L106) 采集安全摘要，只记操作、状态、条目 ID 和版本 |
| 2 | [build_tools.invoke](../../../src/meta_agent/agent/tools.py#L230)、[invoke_tool](../../../src/meta_agent/agent/tools.py#L400) | 在结构校验后的 kwargs 和分配 tid 时分别冻结参数。工具校验失败可能进不了 invoke_tool，外层据结果标记 validation=failed、executed=false。程序直接调用从 invoke_tool 开段，同一个 ID 不开两次 |
| 3 | [权限校验与适配](../../../src/meta_agent/agent/tools.py#L408)、[替换 TaskResult](../../../src/meta_agent/agent/tools.py#L423) | 记录 allowed、require_for_run 和适配器选择。用独立不可变副本保存参数，防止 result 被 adapted 覆盖。原始错误只采安全错误码与字段路径 |
| 4 | [调度器](../../../src/meta_agent/execution/scheduler.py#L299)、[尝试与退避](../../../src/meta_agent/execution/scheduler.py#L378)、[DomainDispatcher.execute](../../../src/meta_agent/execution/dispatcher.py#L37) | 计划模式按 task_id 建工具段。记录编译参数、绑定结果、Schema 校验前后、依赖阻断和跳过。每次实际 dispatch 和退避单独计时。内层 [IReGo 重试](../../../src/meta_agent/domains/irego.py#L49) 另记尝试层级 |
| 5 | [RunContext.call](../../../src/meta_agent/application/context.py#L81)、[MedicalToolGateway.execute](../../../src/meta_agent/medical_tools/gateway.py#L51)、[AIWebApiAdapter.execute](../../../src/meta_agent/medical_tools/adapters/ai_webapi.py#L21) | 依次记录调用方参数、提供方和机构范围修正、可信患者字段补充后的安全业务参数、发送前映射。身份绑定只记来源与是否匹配，禁止泄露令牌或未授权标识 |
| 6 | [_read](../../../src/meta_agent/agent/tools.py#L275)、[校验与证据](../../../src/meta_agent/agent/tools.py#L317)、[Repository.save_evidence](../../../src/meta_agent/infrastructure/repository.py#L147) | 缓存指针和有效证据分别判断。校验工具名、契约版本、目标记录后附加授权响应和证据，保留 source_version 与来源请求 ID。缓存命中指向原证据，当前 HTTP 次数为 0 |
| 7 | [领域解析](../../../src/meta_agent/domains/rehab.py#L66)、[FactBuilder.add](../../../src/meta_agent/domains/facts.py#L75)、[工具结果整理](../../../src/meta_agent/agent/tools.py#L426) | 存解析结果和事实的源 JSON Pointer、值、单位、值状态与记录范围。无 FactBuilder 的 Agent 直读路径使用证据 ID 和源路径，不伪造 fact_id |
| 8 | [compact_result 调用](../../../src/meta_agent/agent/tools.py#L548)、[裁剪实现](../../../src/meta_agent/agent/context.py#L46)、[工具包装](../../../src/meta_agent/agent/tools.py#L230) | 分别记录压缩前业务结果、裁剪后结构和序列化工具消息。删除字段、文本裁剪、列表截断和仅留摘要均留原因。该步生成工具回执，模型可见性仍待下一步确认 |
| 9 | [下一次模型请求](../../../src/meta_agent/agent/runtime.py#L168)、[collect_agent_results](../../../src/meta_agent/agent/results.py#L14) | 根据实际输入中的 ToolMessage 和 tool_call_id 确认哪些值进入哪一轮模型。后处理另从证据取 raw，两条数据路径独立记录。没有下一次模型调用时填 not_consumed |

**Q3、Q5 的复盘单位是字段。** 一个字段至少能回溯到 `{source_ref, source_path, transform, target_ref, target_path, value_status, unit, observed_at, record_scope}`。字段来源区分 `model / schema_default / rule / trusted_scope / prior_result`。处于裁剪或权限省略范围的值不出现在变换日志中。

例如对同一记录的合成步数做比较，后端为 8551、解析后为 8551、模型收到 8551、模型回答 8851，首个偏差在模型输出。如果解析后已是 8851，先查适配器。若压缩时删除了该字段，记录“模型输入没有该证据”。离线评估才提取回答陈述并标注 `supported / contradicted / insufficient_evidence / needs_review`，附上来源、版本和评估人或规则。涉及专业判断的结论不由数值比对自动裁定。

### 6.4 后端 I/O 与授权边界

建议在现有 httpx 客户端的 transport 外层统一记录一次实际发送和响应头，包装响应流的正常读取、异常及关闭，区分 `headers_received`、`bytes_read` 和 `read_complete`。不提前读流、不为归档重发请求、不复制图片。每次发出分配 backend_call_id，通过请求扩展或调用局部句柄交给当前适配器。多次请求的结果要显式关联，不能依赖“最近一个响应”。

| I/O 路径 | 实际位置和观察规则 |
|---|---|
| 共享业务客户端 | [AIWebApiClient 构造](../../../src/meta_agent/tools/ai_webapi.py#L109)，[post](../../../src/meta_agent/tools/ai_webapi.py#L135) 和 [directory](../../../src/meta_agent/tools/ai_webapi.py#L203)。记录流式读取、解析、错误类型和大小限制。dry_run 走模拟结果，标记模拟且不计真实 HTTP |
| 患者与机构 | [患者响应核验](../../../src/meta_agent/orchestration/identity.py#L161)、[机构范围投影](../../../src/meta_agent/medical_tools/adapters/ai_webapi.py#L52)。只有校验通过的结果可关联正文。范围裁剪时只留过滤后投影，登录、越权和无效封套留安全元数据 |
| 场景与医生 | [场景 _post 与 fetch_points](../../../src/meta_agent/medical_tools/adapters/platform/scene.py#L148) 在单次请求内层记录版本查询及后续各类别，即使异常被上层容忍。[医生登录](../../../src/meta_agent/medical_tools/adapters/platform/doctors.py#L101)、[令牌缓存](../../../src/meta_agent/medical_tools/adapters/platform/doctors.py#L124)、[名单请求](../../../src/meta_agent/medical_tools/adapters/platform/doctors.py#L211) 和 [名单证据缓存](../../../src/meta_agent/domains/doctors.py#L67) 分开。过期证据走网络时不算名单命中 |
| 问诊 | [ConsultationClient._request](../../../src/meta_agent/flows/consultation_room/client.py#L31)、[fetch_details](../../../src/meta_agent/flows/consultation_room/client.py#L62)。逐次记录登录、查询、去重后每次明细请求。登录仅记元数据，明细校验成功后仅纳入允许集合 |
| 远程知识与组合服务 | [通用检索客户端](../../../src/meta_agent/integrations/knowledge.py#L167)、[知识领域](../../../src/meta_agent/domains/remote_knowledge.py#L65)、[组合服务](../../../src/meta_agent/domains/portfolio.py#L111)。在领域过滤、属主及来源校验后关联授权结果，不能仅包装共享客户端 |
| MaxKB | [独立客户端](../../../src/meta_agent/integrations/maxkb_native.py#L171)、[并行召回与发布复核](../../../src/meta_agent/integrations/maxkb_native.py#L224)。记录各并行任务、失败或取消、复核请求、拒绝数量。未通过发布复核的候选不留正文 |
| 记忆报告回源 | [独立客户端](../../../src/meta_agent/infrastructure/container.py#L146) 和 [PlatformReportReader.read](../../../src/meta_agent/memory/reports.py#L100)。仅保留受控引用元数据、版本、授权及使用结果。与本轮新报告的生成调用分开 |
| 排除项 | [空间后台刷新](../../../src/meta_agent/domains/space_context.py#L37)、健康探针、归档写入器的自身 I/O 不归入患者业务调用。AI_WebApi 内部 SQL、内部下游重试无可观察证据时不推算 |

HTTP 层只发布安全元数据。应用层复用原业务已经读取的 JSON，在授权、契约和记录归属核实后通过 `attach_validated_payload(backend_call_id, ...)` 关联可保留的正文。原始响应只存在于原业务读取范围内。存储“业务返回原文”指获准保留的业务 JSON，字节级原始报文、密钥、登录响应和未授权数据不进入归档。

### 6.5 报告状态与证据链

每个 `report_id` 按阶段记录 `ok / failed / partial / skipped / unknown` 和具体原因。执行失败只标记受到影响的阶段。已存在的报告引用、重新探测和新生成报告分别标记来源。

| 阶段 | 采集位置及成功条件 |
|---|---|
| analysis | [_read_report](../../../src/meta_agent/agent/tools.py#L375) 的第一个 _read。记录实际选择的分析端点、selector、detail_level 等程序补充参数、授权分析证据和 source_snapshot 是否有效。分析不可用时生成阶段 skipped |
| generation | [生成请求](../../../src/meta_agent/agent/tools.py#L397) 记录 expected_source_snapshot 的来源与相等性、生成业务状态、生成证据。分析和生成分别关联两份证据，不从最后一个 TaskResult 倒推；HTTP 200 仍需核验业务状态 |
| artifact | [制品提取与过期判断](../../../src/meta_agent/agent/tools.py#L480)。记录引用、类型、过期或无效原因。仅保存去签名引用。若后端未提供独立生成结论，区分“已返回可用制品”和“内部生成流程未知” |
| availability | [artifact_available](../../../src/meta_agent/tools/ai_webapi.py#L265)。先记录地址策略结果，未通过时零请求。发 HEAD，仅 405 时关联 Range GET，范围为 bytes=0-0。成功状态及 image 类型才能证明探测时可访问；保留每次探测的失败原因 |
| projection | [artifact_ready](../../../src/meta_agent/agent/tools.py#L495) 和 [报告投影](../../../src/meta_agent/flows/default/post_process.py#L133)。制品登记、选入实际答复、进入输出帧分别记录，允许部分报告在旧格式下被省略 |
| server_send / client_ack | 对应 artifact_ref 出现在已确认发送的帧后标 server_send=ok。传输失败记录原因。没有客户端证据时 client_ack=unknown |
| 其他生成路径 | [IReGo._finish](../../../src/meta_agent/domains/irego.py#L196)、[量表报告](../../../src/meta_agent/domains/assessment.py#L305)、[康复报告](../../../src/meta_agent/domains/rehab.py#L308)、[医院报告](../../../src/meta_agent/domains/hospital.py#L225) 复用相同阶段，不重复计量外层工具。支持分析可用而报告失败的 partial |

### 6.6 从模型原文到实际响应

| 阶段 | 代码埋点与内容 |
|---|---|
| 原始答复、提取与改写 | [最终 AIMessage](../../../src/meta_agent/agent/runtime.py#L312) 记录公开 content 原形、列表中的 text 提取值、[model_text](../../../src/meta_agent/agent/runtime.py#L328) 前后差异、场景补救和可选 answer_post_processor。保留输入版本引用与变更规则 |
| 默认流程 | [Flow.execute](../../../src/meta_agent/flows/default/__init__.py#L37) 以 emit_answer=False 运行，后续才生成真实业务消息。对 safe_text、[post_process](../../../src/meta_agent/flows/default/post_process.py#L74) 的历史页、报告固定话术、表格覆盖、旧标签与 AnswerView 分别标规则 |
| 问诊与计划 | [问诊临床投影](../../../src/meta_agent/flows/consultation_room/subtasks.py#L88) 标明草稿或固定回复。[composer.emit_answer](../../../src/meta_agent/application/composer.py#L217) 保留 goal_id、revision、replaces、去重和定稿取舍 |
| 内部事件与存储 | [EventEmitter.emit](../../../src/meta_agent/events/stream.py#L107) 记录 event_id、seq、task_id、goal_id、视图引用和可安全保留的 payload。[定稿选择](../../../src/meta_agent/adapters/chat_content.py#L239)、[事件投影](../../../src/meta_agent/adapters/chat_content.py#L259)、[定稿投影](../../../src/meta_agent/adapters/chat_content.py#L289)、[历史摘要](../../../src/meta_agent/adapters/chat_content.py#L340) 分别标记。历史摘要可能已经裁剪 |
| 原生接口 | [阻塞和重复请求](../../../src/meta_agent/api/routes.py#L200) 取最终 JSONResponse，[流式发送](../../../src/meta_agent/api/routes.py#L318) 在过滤不可交付内容和 NativeEventAdapter 编码后取实际候选帧。快照接口不作为新模型回答 |
| 兼容接口阻塞 | [本地回复组装](../../../src/meta_agent/api/routes.py#L228) 经 [message](../../../src/meta_agent/events/dify.py#L62) 后，旧格式还会加指令。取最终 body，不能直接以适配器中间结果作为发送内容 |
| 兼容接口增量 SSE | [stream_dify](../../../src/meta_agent/api/routes.py#L265) 配合 [本地 encode](../../../src/meta_agent/adapters/dify.py#L299)。事件可能零帧或多帧，制品可能延迟合并。记录每个实际编码帧的事件集合、动作 ID 和制品引用。不按 queue.get 次数计帧 |
| 兼容接口定稿 SSE | [队列耗尽后迭代](../../../src/meta_agent/api/routes.py#L297) 调 [iter_frames](../../../src/meta_agent/events/dify.py#L105)。保留实际采纳的版本与最后元数据。没有 SSE 请求时不生成伪发送记录 |
| 真实交付 | [应用入口](../../../src/meta_agent/app.py#L18) 拟包裹 ASGI send。适配器将有序、安全投影放到请求级临时缓冲，send 成功返回后才记 sent。一个 body 可含多个事件，按帧边界关联。异常、取消、未发送的候选明确标记；无法配对时标 unknown |

实际协议输出使用 `projection_kind=observed`。需要对照另一种格式时，用同一份获准的业务事件、AnswerView 与当时的格式规则离线纯投影，记录 `derived` 和版本。不能回查已过期证据、生成新的授权链接、触发工具或将对照内容计作已发送。仅有内部事件时不能声称已获得患者界面截图或渲染结果。

<a id="trace-lifecycle"></a>

## 7. 计时、并发与封存

### 7.1 时间口径

使用入口进程的 monotonic_ns 计算差值，正文保存整数微秒，主表汇总为毫秒。UTC 用于跨运行检索。标准时间轴以首次聊天 HTTP 请求进入 MetaAgent 的时刻为零，内部无 HTTP 的 execute 从 start 算起，注明 `clock_origin=application`。[现有 elapsed_ms](../../../src/meta_agent/application/service.py#L671) 从 start 开始且在提交终态前结束，保留原值，不能直接当作端到端时间。

| 指标 | 观测区间与源码 |
|---|---|
| auth、request_lock_wait、session_select | 应用入口至 scope_for 返回、[请求锁](../../../src/meta_agent/application/service.py#L170) 申请至取得、会话选择前后分别计时。不能把已发生的授权耗时算进请求排队 |
| request_queue、conversation_lock_wait | [_run](../../../src/meta_agent/application/service.py#L298) 请求信号量和会话锁各自申请前 → 获取后。取消或等待超时保留已等待区间 |
| tool_queue、tool_execute | [tool_slot](../../../src/meta_agent/application/context.py#L98) 与 [PriorityLimiter.hold](../../../src/meta_agent/infrastructure/limiter.py#L21) 标记等待和持有的分界。只有实际经过限流器的路径记录此值 |
| model、http、retry_wait | 实际模型 handler 前 → 返回或异常。TTFT 仅有真实首 token 回调才填。HTTP 分发送到响应头、流消费、业务解析。[重试退避](../../../src/meta_agent/execution/scheduler.py#L418) 单独计时 |
| db_pool_wait、history_tx、history_commit | [连接池](../../../src/meta_agent/infrastructure/chat_history.py#L465) 申请 → 取到连接，[事务](../../../src/meta_agent/infrastructure/chat_history.py#L478) 开始 → 提交确认，[主行锁查询](../../../src/meta_agent/infrastructure/chat_history.py#L627) 单独测量。SQL 总耗时包含网络和执行，不能直接断言全是锁等待 |
| context_save、terminal_commit | [save_turn](../../../src/meta_agent/application/chat_sessions.py#L600) 的追加、进度核验和 PG Context 保存分开。[commit_completion](../../../src/meta_agent/infrastructure/repository.py#L381) 标记首次提交、回读确认、重试及最终结果 |
| first_frame、first_business、first_text | 首个已发送的非心跳应用帧、首个业务文本或制品或动作、首个可读回答文本。排除 ping 和纯控制元数据。阻塞模式从唯一响应体取对应时间 |
| run_elapsed、transport_elapsed、archive_lag | 从零点到完成事件提交确认、从零点到最后一段 body 发送完成或断线、从完成确认到后台成功封存。三者分开统计，离线写入不并入用户等待的关键路径 |

**最长环节算法。** 每个段先算 `end - start`。父段独占时间等于自身耗时减去裁入父区间的直接子段时间并集。对 [调度器并发创建](../../../src/meta_agent/execution/scheduler.py#L741) 和 [等待结果](../../../src/meta_agent/execution/scheduler.py#L798) 记录 fork、join、依赖及实际解除等待的分支。针对首个业务响应和最终传输关闭分别沿因果边倒推，串行步骤累加，并行汇合只纳入实际阻塞的分支，等待和被等待操作不双计。依赖不完整时只报告已测最长段及缺口。

例如 A 请求在 100–500 ms，B 请求在 150–750 ms，必须等待两者的父段在 100–800 ms。两个请求耗时分别为 400 和 600 ms，重叠后覆盖 650 ms，父段独占 50 ms。最后解除等待的是 B，合计 1,000 ms 会高估真实等待。

### 7.2 建议新增模块和运行时接口

| 拟新增组件 | 责任与限制 |
|---|---|
| `archive/trace.py` | 每轮一个 RunTrace，保留计时器、单调序号、引用表和缺口统计。子任务继承父段标识，进入子操作后独立设置 ContextVar，finally 恢复。跨线程显式传递，不使用共享的“当前工具”字段 |
| `archive/contracts.py`、`archive/scrub.py` | 版本化事件和来源策略。只构造允许字段的不可变副本。对模型和工具的公开内容、嵌套 JSON、异常及输出帧使用同一预处理器。日志只记录安全 ID、类型和数量 |
| `archive/model.py`、`archive/http.py` | 统一模型直调包装和业务 HTTP 传输观察。中间件、程序直调、计划任务分别设置来源；同一段只由一层计数 |
| `archive/transport.py` | ASGI 观察器和协议适配器共享请求级帧映射。记录实际传输完成、异常、取消，不能改变分帧、重排事件或新增心跳 |
| `archive/store.py`、`archive/writer.py` | MySQL 三表幂等写入、按字节控制积压、分块摘要、缺块核验和交付对账。与在线历史连接池分开 |
| `archive/export.py` | 按受控清单重组数据，校验引用、哈希和完整性。默认按授权导出概要，需要授权后才导出全量。离线评分结果随数据集单独保存，禁止覆盖原始证据 |

建议运行时调用方式如下。`capture` 的 input / output 为包装器参数，按调用类型映射到第 5.4 节的具体事件，例如 `model.input / model.output`。示例中的 trace 为内部对象，关闭开关时使用空实现。采集内部错误只记缺口，业务错误和取消按原路径继续传播。

```python
async def traced_call(trace, kind, name, invoke, input_projection, output_projection):
    # start / capture / end 在内部隔离采集故障，投影只对允许留存的内容求值
    span = trace.start(kind, name, parent=current_span.get())
    token = current_span.set(span.id)
    try:
        span.capture("input", input_projection)
        result = await invoke()                 # 业务调用始终只有一次
        span.capture("output", lambda: output_projection(result))
    except asyncio.CancelledError:
        span.end("cancelled")
        raise
    except TimeoutError:
        span.end("timeout")
        raise
    except Exception as exc:
        span.end("error", code=safe_error_code(exc))
        raise
    else:
        span.end("ok")
        return result
    finally:
        current_span.reset(token)
```

`capture` 在调用现场完成安全投影和冻结，写队列不保留可变请求对象、未授权响应、原始密钥或捕获原对象的闭包。并发任务分配序号后以无等待方式入队，编码、压缩和 MySQL 写入移到后台。原始数据对象修改后，先前版本保持不变。

### 7.3 终态、交付和正文何时可以封存

**三个时间点各有不同的作用。** M1 写成完成事件时冻结运行结果；首次请求发送完毕或确认中断时关闭传输；后台收齐该轮的末序号及分块校验结果后封存正文。两个前提可按任意顺序到达，终态确认后仍可追加实际输出帧。

```mermaid
flowchart LR
    A[受理并创建 open 清单] --> B[轨迹增量分块]
    B --> C[M1 确认 completed]
    B --> D[首次传输结束或中断]
    C --> E{两个条件均满足}
    D --> E
    E -->|仍待确认| F[等待回读或恢复]
    F --> E
    E -->|已齐| G[冻结末序号并核对分块]
    G -->|校验通过| H[complete]
    G -->|确认丢失| I[incomplete]
    G -->|内容冲突| J[conflict]
    F -->|恢复窗口结束仍无证据| I
```

| 时机 | 具体落点及动作 |
|---|---|
| 保存历史 | [_save_memory](../../../src/meta_agent/application/service.py#L644) 先取原始答案与 display，再取截断后的 HistoryTurn。[append 已确认](../../../src/meta_agent/application/chat_sessions.py#L603) 就记 committed。后续 progress 失败、Context 失败各自留痕，不能推翻已确认的历史提交 |
| 提交完成事件 | [EventEmitter.finalize_once](../../../src/meta_agent/events/stream.py#L58) 中 [仓储返回 saved 后](../../../src/meta_agent/events/stream.py#L83) 引用 saved.completed，非阻塞交接快照，锁外执行。重复确认使用相同的事件 ID 与摘要去重。[unconfirmed](../../../src/meta_agent/events/stream.py#L96) 只记错误及待确认状态，不伪造终态 |
| 动作与传输 | [动作登记](../../../src/meta_agent/events/stream.py#L124) 记初始 unknown；[mark_dispatched](../../../src/meta_agent/events/stream.py#L161) 仅对实际发送的动作记 dispatched。[finish](../../../src/meta_agent/events/stream.py#L204) 只是队列结束符。正常结束取最后一次 body 发送确认，断开取 [disconnect_run](../../../src/meta_agent/api/routes.py#L189) 和 [disconnect](../../../src/meta_agent/events/stream.py#L214) 的最终动作状态。无客户端 ACK 的阻塞响应保留动作交付未知 |
| 无 HTTP 调用 | [ApplicationService.execute](../../../src/meta_agent/application/service.py#L230) 由内部调用者显式标注 transport=none，正常收尾后将传输记为 not_applicable。不能仅凭未收到任何帧判定无 HTTP |
| 进程中断与重试 | [启动恢复](../../../src/meta_agent/infrastructure/container.py#L232) 与 [重试恢复](../../../src/meta_agent/application/service.py#L238) 使用相同完成语义。恢复用安全关联键接续已写清单，按动作补记未闭合交付。原时钟下缺失的字段不补造，不重执行业务，不从 MySQL 档案反向更改 M1 |
| 关闭与重启 | [ServiceContainer.close](../../../src/meta_agent/infrastructure/container.py#L60) 先结束活动任务，再限时排空归档。重启时确认无活动写入者再接手未封存 run，已确认的最后一块之后才能续写。无法确认的序号区间标为缺失 |

正常封存条件为 `终态已确认 ∧ (首次传输已关闭 ∨ 不适用) ∧ 末序号已知 ∧ 分块连续且哈希一致 ∧ 无采集故障缺口`。因权限策略仅留元数据时，保留 `capture.state`，该问题可判为证据不足。因系统故障丢失轨迹时 `trace_complete=false`。封存后禁止改写正文，独立交付表允许迟到的动作状态，迁出前再次核验末序号。

**末序号如何确定**　运行与传输两侧各自交接最后一条记录后关闭写入句柄。写入器等两侧都关闭且已登记的子任务全部退出后，冻结 `last_seq`，刷完尾块，按 `1..last_seq` 校验事件连续、引用有效和段已闭合。用同一事务写入尾块与末序号，再按清单条件更新封存状态。重启后仅依据已确认的分块恢复，最后一行跨块且尾部丢失时保留原字节并标记缺口，不能将最后一个完整事件冒充末序号。

<a id="trace-checks"></a>

## 8. 按八个问题验收

### 8.1 合成示例 R1

**输入**　“请把上次 IReGo 训练的报告生成图片给我。”假设记录已由当前授权会话定位。下表是解压后按关联键整理的摘录，省略控制帧、原文载荷与重复字段。示例中没有额外预取、缓存或重试，时间为演示值。

| 相对毫秒 | 段或事件 | 可以查到的证据 |
|---|---|---|
| 0–100 | R1 / W1 | 身份与会话核验通过，进入默认 Agent。当前上下文关联 synthetic_session_01 |
| 100–1,800 | model L1 | 实际请求包含本轮提问、可用报告工具的描述与 Schema。原始公开输出含 call_01，提议使用已定位的记录 |
| 1,810–5,500 | tool T1 | selected_by=L1，工具名 generate_irego_single_session_report。校验通过，生成流程分配 report_id=P1 |
| 1,900–2,500 | http H1 | 分析请求补充 selector 和 detail_level，响应核对目标记录后形成证据 E1。取得有效来源快照 |
| 2,520–5,220 | http H2 | 生成请求绑定来自 E1 的 expected_source_snapshot，后端确认成功。证据 E2 返回制品引用 A1 |
| 5,240–5,300 | http H3 | HEAD 收到 405。仅此探测失败，不能据此判定报告生成失败 |
| 5,310–5,430 | http H4 | fallback_of=H3，Range GET 返回 206 和 image/png，探测通过。未复制图片二进制 |
| 5,500–6,300 | model L2 | 输入含 call_01 对应的工具回执。若回执只有报告引用，没有 E1 的具体训练指标，复盘不得声称模型看过分析全文 |
| 6,310–6,350 | answer.version | 原始文本“已为您完成本次训练报告。”经业务规则改成“单次训练报告已生成，请查看下方图片。”并绑定 A1 |
| 6,360–6,500 | history.commit / run.terminal | MySQL 历史确认，PG completed 的 outcome 为 succeeded。此时仅冻结运行结论 |
| 6,530–6,560 | transport.frame / transport.closed | 示例采用阻塞响应，服务端发送的响应含 A1，客户端接收未知。没有真实 action_id 时交付事件表为零行 |
| 6,600 | 归档清单 | 两次模型调用、一次逻辑工具、四次 HTTP、一个报告。最长独立调用为 H2，2,700 ms。运行用时 6,500 ms，响应结束 6,560 ms |

**检查工具选择的反例**　[工具描述](../../../src/meta_agent/agent/tools.py#L168)限定在用户要求图片且已有训练引用时使用此工具。[ReportArgs](../../../src/meta_agent/agent/schemas.py#L152) 只校验 `session_ref` 字符串。若用户说“只用文字概括上次训练，不要生成图片”，同一组参数仍能通过结构校验。此时 Q2 应指出选用报告工具与请求冲突，Q3 应记录结构校验通过，继续核对授权和目标记录。即使 Q7 生成成功，也不能将这轮标为正确选用工具。

**离线查询步骤。** 在获准的迁出包中按租户、空间、属主及 run_id 选取清单，核对块数与哈希，再按 seq 还原记录。先检查 trace_complete 和 missing_steps，按 span_id 建时间树，按 links、tool_call_id、evidence_id、artifact_ref 串起数据变化，最后按 action_id 和 source_seq 合并交付轨迹。完整轨迹也可能没有可回答某一问题的证据，例如没有客户端回执。不要从患者在线接口读取归档。

### 8.2 开发后的定向验收

| 编号 | 构造条件 | 验收断言 |
|---|---|---|
| Q1 | 历史裁剪、失效证据、动态记忆、第二轮工具回执 | 与替身模型实际收到的有序输入逐项对照。受限块只有元数据。溢出拒绝不计入模型调用 |
| Q2 | 模型主动选工具、程序预取、场景兜底、问诊分类回退 | 可辨认来源、实际候选及触发规则。无模型选择的路径没有虚构的 call ID 或理由 |
| Q3 | Schema 拒绝、默认值注入、机构重绑定、并行两个同名工具 | 根据调用 ID 复原四阶段参数，拒绝路径无下游请求，参数互不串写 |
| Q4 | 完整命中缓存、过期指针、读重试、登录、流中断、越权响应 | 独立传输计数与 http 段逐一相等。命中为零次业务 HTTP。未获授权正文、凭据和图片不入库 |
| Q5 | 在解析、压缩和模型输出三处分别引入合成数值偏差 | 能定位首次分歧并给出源路径、版本与单位。输入缺值时不判为模型理解错误 |
| Q6 | 原生、兼容协议分别走阻塞与流式，增加定稿替换、后处理覆盖、发送异常 | 逐帧对照实际发送器。派生对照版本不计实发，未发送不报成功，完成事件之后的帧没有遗漏 |
| Q7 | 分析失败、源快照缺失、生成失败、过期、HEAD 405 回退、发送后断线 | 各阶段证据独立，短路时没有多余请求。允许已生成、不可访问或交付未知并存 |
| Q8 | 受控时钟模拟排队、两个重叠 HTTP、一次退避和发送等待 | 对照开始与结束时间、独占耗时、首个业务帧、最长单步与关键路径。用第 7.1 节的并行样例校验去重 |

共用验收还需覆盖一次受理仅建一个 run、同键重试不增加模型或工具次数、完成提交回执丢失、跨重启时钟隔离、正文跨块重组、交付关闭晚于完成事件以及异常后按原 TTL 恢复。使用合成数据对正文、元数据、分块解压结果、日志、迁出包和派生对照版本检查敏感内容。以上均为待开发后的验收条件。

## 9. 20–30 并发的最小方案

| 项目 | 当前实现 | 本轮建议 |
|---|---|---|
| 请求并发 | [默认 20](../../../src/meta_agent/config.py#L136)。[请求信号量与会话锁](../../../src/meta_agent/application/service.py#L298)的等待计入默认 60 秒预算 | 30 个请求同时到达时，默认最多 20 个进入执行区，其余等待。确需 30 个不同会话同时执行时，使用现有 `META_AGENT__MAX_CONCURRENT_REQUESTS=30` 做对照。相同线程仍串行 |
| 工具与历史 | 工具并发默认 8，单轮工具预算 16，[历史连接池](../../../src/meta_agent/infrastructure/chat_history.py#L95)最大 8 | 先保持，避免同时扩大对模型、业务接口和数据库的压力 |
| 归档写入 | M1 无归档写入器 | 同库独立小连接池，初始 2 个写入协程、最多 4 个连接，按可用连接预算调整。大正文不进入历史事务，不占会话行锁。压缩放到受限后台线程 |
| 积压 | M1 无归档队列 | 按待写字节数限制积压，计算排队、正在写入及待重试块。保留独立的小型终态通知通道。运行中的原始对象另计。内存接近预算时优先排空，饱和且无法交接时显式记录缺块并告警 |

每次模型或工具调用结束就陆续刷块，避免等所有请求一起结束才集中提交。单轮不按 32 MB 截断。待写预算按“峰值期间累计交接字节减去同期已落库字节的最大差值，加上安全余量”确定，并核对容器扣除 M1 高峰后的可用内存。若设计目标是在写入短暂停顿时也能容纳 30 轮同批满载，仅以下工具原文就需约 960 MB，另计模型消息和副本。开发后若正常负载下出现缺块，视为容量验收失败，不能用降级掩盖。

**并发口径**　假设每轮 16 个工具，每个工具恰有一个 2 MB 响应，单轮工具原文为 32 MB。20 轮同批为 640 MB，30 轮同批为 960 MB。模型轮次、重复输入、重试、压缩率和耗时均未计入。该估算既不能代替每天实际写入量，也不能推导每秒吞吐或整机内存上限。

<a id="trace-export"></a>

## 10. 容量与手动迁出

先按十进制 MB、GB 估算。下表假定每天 1,000 轮，单轮大小为**整轮压缩后实际正文**。表中没有假定固定压缩率。32 MB 是压力场景取值，实际单轮可能更大。

| 平均存储量／轮 | 每天 | 14 天正常周期 | 28 天延误一次 |
|---:|---:|---:|---:|
| 1 MB | 1 GB | 14 GB | 28 GB |
| 5 MB | 5 GB | 70 GB | 140 GB |
| 10 MB | 10 GB | 140 GB | 280 GB |
| 32 MB | 32 GB | 448 GB | 896 GB |

每天 5,000 轮时将上表乘 5。上线后使用 `SUM(stored_bytes)` 计算有效载荷，并核对三张表及索引、binlog、备份、其他业务增长、导出临时空间与磁盘实际余量。按数据库所在卷分别核算，避免重复计入异地备份。

```text
日正文增长 GB = 日轮数 × 每轮平均存储 MB ÷ 1000
安全可用天数 = (当前可用 GB − 业务安全预留 GB − 迁出临时预留 GB) ÷ 保守日净增长 GB
```

暂按每 14 天同步一次。建议按可承受一次延期的 28 天核算空间，首周期观察每天的新增量。剩余安全天数低于 28 天时复核下一窗口，若不足以撑到下一次计划迁出则提前处理。若余量已触及业务安全预留，先暂停新增归档正文并告警，保持正常聊天。尚未取得目标卷余量、日轮数及真实压缩后大小，不能预先认定容量充足。

14 天指人工同步的频率。同步后若继续保留源库全部记录，空间仍会按累计天数增长。迁出后的长期保留期限、访问与销毁由离线档案管理规则另行确定。

### 人工迁出步骤

1. 固定 UTC 截止时间，选出截止前已封存、传输关闭、无待重试且已过在线重试窗口的记录。按已核验批次清单排除已同步且内容无变化的记录。每次纳入上期跳过、后来补齐的旧轮次，避免按创建日期切割造成遗漏。缺失无法恢复的轮次单列保留缺失原因，冲突和待写项继续留库。
2. 低峰从归档三表按清单分批导出到受控加密目录。随包保存批次号、格式版本、run_id、内容哈希、每个动作的交付事件末序号、行数、块数、字节数和包校验值。同一批失败后按清单续传，禁止覆盖已核验的不同版本。文件落到其他受控存储后再考虑清理源库。
3. 核验每轮块序和 SHA-256，核对主表、正文、交付事件总数，抽样解压并恢复一条完整对话。记录迁出时间、操作人和目标位置。
4. 人工确认后由维护账号按同一份清单小批清理。每批核对状态、版本、哈希及事件末序号，变化的轮次跳过。仅处理 M2 数据，禁止直接按日期范围批删，禁止清理 M1 历史、患者记忆和医疗证据。
5. 复核可用空间和后续增长。InnoDB 批量删除后表内空间可以复用，磁盘文件可能仍保持原有大小。若需向操作系统归还空间，另行评估维护窗口与临时空间，参考 [MySQL 表空间维护说明](https://dev.mysql.com/doc/refman/8.0/en/optimize-table.html)。

## 11. 实施顺序和开发后验收

| 顺序 | 交付 | 验收依据 |
|---|---|---|
| 1 · M1 终态基线核对 | 现有完成事件、统一收尾、按轮核验、中断提示 | 关闭 M2，确认同键重试在保存前返回 202，保存后正确复用，历史已提交但无完成事件时按确认规则恢复 |
| 2 · M2 归档基础 | MySQL 三表、分块写入、状态核对、交付追加、受控迁出 | 在归档关闭、MySQL 归档写入异常、终态写入前后强制中断以及 SSE 关闭前中断等场景下核对状态矩阵 |
| 3 · M2 完整采集 | 逐项接入第 6 节埋点，保留字段来源和版本 | 第 8 节 Q1–Q8 逐项验收。独立请求清单与 Trace 对账，跨患者和跨空间导出被拒，受限记忆与凭据不落库 |
| 4 · 患者访问控制 | 统一检查身份、用途、授权会话及当前入口 | 患者无法列历史、调工具、用报告链接或运行编号绕过限制。原会话续聊和授权范围内的请求恢复可用 |
| 5 · 业务验收 | 20 / 30 并发对照、手动迁出演练、一条报告查询的离线版本对比 | 记录首末帧延迟、错误率、内存、归档完整率和日增空间。覆盖跨周期迟到记录、重复同步、校验失败不清库及离线抽样恢复。离线评分禁止实际业务调用 |

上述开发验收覆盖合成请求和临时双库故障注入。20／30 并发、目标环境余量及实际迁出周期仍待部署后核实。发现归档影响主链路时关闭采集，保留已写内容和 M1 终态修正，待处理写入单独核对。
