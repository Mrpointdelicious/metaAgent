-- 保存患者本人的自述或其摘要。回复偏好、会话历史和归档不参与本表。
CREATE SCHEMA IF NOT EXISTS memory;

CREATE TABLE IF NOT EXISTS memory.patient_health_memory (
    memory_id uuid PRIMARY KEY,
    owner_key bytea NOT NULL CHECK (octet_length(owner_key) = 32),
    subject_key bytea NOT NULL CHECK (octet_length(subject_key) = 32),
    scope_key bytea NOT NULL CHECK (octet_length(scope_key) = 32),
    kind text COLLATE "C" NOT NULL CHECK (
        kind IN ('goal', 'routine', 'condition', 'allergy', 'symptom', 'medication')
    ),
    topic varchar(32) COLLATE "C" NOT NULL CHECK (btrim(topic) <> ''),
    statement_text varchar(240) NOT NULL CHECK (char_length(btrim(statement_text)) >= 2),
    input_hash bytea NOT NULL CHECK (input_hash = sha256(convert_to(statement_text, 'UTF8'))),
    source_ref varchar(191) COLLATE "C" NOT NULL CHECK (btrim(source_ref) <> ''),
    review_at timestamptz(6),
    state text COLLATE "C" NOT NULL DEFAULT 'active'
        CHECK (state IN ('active', 'inactive', 'disputed')),
    version bigint NOT NULL DEFAULT 1 CHECK (version >= 1),
    created_at timestamptz(6) NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz(6) NOT NULL DEFAULT clock_timestamp(),
    CONSTRAINT ck_health_review CHECK (kind NOT IN ('symptom', 'medication') OR review_at IS NOT NULL),
    CONSTRAINT uq_health_statement UNIQUE (owner_key, subject_key, scope_key, kind, input_hash)
);

CREATE INDEX IF NOT EXISTS ix_health_recall ON memory.patient_health_memory
    (owner_key, subject_key, scope_key, updated_at DESC, memory_id)
    WHERE state = 'active';

COMMENT ON COLUMN memory.patient_health_memory.owner_key IS '平台租户和已核验患者本人的属主指纹，旧版按聊天属主';
COMMENT ON COLUMN memory.patient_health_memory.subject_key IS '平台租户和患者记忆引用的指纹，旧版按授权患者引用';
COMMENT ON COLUMN memory.patient_health_memory.scope_key IS '患者本人健康自述共享范围指纹，旧版按授权范围及空间';
COMMENT ON COLUMN memory.patient_health_memory.source_ref IS '患者本人陈述原话所在轮次的 run_id';
COMMENT ON COLUMN memory.patient_health_memory.review_at IS '到期停止召回，症状和用药必须填写';
