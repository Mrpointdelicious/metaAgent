"""
创建日期：2026-12-17
文件功能：验证外发检索摘要前检查可检索索引和本轮授权。
"""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, call

from meta_agent.memory.schemas import MemoryReadArgs
from meta_agent.orchestration.capabilities import bind_access_scope
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.test_patient_health_memory import (
    ACTIVITY_QUERY,
    HABIT,
    PARAPHRASE,
    VECTORS,
    S,
    recall_activity,
    receipt,
    save,
    talk,
)


def test_without_agent_read_no_private_context_or_outbound_request(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            health = c.patient_memory.health
            reader = AsyncMock()
            encoder = AsyncMock()
            monkeypatch.setattr(health.repository, "by_kind", reader)
            monkeypatch.setattr(health.embedding, "_encode", encoder)
            for query in (
                "你好",
                "我父亲最近头痛怎么办",
                "我在看高血压的书",
                "我预约了高血压门诊",
                "打开运动聊天记录",
                "不要使用记忆，介绍一下饮食",
                "我有高血压。不要把我的病史写进档案。",
                "我的健康账户密码是12345678",
                "我以前说过哪些过敏？",
                "我的生活习惯需要调整吗？",
            ):
                ctx = context(c, query, scope=bind_access_scope(S, c.settings))
                assert ctx.memory_read is None
                assert await health.model_context(ctx) == ""
            reader.assert_not_awaited()
            encoder.assert_not_awaited()

    asyncio.run(check())


def test_skip_query_without_vectors_but_backfill_for_next_turn(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            health = c.patient_memory.health
            encode = AsyncMock(return_value=[[1, 0]])
            monkeypatch.setattr(health.embedding, "_encode", encode)
            await talk(c, PARAPHRASE, "empty", recall_activity())
            encode.assert_not_awaited()

            # 模拟启用 P2 前由 P1 写入、尚无索引的自述。
            with monkeypatch.context() as patch:
                patch.setattr(health, "embedding", None)
                saved = await talk(c, HABIT, "write", save(HABIT))
                assert receipt(saved)["status"] == "success"
            first = await talk(c, "平常怎么锻炼？", "topic", recall_activity())
            assert HABIT in first.seen[-1][0].content
            encode.assert_awaited_once_with([HABIT])

            other = await talk(
                c, PARAPHRASE, "other", recall_activity(), scope=replace(S, space_id="other")
            )
            assert HABIT not in str(other.seen)
            encode.assert_awaited_once_with([HABIT])
            second = await talk(c, PARAPHRASE, "semantic", recall_activity())
            assert HABIT in second.seen[-1][0].content
            assert encode.await_args_list == [call([HABIT]), call([ACTIVITY_QUERY])]

    asyncio.run(check())


def test_recheck_authorization_after_index_probe(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            health = c.patient_memory.health
            ctx = context(c, PARAPHRASE, scope=bind_access_scope(S, c.settings))
            ctx.memory_read = MemoryReadArgs(query=ACTIVITY_QUERY, categories=["routine"])

            async def revoke(*args, kinds):
                assert set(kinds) == {"routine", "goal"}
                ctx.scope = replace(ctx.scope, patient_ref=None)
                return True

            encode = AsyncMock(return_value=[[1, 0]])
            monkeypatch.setattr(health.embedding, "_encode", encode)
            monkeypatch.setattr(health.repository, "has_vectors", revoke)
            assert await health.model_context(ctx) == ""
            assert not ctx.scope.has_patient
            assert ctx.health_session.task is None
            encode.assert_not_awaited()

    asyncio.run(check())
