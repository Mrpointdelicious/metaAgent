-- 在已有 MySQL project 库执行。需要 MySQL 8.0.16+ 和 InnoDB，连接时区为 UTC。
CREATE TABLE IF NOT EXISTS project.patient_response_preference (
    owner_key         BINARY(32) NOT NULL,
    memory_id         BINARY(16) NOT NULL,
    preference_key    VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    preference_value  VARCHAR(24) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    created_at        DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at        DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (owner_key, preference_key),
    UNIQUE KEY uq_prp_owner_memory (owner_key, memory_id),
    CONSTRAINT ck_prp_spelling CHECK (
        OCTET_LENGTH(preference_key) = OCTET_LENGTH(TRIM(preference_key)) AND
        OCTET_LENGTH(preference_value) = OCTET_LENGTH(TRIM(preference_value))
    ),
    CONSTRAINT ck_prp_pair CHECK (
        (preference_key = 'language' AND preference_value IN ('zh-CN', 'en')) OR
        (preference_key = 'answer_length' AND preference_value IN ('short', 'standard', 'detailed')) OR
        (preference_key = 'answer_format' AND preference_value IN ('paragraphs', 'bullets', 'steps')) OR
        (preference_key = 'tone' AND preference_value IN ('neutral', 'warm'))
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS project.patient_health_memory (
    memory_id         BINARY(16) NOT NULL,
    owner_key         BINARY(32) NOT NULL,
    subject_key       BINARY(32) NOT NULL,
    scope_key         BINARY(32) NOT NULL,
    kind              ENUM('goal','routine','symptom','condition','medication','allergy','report_link') NOT NULL,
    topic             ENUM('activity','sleep','diet','symptom','condition','medication','allergy','other') NOT NULL,
    item_key          BINARY(32) NOT NULL,
    source_kind       ENUM('patient_turn','report') NOT NULL,
    source_ref        VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    statement_text    VARCHAR(240) NULL,
    report_revision   INT UNSIGNED NULL,
    source_snapshot   BINARY(32) NULL,
    page_no           INT UNSIGNED NULL,
    block_ref         VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NULL,
    observed_on       DATE NULL,
    confirmed_at      DATETIME(6) NULL,
    confirmation_ref  VARCHAR(191) CHARACTER SET ascii COLLATE ascii_bin NULL,
    review_at         DATETIME(6) NULL,
    state             ENUM('active','inactive','disputed') NOT NULL DEFAULT 'active',
    version           INT UNSIGNED NOT NULL DEFAULT 1,
    created_at        DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    updated_at        DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
    PRIMARY KEY (memory_id),
    UNIQUE KEY uq_phm_slot (owner_key, subject_key, scope_key, kind, item_key),
    KEY ix_phm_recall (owner_key, subject_key, scope_key, state, topic, updated_at),
    CONSTRAINT ck_phm_ref CHECK (CHAR_LENGTH(TRIM(source_ref)) > 0 AND version >= 1),
    CONSTRAINT ck_phm_origin CHECK (
        (source_kind = 'patient_turn' AND kind <> 'report_link'
         AND statement_text IS NOT NULL AND CHAR_LENGTH(TRIM(statement_text)) > 0
         AND report_revision IS NULL AND source_snapshot IS NULL AND page_no IS NULL AND block_ref IS NULL)
        OR
        (source_kind = 'report' AND kind = 'report_link' AND statement_text IS NULL
         AND report_revision IS NOT NULL AND report_revision >= 1 AND source_snapshot IS NOT NULL
         AND ((page_no IS NULL AND block_ref IS NULL) OR
              (page_no IS NOT NULL AND page_no >= 1 AND block_ref IS NOT NULL AND CHAR_LENGTH(TRIM(block_ref)) > 0)))
    ),
    CONSTRAINT ck_phm_confirmation CHECK (
        (confirmed_at IS NULL AND confirmation_ref IS NULL) OR
        (confirmed_at IS NOT NULL AND confirmation_ref IS NOT NULL AND CHAR_LENGTH(TRIM(confirmation_ref)) > 0)
    ),
    CONSTRAINT ck_phm_explicit CHECK (
        kind IN ('goal','routine') OR confirmed_at IS NOT NULL
    ),
    CONSTRAINT ck_phm_review CHECK (
        kind NOT IN ('symptom','medication') OR review_at IS NOT NULL
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
