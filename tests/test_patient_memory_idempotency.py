"""
创建日期：2026-12-23
文件功能：验证患者健康记忆的重复调用、并发更正和缺失向量重试。
"""

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest

from meta_agent.contracts import utcnow
from meta_agent.memory.health import HealthItem
from meta_agent.memory.health_store import InMemoryHealthRepository, PostgresHealthRepository
from meta_agent.memory.schemas import PreferenceError
from tests.helpers.runtime import runtime
from tests.infrastructure.test_health_store import DSN, GOAL, _save, _scope
from tests.test_patient_health_memory import VECTORS, read_memory, receipt, save, talk


def before_edit():
    return read_memory("habits", memory_only=False)


def test_repeated_statement_keeps_receipt_version_and_embedding_until_corrected(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            encoder = AsyncMock(side_effect=lambda texts: [[1, 0] for _ in texts])
            monkeypatch.setattr(c.patient_memory.health.embedding, "_encode", encoder)
            old, new = "我每天午休二十三分钟。", "我每天午休二十七分钟。"
            query = "请记住，" + old
            first = receipt(await talk(c, query, "first", save(old, topic="sleep")))
            assert first["code"] == "saved" and first["change"] == "created"
            assert first["version"] == 1
            assert any(old in call.args[0] for call in encoder.await_args_list)
            encoder.reset_mock()

            for i, action in enumerate(
                [
                    save(old, topic="sleep", call_id="retry"),
                    save(old, previous=first, topic="sleep", call_id="retry"),
                    save(old[:-1], previous=first, topic="sleep", call_id="retry"),
                ]
            ):
                repeated = receipt(await talk(c, query, f"retry-{i}", before_edit(), action))
                assert repeated == dict(
                    first, code="unchanged", change="unchanged", previous_version=1
                )
            encoder.assert_not_awaited()

            changed = receipt(
                await talk(
                    c,
                    "更正一下，" + new,
                    "edit",
                    before_edit(),
                    save(new, previous=first, topic="sleep", call_id="edit"),
                )
            )
            assert changed == dict(first, version=2, previous_version=1, change="updated")
            assert any(new in call.args[0] for call in encoder.await_args_list)
            recalled = await talk(c, "我平常午休多长时间？", "read", read_memory("habits"))
            prompt = recalled.seen[-1][0].content
            assert new in prompt and old not in prompt

    asyncio.run(check())


def test_unchanged_receipt_can_repair_missing_vector(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            health = c.patient_memory.health
            encoder = AsyncMock(side_effect=TimeoutError)
            monkeypatch.setattr(health.embedding, "_encode", encoder)
            text = "我平时吃低盐饮食"
            first = receipt(await talk(c, text, "fail", save(text, topic="diet")))
            assert first["code"] == "saved" and encoder.await_count == 1
            encoder.reset_mock(side_effect=True)
            encoder.return_value = [[1, 0]]
            for rid in ("retry", "indexed"):
                repeated = receipt(
                    await talk(
                        c,
                        text,
                        rid,
                        before_edit(),
                        save(text, previous=first, topic="diet", call_id="retry"),
                    )
                )
                assert repeated["code"] == "unchanged" and repeated["version"] == 1
            encoder.assert_awaited_once_with([text])

    asyncio.run(check())


async def _concurrent_writes(repo, scope):
    row = await _save(repo, scope)
    assert await _save(repo, scope, replace(GOAL, statement=GOAL.statement + "。")) == row
    duplicates = await asyncio.gather(
        *(_save(repo, scope, replace(GOAL, source_ref=f"retry-{n}"), row) for n in range(10))
    )
    assert all(r == row for r in duplicates)
    assert await repo.relevant(scope, ("activity",)) == [row]
    with pytest.raises(PreferenceError, match="memory_not_found"):
        await _save(repo, _scope(), GOAL, row)
    updated = await _save(repo, scope, replace(GOAL, statement="我希望每天散步一小时"), row)
    assert updated.version == 2
    with pytest.raises(PreferenceError, match="memory_version_conflict"):
        await _save(repo, scope, updated.item, row)

    # 复核期限由服务端动态计算，相同自述不能自动续期。
    deadline = utcnow() + timedelta(days=7)
    symptom = HealthItem("symptom", "symptom", "我最近经常头痛", "old", deadline)
    original = await _save(repo, scope, symptom)
    renewed = replace(symptom, review_at=deadline + timedelta(hours=1), source_ref="new")
    assert await _save(repo, scope, renewed) == original
    assert await _save(repo, scope, renewed, original) == original


def test_concurrent_repeats_preserve_scope_source_and_version():
    asyncio.run(_concurrent_writes(InMemoryHealthRepository(), _scope()))


@pytest.mark.skipif(not DSN, reason="需要独立的 META_AGENT_TEST_POSTGRES_DSN")
def test_postgres_concurrent_repeats_preserve_scope_source_and_version():
    assert urlsplit(DSN).path in ("/metaagent_test", "/meta_agent_test")

    async def check():
        from psycopg_pool import AsyncConnectionPool

        scope = _scope()
        async with AsyncConnectionPool(DSN, min_size=1, max_size=4, open=False) as pool:
            repo = PostgresHealthRepository(pool)
            await repo.setup()
            try:
                await _concurrent_writes(repo, scope)
            finally:
                async with pool.connection() as conn:
                    await conn.execute(
                        "DELETE FROM memory.patient_health_memory WHERE owner_key=%s",
                        (bytes.fromhex(scope.owner),),
                    )

    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)
