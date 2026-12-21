-- Patient preferences only. Existing LangGraph Store/Checkpoint tables are untouched.
CREATE TABLE IF NOT EXISTS public.patient_preferences (
    owner_key text NOT NULL CHECK (owner_key ~ '^[0-9a-f]{64}$'),
    memory_id uuid NOT NULL,
    preference_key text NOT NULL,
    preference_value text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (owner_key, memory_id),
    UNIQUE (owner_key, preference_key)
);

-- CREATE TABLE IF NOT EXISTS does not change an existing CHECK. Replace the
-- original guard and canonicalize stored values in one atomic migration.
DO $upgrade$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
        WHERE conrelid = 'public.patient_preferences'::regclass
          AND conname = 'patient_preferences_allowed_pair_v2' AND contype = 'c'
    ) THEN
        ALTER TABLE public.patient_preferences
            DROP CONSTRAINT IF EXISTS patient_preferences_allowed_pair;
        UPDATE public.patient_preferences
           SET preference_value = '四川话'
         WHERE preference_key = 'language' AND preference_value = '川话';
        ALTER TABLE public.patient_preferences ADD
            CONSTRAINT patient_preferences_allowed_pair_v2 CHECK (
                (preference_key = 'language' AND preference_value IN ('zh-CN', 'en', '粤语', '四川话')) OR
                (preference_key = 'answer_length' AND preference_value IN ('short', 'standard', 'detailed')) OR
                (preference_key = 'answer_format' AND preference_value IN ('paragraphs', 'bullets', 'steps')) OR
                (preference_key = 'tone' AND preference_value IN ('neutral', 'warm')) OR
                (preference_key = 'emotion' AND preference_value IN (
                    'neutral', 'sad', 'happy', 'angry', 'fear', 'news', 'story', 'radio',
                    'poetry', 'call', 'sajiao', 'disgusted', 'amaze', 'peaceful',
                    'exciting', 'aojiao', 'jieshuo'
                ))
            );
    END IF;
END
$upgrade$;
