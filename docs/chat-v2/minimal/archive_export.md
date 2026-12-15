# M2 手工迁出和校验

## 范围

每 14 天由获授权的运维人员执行。命令仅访问 [M2 三表](archive.sql)，不重跑模型、业务工具或生成报告。迁出包仍含敏感信息，使用受控加密卷及独立的只读 MySQL 账号。ZIP 只负责压缩，保密依赖存储和访问控制。患者、聊天接口和在线 Agent 均无归档查询入口。

## 准备清单

在批次开始前固定 UTC 截止时间，从已封存清单选择已过 M1 幂等窗口的运行。将历史批次中当时未封存、后来补齐的运行一并纳入。与上期校验通过的清单比较正文摘要和每个动作末序号，排除已迁出且未变化的记录。`open` 和 `conflict` 留库。`incomplete` 建议单独建批，保留缺失原因。

执行身份由操作系统、工单和数据库权限控制。获批清单列明操作人、用途和每条记录的精确范围，脚本逐项核对，禁止凭会话号扩大选择。清单本身没有签名校验，应由审批方存入受控只读位置。无知识空间时显式指定 `"space_id": null`，只匹配空值。下例全为合成标识。

```json
{
  "batch_id": "review-20261214-01",
  "operator": "reviewer-01",
  "purpose": "训练报告链路复盘",
  "cutoff": "2026-12-14T00:00:00Z",
  "allow_full": false,
  "runs": [
    {
      "run_id": "run_example",
      "tenant_id": "tenant_example",
      "space_id": "space_example",
      "owner_key": "owner_hash",
      "thread_id": "thread_hash"
    }
  ]
}
```

## 生成迁出包

显式向进程提供指向现有聊天 MySQL 库的只读连接变量 `ARCHIVE_READ_DSN`，通过 `--dsn-env` 传变量名。脚本不自动读取环境文件。将 `META_AGENT__RUN_TTL_SECONDS` 设为 M1 实际使用的秒数，默认 1800 秒。输出目录需位于支持硬链接的受控加密卷上，每个批次、每种导出模式使用独立目录。

```powershell
python -m meta_agent.archive.export create --manifest approved.json --dsn-env ARCHIVE_READ_DSN --output D:\Protected\review-20261214-01
```

默认导出运行清单与动作交付事件。获批完整正文后同时使用 `"allow_full": true` 和 `--full`。每轮生成一个 ZIP。`summary.json` 对应主表，`delivery.json` 对应动作表。全量包额外包含逐块校验并按原字节顺序重组的 `trace.jsonl`。上游运行已中断时，`incomplete` 的正文可能以半个字符或半行结束，离线分析务必先核对完整性标志。

成功后单独保存控制台打印的 `batch_sha256`。批次清单 `batch.json` 含操作人、用途、导出时间、截止时间、各包摘要、正文摘要、块数、字节数、事件末序号和各动作末序号。失败时保留已写文件，在相同清单和参数下重试，已存在且不同的包会阻止覆盖。若截止后发生迟到交付，另建获批批次重新导出。

## 离线核验

将批次目录复制到获准的归档位置后，使用单独保管的摘要核验。此命令不连接数据库。

```powershell
python -m meta_agent.archive.export verify --output D:\Protected\review-20261214-01 --sha256 "此处填独立保管的摘要"
```

核对 `verified_runs` 与批次的运行数，并抽样还原一次完整对话。仅含元数据的批次无法核验原文。归档命令不删除数据。确需回收空间时，另由维护人员按已批准且已校验的全量清单复核线上状态、版本、哈希和动作末序号，发生变化的运行继续保留。全过程不得清理 M1 历史、患者记忆、医疗证据或运行记录。

## 单轮复盘

在具有相应权限的离线环境中，使用归档时对应的项目版本。指定已批准批次目录、单独保存的清单摘要和 `run_id`。结果写到批次目录外的独立受控目录，不覆盖同名文件。

```powershell
python -m meta_agent.archive.review --batch D:\Protected\review-20261214-01 --sha256 "此处填独立保管的摘要" --run-id run_example --output D:\Protected\results\run_example.json
```

脚本先校验全批次摘要，再核验目标运行是否在全量清单内。只自动处理已完整封存的 v1 轨迹。`evidence_sequences` 用 [Q1 至 Q8](plan_m2_mysql_revision.md#trace-v1) 索引对应 `trace.jsonl` 的事件序号。`comparison` 是离线只读定稿对照，实发数据查 `transport.frame` 和 `send_state`。`reports` 逐份列出生成、可用性和交付阶段。`timings` 给出分段耗时、独占时间、等待及可核验的调度依赖。审阅结果仍含敏感信息，不回写线上归档。
