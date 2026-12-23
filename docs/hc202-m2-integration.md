# hc202 版本切换前核对

本次以 MetaAgent 的 `feature/m2-pg` 提交 `a79daa9` 为基线，合入 hc202 的角色模型与工具白名单、五字段响应、语音偏好、问诊患者信息查询、医生选择、处方适应症和实时分析处理。配套 AI_WebApi 提交为 `0562315`。本文说明后续发布步骤，本次未切换容器。

## 发布顺序

1. 备份 PostgreSQL 并核对可恢复性。在隔离库中预演迁移。不得让两个实例同时写同一个运行库。
2. 先更新 AI_WebApi。仅在本人档案请求中由受信服务设置 `include_salutation=true`，接口从已授权的账号行返回 `data.profile.name`。旧请求保持原字段。MetaAgent 只向模型提供可用称呼，原始响应仍按既有证据机制保留。姓名或性别缺失、冲突时用“您”。
3. 核对业务接入方、角色、模型、知识库权限和环境配置。保留 `META_AGENT__PATIENT_BASIC_ENABLED`、`META_AGENT__PATIENT_MEMORY_ENABLED` 和 `META_AGENT__CHAT_ARCHIVE_ENABLED` 的现场值。五字段回复由 `META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED` 控制，不改变问诊专用协议。
4. 在目标配置下运行 `python -m meta_agent.infrastructure.migrate`。本次只扩展既有 `public.patient_preferences` 的枚举约束，兼容“川话”和“四川话”，不改写已有行。该命令本身不会搬迁旧患者范围。
5. 完成下方身份与数据核对后，再按同一份 Git 提交构建完整镜像。回滚时应同时考虑数据库约束和记忆范围，避免新旧容器交替写入。

## 旧记忆的归属

旧镜像对档案快照单独区分空间。当前分支将空间纳入全局 `scope_hash`，所以同一患者的旧记录可能无法直接命中。禁止省略 `scope_key`、按手机号匹配或放开全体免签患者。

- 签名入口使用已核验的患者本人身份。测试服若沿用免签入口，必须在身份解析完成后核对测试账号的新范围，并将该精确指纹列入 `META_AGENT__PATIENT_MEMORY_UNSIGNED_TEST_SCOPES`。旧镜像没有这项限制。不要把凭证、手机号或指纹提交到仓库。
- 对每个需保留的范围，在受控环境用一致的角色、租户、接入方、患者绑定、数据范围和空间生成新旧指纹。使用旧记录的 `source_ref` 联查 M1，核对患者、属主、空间和旧范围。下列只读检查以参数化方式执行，参数分别为已核验的 owner、subject、旧 scope 和目标空间。前三项取十六进制文本。
- 只有归属唯一、且目标范围没有同一 `kind + input_hash` 的行，才可在另行批准的停机迁移事务内调整对应健康记忆的 `scope_key`。保留 `memory_id`、原话、版本及来源，向量按原 ID 关联。缺少来源、跨空间或有冲突的行单独核对。不要重写 M1、M2 或按新身份重放工具。

~~~sql
SELECT h.kind, h.state, count(*) AS matched_rows
FROM memory.patient_health_memory h
JOIN chat.agent_conversation_turn t ON t.turn_id = h.source_ref
JOIN chat.agent_conversation c ON c.thread_id = t.thread_id
WHERE h.owner_key = decode(%s, 'hex')
  AND h.subject_key = decode(%s, 'hex')
  AND h.scope_key = decode(%s, 'hex')
  AND c.owner_key = encode(h.owner_key, 'hex')
  AND c.authorization_scope = encode(h.scope_key, 'hex')
  AND c.space_id IS NOT DISTINCT FROM %s
  AND c.role = 'patient' AND c.agent_kind = 'default'
GROUP BY h.kind, h.state;
~~~

## 验收

- 新会话首次问候或问称呼时检查档案称呼。模型输入、档案工具摘要及 Trace 档案投影均不包含完整姓名。
- 记录一条合成习惯。回执通过核验后可简单回答“我记下来了。”，有其他问题时直接回答。另开会话泛问习惯，由 Agent 调用 `read_patient_habits`，只读同一授权范围内最近三条有效习惯或目标。健康自述只插入本轮私有上下文。无召回时不能断言未保存。
- 患者不能查询他人。医生按姓名核验也必须持有当前就诊的有效授权。历史报告沿用原授权，问诊不开放患者长期记忆。
- 对照 M1 回答、M2 运行清单与正文，确认应用运行中已封存。此前未采集的正文不能补造。流式和阻塞回复中的动作与报告以实际发送为准。
