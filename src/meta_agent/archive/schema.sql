-- PostgreSQL 15+。由部署命令在事务中创建，归档内部关联，不约束 M1 和运行表。
CREATE SCHEMA IF NOT EXISTS archive;

CREATE TABLE IF NOT EXISTS archive.agent_run_archive (
    run_id varchar(128) COLLATE "C" PRIMARY KEY CHECK (run_id <> ''),
    request_id varchar(160) COLLATE "C",
    request_hash varchar(64) COLLATE "C",
    scope_key varchar(64) COLLATE "C",
    owner_key varchar(64) COLLATE "C",
    tenant_id varchar(256) COLLATE "C",
    space_id varchar(256) COLLATE "C",
    "role" varchar(32),
    client_id varchar(256) COLLATE "C",
    thread_id varchar(64) COLLATE "C",
    conversation_id varchar(160) COLLATE "C",
    ingress_id varchar(128) COLLATE "C",
    created_at timestamptz(6) NOT NULL,
    schema_version integer NOT NULL DEFAULT 1 CHECK (schema_version BETWEEN 1 AND 65535),
    code_revision varchar(64),
    agent_id varchar(128),
    profile_version varchar(128),
    branch varchar(32),
    orchestration_mode varchar(32),
    protocol varchar(32),
    response_mode varchar(32),
    response_format varchar(32),
    policy_version varchar(64),

    -- 运行终态、历史、传输和归档分别记录。未确认的线上完成事件保持空值。
    archive_state varchar(16) NOT NULL DEFAULT 'open'
        CHECK (archive_state IN ('open', 'complete', 'incomplete', 'conflict')),
    history_state varchar(32) NOT NULL DEFAULT 'unknown'
        CHECK (history_state IN ('unknown', 'committed', 'not_committed', 'not_applicable')),
    completed_event_id varchar(128) COLLATE "C",
    run_outcome varchar(32),
    terminal_digest varchar(64) COLLATE "C" CHECK (terminal_digest ~ '^[0-9a-f]{64}$'),
    goal_statuses jsonb,
    task_statuses jsonb,
    archive_source varchar(32),
    error_code varchar(128),
    completed_at timestamptz(6),
    transport_state varchar(32),
    transport_closed_at timestamptz(6),
    sealed_at timestamptz(6),
    trace_complete boolean NOT NULL DEFAULT false,
    missing_reason varchar(256),
    missing_steps jsonb,

    -- 大序号和字节数使用精确整数。last_seq=NULL 未确认尾号，0 可用于不完整的空正文。
    last_seq numeric(20,0) CHECK (last_seq BETWEEN 0 AND 18446744073709551615),
    part_count bigint NOT NULL DEFAULT 0 CHECK (part_count BETWEEN 0 AND 4294967295),
    raw_bytes numeric(20,0) NOT NULL DEFAULT 0 CHECK (raw_bytes BETWEEN 0 AND 18446744073709551615),
    stored_bytes numeric(20,0) NOT NULL DEFAULT 0 CHECK (stored_bytes BETWEEN 0 AND 18446744073709551615),
    content_hash varchar(64) COLLATE "C" CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    model_call_count bigint NOT NULL DEFAULT 0 CHECK (model_call_count BETWEEN 0 AND 4294967295),
    logical_tool_count bigint NOT NULL DEFAULT 0 CHECK (logical_tool_count BETWEEN 0 AND 4294967295),
    http_attempt_count bigint NOT NULL DEFAULT 0 CHECK (http_attempt_count BETWEEN 0 AND 4294967295),
    cache_hit_count bigint NOT NULL DEFAULT 0 CHECK (cache_hit_count BETWEEN 0 AND 4294967295),
    report_count bigint NOT NULL DEFAULT 0 CHECK (report_count BETWEEN 0 AND 4294967295),
    tool_names jsonb,
    run_elapsed_ms numeric(15,3),
    first_frame_ms numeric(15,3),
    first_business_ms numeric(15,3),
    first_text_ms numeric(15,3),
    transport_elapsed_ms numeric(15,3),
    slowest_leaf_ms numeric(15,3),
    slowest_leaf_span_id varchar(128) COLLATE "C",

    CONSTRAINT ck_archive_terminal CHECK (
        num_nonnulls(terminal_digest, completed_event_id, run_outcome) IN (0, 3)
    ),
    -- 已封存记录也可能因重试内容冲突进入隔离。保留其原始封存信息。
    CONSTRAINT ck_archive_seal CHECK (
        archive_state = 'conflict'
        OR (archive_state = 'open' AND sealed_at IS NULL AND NOT trace_complete)
        OR (archive_state = 'incomplete' AND sealed_at IS NOT NULL AND NOT trace_complete)
        OR (archive_state = 'complete' AND sealed_at IS NOT NULL AND trace_complete
            AND last_seq IS NOT NULL AND last_seq > 0 AND part_count > 0
            AND terminal_digest IS NOT NULL AND content_hash IS NOT NULL
            AND transport_state IS NOT NULL AND transport_state <> '')
    )
);

CREATE INDEX IF NOT EXISTS ix_archive_pending ON archive.agent_run_archive (run_id)
    WHERE archive_state = 'open';
CREATE INDEX IF NOT EXISTS ix_archive_export ON archive.agent_run_archive (archive_state, sealed_at, run_id);
CREATE INDEX IF NOT EXISTS ix_archive_thread ON archive.agent_run_archive (thread_id, created_at);
CREATE INDEX IF NOT EXISTS ix_archive_scope ON archive.agent_run_archive (tenant_id, space_id, created_at);

CREATE TABLE IF NOT EXISTS archive.agent_run_archive_part (
    run_id varchar(128) COLLATE "C" NOT NULL
        REFERENCES archive.agent_run_archive (run_id) ON DELETE RESTRICT,
    part_no bigint NOT NULL CHECK (part_no BETWEEN 1 AND 4294967295),
    raw_offset numeric(20,0) NOT NULL CHECK (raw_offset BETWEEN 0 AND 18446744073709551615),
    codec varchar(16) NOT NULL CHECK (codec = 'gzip'),
    schema_version integer NOT NULL CHECK (schema_version = 1),
    payload bytea NOT NULL,
    raw_bytes bigint NOT NULL CHECK (raw_bytes BETWEEN 1 AND 4194304),
    stored_bytes bigint NOT NULL CHECK (stored_bytes BETWEEN 1 AND 16777215),
    part_hash varchar(64) COLLATE "C" NOT NULL CHECK (part_hash ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (run_id, part_no),
    CONSTRAINT ck_part_bytes CHECK (stored_bytes = octet_length(payload)),
    CONSTRAINT ck_part_start CHECK ((part_no = 1) = (raw_offset = 0))
);

-- 已是 gzip，允许 TOAST 移出行，跳过数据库的重复压缩。
ALTER TABLE archive.agent_run_archive_part ALTER COLUMN payload SET STORAGE EXTERNAL;

CREATE TABLE IF NOT EXISTS archive.agent_run_delivery_event (
    run_id varchar(128) COLLATE "C" NOT NULL
        REFERENCES archive.agent_run_archive (run_id) ON DELETE RESTRICT,
    action_id varchar(160) COLLATE "C" NOT NULL,
    source_seq numeric(20,0) NOT NULL CHECK (source_seq BETWEEN 1 AND 18446744073709551615),
    kind varchar(32) NOT NULL,
    status varchar(32) NOT NULL,
    transport varchar(32) NOT NULL,
    recorded_at timestamptz(6) NOT NULL,
    event_id varchar(128) COLLATE "C",
    frame_seq numeric(20,0) CHECK (frame_seq BETWEEN 0 AND 18446744073709551615),
    ingress_id varchar(128) COLLATE "C",
    PRIMARY KEY (run_id, action_id, source_seq)
);

COMMENT ON TABLE archive.agent_run_archive IS 'M2 每个受理运行一份清单。仅作审计，不能驱动在线恢复';
COMMENT ON COLUMN archive.agent_run_archive.content_hash IS '按块号解压拼接的原始 JSONL 字节 SHA-256';
COMMENT ON TABLE archive.agent_run_archive_part IS '按序追加的独立 gzip 块，块界可能落在 UTF-8 字符中间';
COMMENT ON COLUMN archive.agent_run_archive_part.part_hash IS '原始 gzip 字节 SHA-256，迁移禁止重压缩';
COMMENT ON TABLE archive.agent_run_delivery_event IS '每个动作独立计序，正文封存后仍可追加投递';
