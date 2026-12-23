# hc202 版本切换前核对

本次以 MetaAgent 的 `feature/m2-pg` 提交 `a79daa9` 为基线，合入 hc202 的角色模型与工具白名单、五字段响应、语音偏好、问诊患者信息查询、医生选择、处方适应症和实时分析处理。配套 AI_WebApi 提交为 `0562315`。本文说明后续发布步骤，本次未切换容器。

## 发布顺序

1. 备份 PostgreSQL 并核对可恢复性。在隔离库中预演迁移。不得让两个实例同时写同一个运行库。
2. 先更新 AI_WebApi。仅在本人档案请求中由受信服务设置 `include_salutation=true`，接口从已授权的账号行返回 `data.profile.name`。旧请求保持原字段。MetaAgent 只向模型提供可用称呼，原始响应仍按既有证据机制保留。姓名或性别缺失、冲突时用“您”。
3. 核对业务接入方、角色、模型、知识库权限和环境配置。保留 `META_AGENT__PATIENT_BASIC_ENABLED`、`META_AGENT__PATIENT_MEMORY_ENABLED` 和 `META_AGENT__CHAT_ARCHIVE_ENABLED` 的现场值。五字段回复由 `META_AGENT__CHAT_STRUCTURED_RESPONSE_ENABLED` 控制，不改变问诊专用协议。
4. 在目标配置下运行 `python -m meta_agent.infrastructure.migrate`。本次只扩展既有 `public.patient_preferences` 的枚举约束，兼容“川话”和“四川话”，不改写已有行。该命令本身不会搬迁旧患者范围。
5. 完成下方身份与数据核对后，再按同一份 Git 提交构建完整镜像。回滚时应同时考虑数据库约束和记忆范围，避免新旧容器交替写入。

## 测试服务器的记忆处理

- 保持 hc202 的患者身份解析流程。普通患者入口由 AI_WebApi 绑定，免签模式沿用服务端开关，无需逐个账号登记指纹。有身份令牌时继续验证本人。未绑定、非本人或问诊流程不提供长期健康记忆。
- 会话与桥接别名沿用 hc202 原有键。档案缓存和新健康自述按空间隔离。旧记忆不迁移。
- 本次切换前先停止旧写入并核实备份。仅对测试库执行一次长期记忆清空，范围为 public.patient_preferences、memory.patient_health_memory 和关联的 memory.agent_memory_embedding。不在启动脚本或常规数据库迁移中清空记忆。
- 保留患者档案、M1 聊天历史、M2 Trace、原始证据和旧对话上下文。继续旧会话仍可能引用当时聊天的内容。切换后只做服务健康与版本核对，不产生患者测试对话。
