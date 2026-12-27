"""主 Agent 调用后的候选、按需续读、授权和上下文预算。"""

import asyncio
import json
from unittest.mock import AsyncMock

from meta_agent.agent.tools import invoke_tool
from meta_agent.memory.health import HealthItem
from meta_agent.memory.health_service import health_scope
from meta_agent.orchestration.capabilities import bind_access_scope
from tests.helpers.integration import context
from tests.helpers.runtime import runtime
from tests.infrastructure.test_health_store import _save
from tests.test_archive_model import payloads, trace_for
from tests.test_patient_health_memory import VECTORS, S


def decoded(block):
    return json.loads(block.splitlines()[-2])


def turn(c):
    return context(c, "我在家的活动还有什么？", scope=bind_access_scope(S, c.settings))


def test_complete_pages_reuse_current_run_only_and_respect_available_space(monkeypatch):
    async def check():
        async with runtime(patient_memory_enabled=True, patient_memory_review_tokens=1200) as (
            c,
            _,
        ):
            health = c.patient_memory.health
            ctx = turn(c)
            scope = health_scope(ctx.scope)
            for i in range(15):
                await _save(
                    health.repository,
                    scope,
                    HealthItem("routine", "activity", f"我每周第{i}次出门散步并记录时间。", str(i)),
                )
            await _save(health.repository, scope, HealthItem("goal", "activity", "另一个目标", "g"))
            read = AsyncMock(wraps=health.repository.by_kind)
            monkeypatch.setattr(health.repository, "by_kind", read)
            await invoke_tool(
                ctx, "read_patient_memory", {"categories": ["routine"], "mode": "complete"}
            )
            first = decoded(await health.model_context(ctx))
            assert first["has_more"] and first["coverage"] == "partial"
            assert 0 < len(first["items"]) < 15
            stranger = turn(c)
            result = await invoke_tool(
                stranger, "read_patient_memory", {"cursor": first["next_cursor"]}
            )
            assert result["code"] == "invalid_cursor"
            page = first
            while page["has_more"]:
                await invoke_tool(ctx, "read_patient_memory", {"cursor": page["next_cursor"]})
                new = decoded(await health.model_context(ctx))
                assert len(new["items"]) > len(page["items"])
                assert new["items"][: len(page["items"])] == page["items"]
                page = new
            assert page["coverage"] == "complete"
            assert len(page["items"]) == 15
            assert all(i["kind"] == "routine" for i in page["items"])
            clipped = decoded(
                await health.model_context(ctx, fits=lambda block: block.count('"statement"') <= 2)
            )
            assert len(clipped["items"]) == 2 and clipped["coverage"] == "partial"
            assert clipped["status"] == "budget_exceeded" and not clipped["next_cursor"]
            read.assert_awaited_once()

    asyncio.run(check())


def test_relevant_expands_candidates_but_clinical_requires_opt_in(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            ctx = turn(c)
            h = c.patient_memory.health
            scope = health_scope(ctx.scope)
            for kind, topic, fact in (
                ("goal", "activity", "新目标"),
                ("routine", "activity", "旧习惯"),
                ("allergy", "allergy", "未请求的过敏信息"),
            ):
                row = await _save(h.repository, scope, HealthItem(kind, topic, fact, kind))
                await h.repository.index(scope, row, h.embedding.model_key, [1, 0])
            embed = AsyncMock(return_value=[1, 0])
            monkeypatch.setattr(h.embedding, "query", embed)
            trace = trace_for(ctx)
            with trace.bind():
                query = {"categories": ["routine"], "query": "居家活动和频率"}
                for _ in range(2):
                    await invoke_tool(ctx, "read_patient_memory", query)
                    first = decoded(await h.model_context(ctx))
                    assert [i["kind"] for i in first["items"]] == ["routine", "goal"]
                await invoke_tool(
                    ctx,
                    "read_patient_memory",
                    {"categories": ["allergy"], "include_clinical": True, "mode": "complete"},
                )
                second = decoded(await h.model_context(ctx))
                assert {i["kind"] for i in second["items"]} == {"routine", "goal", "allergy"}
            embed.assert_awaited_once_with("居家活动和频率")
            first_merge, second_merge = payloads(trace, "memory.merge")
            assert first_merge["semantic_count"] == 2 and first_merge["merged_count"] == 2
            assert second_merge["semantic_count"] == 0 and second_merge["merged_count"] == 1
            assert "未请求的过敏信息" not in str(trace.records)
            await ctx.health_session.close()

    asyncio.run(check())
