# M2 实施与上线说明

M2 为受理成功的 MetaAgent 运行创建离线档案。新请求使用 `run_id` 关联在线运行、历史轮次和归档。重复请求、状态查询或历史回看不会重新采集，也不会重放业务。原生与兼容接口共用本地工作流，兼容协议只决定输入和输出格式。

[设计依据](plan_m2_mysql_revision.md) · [MySQL 三表](archive.sql) · [人工迁出及校验](archive_export.md) · [离线复盘](../../../src/meta_agent/archive/review.py)

## 上线顺序

1. 确认 M1 聊天历史和 PostgreSQL 运行记录已经可用。M2 沿用 `META_AGENT__CHAT_HISTORY_MYSQL_DSN` 指向的 MySQL 8.0 库，通常为 `project`。写入器独立使用最多 4 个连接，不占用聊天历史事务。无需独立 MySQL、平台回调或新增 HTTP 凭据。
2. 用迁移账号在同一库执行 [archive.sql](archive.sql)。仅新增 `agent_run_archive`、`agent_run_archive_part`、`agent_run_delivery_event`。也可以使用启用 M2 的 `python -m meta_agent.infrastructure.migrate` 联合初始化 PostgreSQL 和这三张表。服务启动不自动执行 DDL。应用账号需要对归档表具备读取、插入和更新权限。迁出使用单独的只读账号。
3. 配置以下开关并重启单实例。实际发布时填入构建标识，未填时使用服务版本。先用合成请求试跑，确认同键重试只生成一条清单，再扩大范围。

```dotenv
META_AGENT__CHAT_ARCHIVE_ENABLED=true
META_AGENT__CHAT_ARCHIVE_CODE_REVISION=<部署版本或提交号>
META_AGENT__CHAT_ARCHIVE_QUEUE_MB=128
META_AGENT__PATIENT_HISTORY_RESTRICTED=true
```

4. 用下列只读查询检查近一天的接收量、缺口及存储增长。`open` 包括在途运行。长期未封存、出现 `incomplete` 或 `conflict` 时核查写入错误、剩余空间、队列上限、原 PG 租约及保留时间。

```sql
SELECT archive_state, history_state, run_outcome, COUNT(*) AS runs,
       SUM(stored_bytes) AS payload_bytes, SUM(raw_bytes) AS jsonl_bytes,
       MAX(run_elapsed_ms) AS longest_run_ms,
       MAX(transport_elapsed_ms) AS longest_response_ms
FROM agent_run_archive
WHERE created_at >= UTC_TIMESTAMP(6) - INTERVAL 1 DAY
GROUP BY archive_state, history_state, run_outcome
ORDER BY runs DESC;
```

5. 每 14 天按[迁出说明](archive_export.md)手动同步，预留至少一次延期所需的空间。导出命令不会删除源数据。回滚时关闭 `CHAT_ARCHIVE_ENABLED` 并重启，保留归档表和 M1 数据。剩余未封存运行需在 PG 原保留窗口内完成对账。

## 行为和限制

- **患者访问**　`PATIENT_HISTORY_RESTRICTED` 默认开启，独立于归档开关。患者历史目录和详情的 GET、POST 均返回 403。患者看不到历史工具和报告附带的历史跳转，状态及取消响应只返回必要状态。同作用域同摘要的原请求恢复和当前轮续聊继续可用。关闭此限制将恢复 M1 旧的历史访问策略，只适合经批准的旧接入方。没有新增患者查询、导出、删除或单次授权回看接口。独立聊天页面和中台自身仍需执行各自的授权检查。
- **终态和交付**　只有 M1 确认的 `completed` 决定运行结果。历史已提交且 PG 未保存完成事件时沿用恢复中断语义。首次传输关闭与运行收尾都结束后才封存正文。`sent` 表示 ASGI 发送已返回，患者是否打开或看见内容需要独立的客户端回执。内部调用的传输状态为 `not_applicable`。
- **完整性**　运行中按调用和约 1 MiB 分块，后台压缩并校验。短暂错误按原键重试。重启和定期对账使用 PG 有效记录及 MySQL 未封存清单，缺块、未闭合的段、终态不确定或引用错误均不能伪装为完整恢复。冲突记录留库核验。字节上限约束待交接的 JSONL 数据，不代表进程内存上限，运行对象、序列化副本、压缩和驱动缓冲另计。队列饱和时优先保证聊天，可能产生缺口。故障持续超过 PG 保留窗口且从未写成清单时，无法保证还原该次受理。
- **数据范围**　使用来源过滤、字段投影和敏感值替换，记录允许保留的实际模型输入、公开输出、已授权业务 JSON 和服务端发帧。登录、未核验响应、患者动态记忆和报告回源页块只留可用的安全元数据。报告图像不复制。档案仍可能包含患者原话和医疗信息，数据库和迁出目录须按敏感数据管理。不能从模型未公开的推理或后端内部调用推断原因。Q3、Q5 的用户意图和专业判断由获授权人员结合证据核验。
- **耗时**　单调时钟记录段耗时、等待和真实发送。并行子段按区间并集计算独占时间。离线工具按可验证的计划依赖给出每次汇合的阻塞分支，共同完成、缺少依赖或顺序不明确时保留未知。调度器等待与其等待的工具不能重复加总。不会把 SDK 隐藏重试计成应用能看到的真实请求。
- **协议对照**　原始帧来自实际发送。另一种格式由离线工具使用本版本 M1 的只读定稿投影生成，标为 `derived`。使用与归档记录匹配的代码版本进行比对。派生结果不会执行临床动作、签发链接或重新请求业务数据。

## 源码入口

| 层 | 实现 |
|---|---|
| 受理、终态与历史 | [应用服务](../../../src/meta_agent/application/service.py)、[事件发送器](../../../src/meta_agent/events/stream.py)、[会话历史](../../../src/meta_agent/application/chat_sessions.py) |
| 采集与脱敏 | [Trace](../../../src/meta_agent/archive/trace.py)、[字段过滤](../../../src/meta_agent/archive/scrub.py)、[模型和工具](../../../src/meta_agent/archive/model.py)、[HTTP](../../../src/meta_agent/archive/http.py)、[报告](../../../src/meta_agent/archive/report.py)、[实际发送](../../../src/meta_agent/archive/transport.py) |
| 写入与恢复 | [后台写入](../../../src/meta_agent/archive/writer.py)、[MySQL 仓储](../../../src/meta_agent/archive/store.py)、[中断校验](../../../src/meta_agent/archive/recovery.py) |
| 验收 | [受理与交付](../../../tests/test_archive_runtime.py)、[模型](../../../tests/test_archive_model.py)、[业务 I/O](../../../tests/test_archive_backend.py)、[双库恢复](../../../tests/infrastructure/test_archive_dual_store.py)、[离线复盘](../../../tests/test_archive_review.py) |
