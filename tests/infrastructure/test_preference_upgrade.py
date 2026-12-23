"""
创建日期：2026-12-21
文件功能：在独立 PostgreSQL 测试库中核对偏好表原地升级和重复执行。
"""

import os
from importlib.resources import files
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from meta_agent.memory.schemas import ALLOWED_VALUES, EMOTION_VALUES

DSN = os.environ.get("META_AGENT_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="需要独立的 META_AGENT_TEST_POSTGRES_DSN")


@pytest.mark.parametrize("old", ["fresh", "preferences", "five_key"])
def test_upgrade_original_preference_schema_in_place(old):
    import psycopg

    assert urlsplit(DSN).path == "/metaagent_test"
    sql = files("meta_agent.memory").joinpath("schema.sql").read_text(encoding="utf-8")
    schema = "test_pref_" + uuid4().hex
    table = schema + ".patient_preferences"
    sql = sql.replace("public.patient_preferences", table)
    owner, original_id = "a" * 64, uuid4()
    with psycopg.connect(DSN) as conn, conn.transaction(force_rollback=True):
        conn.execute(f"CREATE SCHEMA {schema}")
        if old != "fresh":
            legacy_languages = "'zh-CN', 'en'"
            if old == "five_key":
                legacy_languages += ", '粤语', '川话'"
            conn.execute(f"""
                CREATE TABLE {table} (
                    owner_key text NOT NULL, memory_id uuid NOT NULL,
                    preference_key text NOT NULL, preference_value text NOT NULL,
                    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
                    PRIMARY KEY (owner_key, memory_id), UNIQUE (owner_key, preference_key),
                    CONSTRAINT patient_preferences_allowed_pair CHECK (
                        preference_key = 'language' AND preference_value IN ({legacy_languages})
                    )
                )
            """)
            saved = conn.execute(
                f"INSERT INTO {table} (owner_key,memory_id,preference_key,preference_value) "
                "VALUES (%s,%s,'language',%s) RETURNING memory_id,created_at,updated_at",
                (owner, original_id, "川话" if old == "five_key" else "en"),
            ).fetchone()

        conn.execute(sql)
        if old != "fresh":
            value = conn.execute(
                f"SELECT memory_id,created_at,updated_at,preference_value FROM {table}"
            ).fetchone()
            assert value[:3] == saved
            assert value[3] == ("川话" if old == "five_key" else "en")

        def constraint():
            return conn.execute(
                "SELECT oid FROM pg_catalog.pg_constraint WHERE conrelid=%s::regclass "
                "AND conname='patient_preferences_allowed_pair_v3' AND convalidated",
                (table,),
            ).fetchone()

        check = constraint()
        assert check

        def write(key, value):
            conn.execute(
                f"INSERT INTO {table} (owner_key,memory_id,preference_key,preference_value) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT (owner_key, preference_key) "
                "DO UPDATE SET preference_value=excluded.preference_value",
                (owner, uuid4(), key, value),
            )

        assert len(EMOTION_VALUES) == 17
        for key, allowed in ALLOWED_VALUES.items():
            for value in sorted(allowed):
                write(key, value)
        for pair in [
            ("language", "invalid"),
            ("language", "happy"),
            ("emotion", "粤语"),
            ("emotion", "unknown"),
            ("diagnosis", "neutral"),
        ]:
            with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
                write(*pair)
        before = conn.execute(f"SELECT * FROM {table} ORDER BY preference_key").fetchall()
        assert len(before) == len(ALLOWED_VALUES)
        conn.execute(sql)
        assert constraint() == check
        assert conn.execute(f"SELECT * FROM {table} ORDER BY preference_key").fetchall() == before
