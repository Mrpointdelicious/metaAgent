-- 可选。先由管理员将 pgvector 安装到 public，再在健康源表所在数据库执行。
-- 每条自述最多 240 字，一个模型只生成一个向量。归属、有效期和状态始终回源核对。
CREATE TABLE IF NOT EXISTS memory.agent_memory_embedding (
    memory_id uuid NOT NULL REFERENCES memory.patient_health_memory(memory_id) ON DELETE CASCADE,
    model_key varchar(256) COLLATE "C" NOT NULL CHECK (btrim(model_key) <> ''),
    source_version bigint NOT NULL CHECK (source_version >= 1),
    input_hash bytea NOT NULL CHECK (octet_length(input_hash) = 32),
    embedding_dim integer NOT NULL CHECK (embedding_dim > 0),
    embedding public.vector NOT NULL,
    indexed_at timestamptz(6) NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (memory_id, model_key),
    CONSTRAINT ck_health_embedding CHECK (
        public.vector_dims(embedding) = embedding_dim AND public.vector_norm(embedding) > 0
    )
);

COMMENT ON TABLE memory.agent_memory_embedding IS '仅健康自述的可重建语义索引，删除源时级联清理';
COMMENT ON COLUMN memory.agent_memory_embedding.model_key IS '绑定模型修订、维度和预处理的不可变标识';
COMMENT ON COLUMN memory.agent_memory_embedding.input_hash IS '索引所用完整自述的 UTF8 SHA-256';
