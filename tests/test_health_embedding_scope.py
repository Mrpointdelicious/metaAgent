"""
创建日期：2026-12-17
文件功能：验证外发患者问题前检查可检索索引和本轮授权。
"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, call

from meta_agent.orchestration.capabilities import bind_access_scope
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.test_patient_health_memory import HABIT, PARAPHRASE, VECTORS, S, receipt, save, talk


def test_skip_query_without_vectors_but_backfill_for_next_turn(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            health = c.patient_memory.health
            encode = AsyncMock(return_value=[[1, 0]])
            monkeypatch.setattr(health.embedding, "_encode", encode)
            await talk(c, PARAPHRASE, "empty")
            encode.assert_not_awaited()

            # 模拟启用 P2 前由 P1 写入、尚无索引的自述。
            with monkeypatch.context() as patch:
                patch.setattr(health, "embedding", None)
                saved = await talk(c, HABIT, "write", save(HABIT))
                assert receipt(saved)["status"] == "success"
            first = await talk(c, "平常怎么锻炼？", "topic")
            assert HABIT in first.seen[0][0].content
            encode.assert_awaited_once_with([HABIT])

            other = await talk(c, PARAPHRASE, "other", scope=replace(S, space_id="other"))
            assert HABIT not in str(other.seen)
            encode.assert_awaited_once_with([HABIT])
            second = await talk(c, PARAPHRASE, "semantic")
            assert HABIT in second.seen[0][0].content
            assert encode.await_args_list == [call([HABIT]), call([PARAPHRASE])]

    asyncio.run(check())


def test_recheck_authorization_after_index_probe(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            health = c.patient_memory.health
            ctx = context(c, PARAPHRASE, scope=bind_access_scope(S, c.settings))

            async def revoke(*args):
                ctx.scope = replace(ctx.scope, health_memory_consent=False)
                return True

            encode = AsyncMock(return_value=[[1, 0]])
            monkeypatch.setattr(health.embedding, "_encode", encode)
            monkeypatch.setattr(health.repository, "has_vectors", revoke)
            assert await health.model_context(ctx) == ""
            assert not ctx.scope.health_memory_consent
            assert ctx.health_session.task is None
            encode.assert_not_awaited()

    asyncio.run(check())
