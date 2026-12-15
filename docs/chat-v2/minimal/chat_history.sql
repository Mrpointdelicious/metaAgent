-- M1 在线聊天历史。使用独立部署账号在聊天 DSN 指定的 MySQL 8.0 库中执行。
-- 外部 ID 保留大小写、重音与尾空格差异。所有 DATETIME 按 UTC 读写。
CREATE TABLE IF NOT EXISTS agent_conversation (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '会话自增主键，更新时间相同时用于稳定分页',
    owner_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '会话属主指纹，由租户、终端用户、角色和接入方共同计算',
    tenant_id VARCHAR(256) NULL COMMENT '会话所属租户标识',
    end_user_id VARCHAR(160) NULL COMMENT '接入方提供的终端用户标识',
    `role` VARCHAR(32) NULL COMMENT '创建会话时的用户角色',
    client_id VARCHAR(256) NULL COMMENT '已通过服务身份校验的接入方标识',
    conversation_id VARCHAR(160) NOT NULL COMMENT '对外会话标识，在同一属主下唯一',
    thread_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '内部线程指纹，用于关联逐轮消息和 PostgreSQL 会话上下文',
    authorization_scope CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '会话绑定的授权范围指纹，回看和续聊时与当前授权核对',
    access_version INT UNSIGNED NOT NULL COMMENT '会话授权绑定规则版本',
    agent_kind VARCHAR(32) NOT NULL COMMENT '会话分支，default 为普通问答，consultation_room 为在线问诊',
    consultation_context CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL DEFAULT '' COMMENT '问诊位置、就诊标识和患者范围的组合指纹，普通问答为空串',
    consultation_id VARCHAR(256) NULL COMMENT '业务系统的就诊标识',
    `position` VARCHAR(256) NULL COMMENT '创建会话时所在的场景位置，对应输入参数 pos',
    origin_default_conversation_id VARCHAR(160) NULL COMMENT '进入问诊前的普通会话标识，用于退出问诊后返回原会话',
    source_app VARCHAR(256) NULL COMMENT '发起会话桥接的外部应用标识',
    caller_conversation_id VARCHAR(256) NULL COMMENT '外部应用传入的原始会话标识',
    space_id VARCHAR(256) NULL COMMENT '会话所属知识空间标识，用于隔离不同空间的历史记录',
    name VARCHAR(50) NOT NULL COMMENT '会话列表标题，新会话取清洗后首问的前 50 个字符',
    public_inputs JSON NOT NULL COMMENT '经白名单筛选和清洗的公开输入参数',
    status VARCHAR(16) NOT NULL DEFAULT 'pending' COMMENT '会话状态，pending 待首轮提交，normal 正常，deleted 已删除',
    source VARCHAR(32) NOT NULL DEFAULT 'new' COMMENT '历史来源，new 新建，bound_v2 旧版绑定会话，pre_v2 早期普通会话，unavailable 原上下文不可用',
    source_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '首次迁移时导入的历史轮数，不含后续新增轮次',
    next_seq BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '下一轮可分配的序号，从 0 开始递增',
    last_turn_id VARCHAR(128) NULL COMMENT '最新已提交的轮次标识，用于核对上下文版本，尚无轮次时为 NULL',
    created_at DATETIME(6) NOT NULL COMMENT '会话创建时间（UTC）',
    updated_at DATETIME(6) NOT NULL COMMENT '会话目录最后更新时间（UTC），用于会话列表倒序分页',
    PRIMARY KEY (id),
    UNIQUE KEY uq_conversation_owner (owner_key, conversation_id),
    UNIQUE KEY uq_conversation_thread (thread_id),
    KEY ix_conversation_page (owner_key, authorization_scope, updated_at, id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='聊天会话主表，记录会话目录、授权绑定和历史写入进度';

CREATE TABLE IF NOT EXISTS agent_conversation_turn (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '问答记录自增主键',
    thread_id CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '所属会话的内部线程指纹，关联会话主表的 thread_id',
    turn_id VARCHAR(128) NOT NULL COMMENT '轮次标识，新轮使用运行标识 run_id，迁移轮使用稳定生成的标识，在线程内去重',
    seq BIGINT UNSIGNED NOT NULL COMMENT '线程内的轮次序号，从 0 开始递增，用于消息排序和游标分页',
    user_text TEXT NOT NULL COMMENT '清洗后的用户提问，最多保留 2000 个字符',
    assistant_text TEXT NOT NULL COMMENT '清洗后的助手回复正文，最多保留 2000 个字符',
    display_json JSON NULL COMMENT '只读展示摘要，按需保存正文、输入时间戳、表格和安全报告引用',
    created_at DATETIME(6) NOT NULL COMMENT '本轮问答的记录时间（UTC）',
    PRIMARY KEY (id),
    UNIQUE KEY uq_turn_sequence (thread_id, seq),
    UNIQUE KEY uq_turn_id (thread_id, turn_id),
    CONSTRAINT fk_turn_conversation FOREIGN KEY (thread_id)
        REFERENCES agent_conversation (thread_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='聊天会话逐轮记录表，每行保存一轮清洗后的问答及只读展示信息';

CREATE TABLE IF NOT EXISTS agent_conversation_alias (
    owner_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '会话属主指纹，与会话标识共同关联主表，防止跨属主映射',
    alias_key CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '外部应用、原始会话标识、会话分支、问诊上下文和授权范围的组合指纹',
    conversation_id VARCHAR(160) NOT NULL COMMENT '映射到的会话标识，对应同一属主下的主表 conversation_id',
    created_at DATETIME(6) NOT NULL COMMENT '会话别名映射创建时间（UTC）',
    PRIMARY KEY (owner_key, alias_key),
    KEY ix_alias_conversation (owner_key, conversation_id),
    CONSTRAINT fk_alias_conversation FOREIGN KEY (owner_key, conversation_id)
        REFERENCES agent_conversation (owner_key, conversation_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='聊天会话别名表，按属主和业务分支将外部应用会话映射到内部会话';
