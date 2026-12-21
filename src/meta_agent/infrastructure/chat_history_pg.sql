-- PostgreSQL 15+，在部署事务中初始化 M1 会话目录、问答及外部映射。
-- 全部时间为 timestamptz，业务 ID 区分大小写及尾随空格。
CREATE SCHEMA IF NOT EXISTS chat;

CREATE TABLE IF NOT EXISTS chat.agent_conversation (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY CHECK (id > 0),
    owner_key varchar(64) COLLATE "C" NOT NULL CHECK (owner_key <> ''),
    tenant_id varchar(256) COLLATE "C" NOT NULL,
    end_user_id varchar(160) COLLATE "C" NOT NULL,
    "role" varchar(32) COLLATE "C" NOT NULL,
    client_id varchar(256) COLLATE "C" NOT NULL,
    conversation_id varchar(160) COLLATE "C" NOT NULL CHECK (conversation_id <> ''),
    thread_id varchar(64) COLLATE "C" NOT NULL CHECK (thread_id <> ''),
    authorization_scope varchar(64) COLLATE "C" NOT NULL CHECK (authorization_scope <> ''),
    access_version integer NOT NULL CHECK (access_version > 0),
    agent_kind varchar(32) COLLATE "C" NOT NULL CHECK (
        agent_kind IN ('default', 'consultation_room', 'ai_summary', 'ai_medical_order',
                       'ai_prescription', 'ai_realtime_analysis', 'ai_consultation')
    ),
    consultation_context varchar(64) COLLATE "C" NOT NULL DEFAULT '',
    consultation_id varchar(256) COLLATE "C" NOT NULL,
    "position" varchar(256) COLLATE "C" NOT NULL,
    origin_default_conversation_id varchar(160) COLLATE "C" NOT NULL,
    source_app varchar(256) COLLATE "C" NOT NULL,
    caller_conversation_id varchar(256) COLLATE "C" NOT NULL,
    space_id varchar(256) COLLATE "C",
    name varchar(50) NOT NULL,
    public_inputs jsonb NOT NULL CHECK (jsonb_typeof(public_inputs) = 'object'),
    status varchar(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'normal', 'deleted')),
    next_seq bigint NOT NULL DEFAULT 0 CHECK (next_seq >= 0),
    last_turn_id varchar(128) COLLATE "C",
    created_at timestamptz(6) NOT NULL,
    updated_at timestamptz(6) NOT NULL,
    CONSTRAINT uq_conversation_owner UNIQUE (owner_key, conversation_id),
    CONSTRAINT uq_conversation_thread UNIQUE (thread_id),
    CONSTRAINT ck_conversation_bridge CHECK ((source_app = '') = (caller_conversation_id = '')),
    CONSTRAINT ck_conversation_tail CHECK (
        (next_seq = 0 AND last_turn_id IS NULL) OR
        (next_seq > 0 AND last_turn_id IS NOT NULL AND last_turn_id <> '')
    )
);
CREATE INDEX IF NOT EXISTS ix_conversation_page
    ON chat.agent_conversation (owner_key, authorization_scope, updated_at DESC, id DESC)
    WHERE status = 'normal';

CREATE INDEX IF NOT EXISTS ix_conversation_owner_page
    ON chat.agent_conversation (owner_key, updated_at DESC, id DESC)
    WHERE status = 'normal';

CREATE TABLE IF NOT EXISTS chat.agent_conversation_turn (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY CHECK (id > 0),
    thread_id varchar(64) COLLATE "C" NOT NULL,
    turn_id varchar(128) COLLATE "C" NOT NULL CHECK (turn_id <> ''),
    seq bigint NOT NULL CHECK (seq >= 0),
    user_text varchar(2000) NOT NULL,
    assistant_text varchar(2000) NOT NULL,
    display_json jsonb CHECK (jsonb_typeof(display_json) = 'object'),
    created_at timestamptz(6) NOT NULL,
    CONSTRAINT uq_turn_sequence UNIQUE (thread_id, seq),
    CONSTRAINT uq_turn_id UNIQUE (thread_id, turn_id),
    CONSTRAINT fk_turn_conversation FOREIGN KEY (thread_id)
        REFERENCES chat.agent_conversation (thread_id)
);

CREATE TABLE IF NOT EXISTS chat.agent_conversation_alias (
    owner_key varchar(64) COLLATE "C" NOT NULL,
    alias_key varchar(64) COLLATE "C" NOT NULL CHECK (alias_key <> ''),
    conversation_id varchar(160) COLLATE "C" NOT NULL,
    created_at timestamptz(6) NOT NULL,
    PRIMARY KEY (owner_key, alias_key),
    CONSTRAINT fk_alias_conversation FOREIGN KEY (owner_key, conversation_id)
        REFERENCES chat.agent_conversation (owner_key, conversation_id)
);
CREATE INDEX IF NOT EXISTS ix_alias_conversation ON chat.agent_conversation_alias (owner_key, conversation_id);

COMMENT ON TABLE chat.agent_conversation IS '会话绑定、授权、展示目录与追加进度。每个线程一行，追加时锁定。';
COMMENT ON COLUMN chat.agent_conversation.owner_key IS '租户、终端用户、角色、接入方的组合指纹。不能单独证明患者身份。';
COMMENT ON COLUMN chat.agent_conversation.thread_id IS '按原授权范围、分支、问诊上下文和会话标识派生的线程指纹。';
COMMENT ON COLUMN chat.agent_conversation.next_seq IS '下一可分配序号，从零递增。';
COMMENT ON COLUMN chat.agent_conversation.last_turn_id IS '已提交历史末轮标识，供上下文版本比较。运行终态另查完成事件。';
COMMENT ON TABLE chat.agent_conversation_turn IS '每轮已提交的清洗问答和展示摘要，按线程内序号分页。';
COMMENT ON COLUMN chat.agent_conversation_turn.turn_id IS '使用 run_id，重试请求按线程和运行标识去重。';
COMMENT ON COLUMN chat.agent_conversation_turn.display_json IS '可选只读摘要，保存表格与安全引用。禁止保存签名链接或凭证。';
COMMENT ON TABLE chat.agent_conversation_alias IS '外部会话桥接，按属主和别名指纹唯一定位会话。';
