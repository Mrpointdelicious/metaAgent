# M2 运行归档与离线复盘

M2 面向内部排查。一次受理对应一个 `run_id`。同一幂等窗口内的重试复用原运行，不重复归档，也不重新调用模型、工具或生成报告。普通智能体、问诊室、AI 问诊、医嘱、处方、实时分析和纪要共用同一套归档。问诊仍然禁止使用患者长期记忆。

## 启用

默认关闭。兼容聊天入口采集 MetaAgent 实际返回的帧，不额外连接 Dify。生产部署沿用 M1 的 `META_AGENT__POSTGRES_DSN` 和单实例租约。配置 `META_AGENT__PERSISTENCE_BACKEND=postgres`，将下列环境变量同时提供给初始化命令和服务进程。开发时的 `memory` 模式随进程退出丢失数据。

```dotenv
META_AGENT__CHAT_ARCHIVE_ENABLED=true
META_AGENT__CHAT_ARCHIVE_QUEUE_MB=128
META_AGENT__CHAT_ARCHIVE_CODE_REVISION=<本次部署的 Git 提交号>
```

在已安装项目和 `postgres` 依赖的环境中执行 `python -m meta_agent.infrastructure.migrate`，再启动服务。脚本可重复执行。若已初始化 M1，也可由数据库管理员单独在事务中执行 [M2 DDL](../src/meta_agent/archive/schema.sql)。未开启患者偏好时不会创建偏好表。没有旧数据库迁入步骤。

| 新表 | 内容 | 唯一键 |
| --- | --- | --- |
| `archive.agent_run_archive` | 请求与线程归属、M1 终态、历史提交状态、传输状态、完整性、耗时和计数 | `run_id` |
| `archive.agent_run_archive_part` | 已脱敏的 JSONL 原文按字节切块，独立 gzip 压缩成 bytea，保留偏移、长度和 SHA-256 | `run_id, part_no` |
| `archive.agent_run_delivery_event` | 动作登记、服务端投递、断线和传输关闭，正文封存后可追加回执 | `run_id, action_id, source_seq` |

只在归档内部建立外键。运行账号需要 `archive` 的 USAGE、三表的 SELECT 和 INSERT、清单表的 UPDATE。为迁出提供独立只读账号，仅授予 USAGE 和三表 SELECT。服务未新增任何对外归档查询接口。归档含患者原话和经授权的医疗数据，按敏感数据管控。采集前剔除凭证、命令、动态偏好块、记忆工具内容和非公开推理。图片探测只留元数据。

## 八个问题如何复盘

完整批次的 `trace.jsonl` 按 `seq` 排序。用 `span_id`、`parent_span_id` 和关联引用连接一次模型调用、并行工具与后端请求。`capture.state` 和 `omitted_paths` 标识字段被省略或脱敏的情况。查看复盘结果的 `evidence_sequences.Q1` 至 `Q8`，即可定位原始事件。

| 问题 | 观察点 |
| --- | --- |
| Q1 收到哪些上下文 | `context.loaded` 核对短期快照版本，`context.built`、`model.input` 核对实际提示、裁剪后的消息和可用工具 |
| Q2 为什么选工具 | `decision`、`plan.compiled`、`model.output` 和 `tool.begin` 记录可观察的路由、规则、模型提议与补跑。缺少依据时保留未知 |
| Q3 参数是否正确 | 比较提议参数、`tool.validated`、`gateway.input`、`gateway.request` 和 `http.request`，追踪默认值和上一步的引用 |
| Q4 后端实际返回什么 | 用 `backend_call_id` 关联 `http.response` 与 `evidence.accepted`。区分真实请求、缓存和模拟结果。未经校验的错误正文不留档 |
| Q5 模型是否正确理解 | 对照证据、`transform`、工具回执、下一次模型输入和公开输出，由复核人判断 |
| Q6 原始回答和展示差异 | 对照 `model.output`、`answer.version`、M1 历史文本与 ASGI 实际发送的 `transport.frame`。离线重建的展示标为 `derived` |
| Q7 报告是否成功 | 按 `report_id` 看分析、生成、制品、可访问性、展示投影和服务端发送。未采集客户端确认时 `client_ack` 为 `unknown` |
| Q8 哪个环节最慢 | 查看 `timings.slowest_leaf`、首帧耗时、各步骤独占时间及调度依赖。排队和发送参与比较，重叠子任务按时间区间去重 |

## 故障与容量

在线状态只取已持久化的 `completed.payload.outcome`。若 M1 已保存回答但没有完成事件，M1 恢复为中断，M2 记录 `run_outcome=cancelled` 和 `history_state=committed`。归档不能反向改写 M1。传输成功仅能证明服务端已发送。

M2 使用独立连接池（至多 4 条连接）和两条按运行分配的有序队列。通常每 1 MiB 原文切块，模型、工具或结尾处可提前落块。队列上限按待写原文字节计算，进程总内存还包含业务数据和序列化开销。队列满时允许归档缺失，在线业务继续。启动及定期对账会检查 `open` 和仍有效的 M1 归档标记。若数据库一直不可用，且清单尚未写入、在线标记已过期，该次归档可能无法恢复。关闭开关并重启会暂停采集和对账。

- `complete` 表示轨迹已经封存，运行结果需另看 `run_outcome`。
- `incomplete` 保留已写入的字节和缺口原因。尾部可能停在一条 JSON 或一个多字节字符中间。
- `open` 等待写完或对账。`conflict` 表示键值或完整性冲突，保留现场供人工核查。两者均不参与迁出。

按天记录下列结果，结合 14 天增长量、延迟迁出、WAL 和备份预留空间。不要用队列上限推算磁盘容量。

```sql
SELECT archive_state, count(*) AS runs,
       min(created_at) AS oldest, sum(raw_bytes) AS raw_bytes,
       sum(stored_bytes) AS compressed_bytes
FROM archive.agent_run_archive GROUP BY archive_state;

SELECT relname, pg_total_relation_size(oid) AS total_bytes
FROM pg_class
WHERE relnamespace = 'archive'::regnamespace AND relkind = 'r';
```

## 每 14 天手动迁出

1. 选定 UTC 截止时间，使用已批准的运行清单。每项五个字段须与清单表完全一致。无空间时显式填写 `null`。只选截止前已封存、已过运行重试窗口的记录。将完整与不完整记录分批。
2. 准备受控加密目录。ZIP 本身不加密。只读连接通过进程环境变量 `ARCHIVE_READ_DSN` 注入，迁出程序不加载项目的 `.env`。将 `META_AGENT__RUN_TTL_SECONDS` 设为实际运行窗口，默认 1800 秒。
3. 默认导出摘要和投递。完整正文另需清单内的 `allow_full=true` 及命令行 `--full`。妥善独立保存命令返回的批次 SHA-256。仅对已校验的完整批次执行自动复盘。

```json
{
  "batch_id": "approved-batch-01",
  "operator": "<经办人>",
  "purpose": "问答质量复核",
  "cutoff": "2026-12-16T00:00:00Z",
  "allow_full": true,
  "runs": [{
    "run_id": "<run_id>",
    "tenant_id": "<tenant_id>",
    "space_id": null,
    "owner_key": "<owner_key>",
    "thread_id": "<thread_id>"
  }]
}
```

```powershell
python -m meta_agent.archive.export create --manifest selection.json --dsn-env ARCHIVE_READ_DSN --output batch-01 --full
$digest = Read-Host '独立保存的批次 SHA-256'
$runId = Read-Host '清单中的 run_id'
python -m meta_agent.archive.export verify --output batch-01 --sha256 $digest
python -m meta_agent.archive.review --batch batch-01 --sha256 $digest --run-id $runId --output review-01.json
```

对照 `batch.json` 中的正文散列和 `action_highwater` 检查迟到投递。若有变化，使用新批次重新导出。迁出不自动删除任何源数据，14 天是人工迁出周期。
