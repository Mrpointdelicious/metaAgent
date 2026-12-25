"""
创建日期：2026-12-25
文件功能：离线验证患者报告直接解读和出图解读的表达偏好、自述范围与模型轮次。
"""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from meta_agent.application.conversations import owner_key
from meta_agent.flows.default import Flow
from meta_agent.memory.schemas import MemoryArgs
from meta_agent.orchestration.capabilities import bind_access_scope
from tests.helpers.identity import patient_scope
from tests.helpers.integration import context
from tests.helpers.memory_identity import bound_patient
from tests.helpers.runtime import answers, request, runtime
from tests.test_archive_model import trace_for
from tests.test_patient_health_memory import HABIT, S, receipt, save, talk
from tests.test_patient_memory import activate, preference
from tests.test_patient_report_delivery import EXPLANATION, REPORT_TEXT, SETTINGS, _prepare
from tests.test_single_agent import tool_call

STYLE = "<response_style>回答简短些。</response_style>"
RULES = "<report_interpretation_context>"
FOCUS = "这次请先讲最值得关注的一点"


async def _remember(c):
    # 在另一个会话保存自述，避免当前会话的聊天历史恰好包含相同内容。
    saved = receipt(await talk(c, HABIT, "habit", save(HABIT)))
    assert saved["status"] == "success"
    change = await c.patient_memory.repository.apply(
        owner_key(S), MemoryArgs(**preference()), uuid4()
    )
    return saved["memory_id"], str(change.id)


def _interpret(analysis, report, args, picture):
    if picture:
        return tool_call(report, {**args, "delivery": "generate_and_interpret"})
    return tool_call(analysis, args if "report_count" in args else {})


@pytest.mark.parametrize("domain", ["irego", "iretour", "irecog", "assessment"])
@pytest.mark.parametrize("trend", [False, True], ids=["single", "trend"])
@pytest.mark.parametrize("picture", [False, True], ids=["direct", "generate_and_interpret"])
def test_personalized_interpretation_uses_existing_model_turn(domain, trend, picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            health_id, preference_id = await _remember(c)
            analysis, report, args = _prepare(backend, domain, trend)
            action = _interpret(analysis, report, args, picture)
            model = activate(c, [action, AIMessage(EXPLANATION)])
            kind = "最近四次的趋势" if trend else "最近一次的"
            verb = "生成并解读" if picture else "解读"
            query = f"请{verb}我的{domain}{kind}报告，{FOCUS}。"
            run = await c.application.execute(request(query, scope=S))

            assert run.record.status == "succeeded"
            assert EXPLANATION in answers(run.record)
            assert len(model.seen) == run.record.metrics["llm_calls"] == 2
            assert backend.started[analysis] == 1
            assert backend.started.get(report, 0) == int(picture)
            assert RULES not in model.seen[0][0].content
            final = model.seen[-1]
            prompt = final[0].content
            assert prompt.count(RULES) == 1
            rules = prompt.partition(RULES)[2].partition("</report_interpretation_context>")[0]
            assert "80" in rules
            assert STYLE in prompt
            assert "本人自述" in prompt and HABIT in prompt
            text = str(final)
            assert FOCUS in text
            assert health_id not in text and preference_id not in text
            assert S.identity_context_token not in text
            if picture:
                assert REPORT_TEXT in text and "-private" not in text
                assert not any(isinstance(m, ToolMessage) for m in final)
            else:
                assert any(isinstance(m, ToolMessage) and m.name == analysis for m in final)
            history = await c.repository.conversation(run.context.scope.thread_id("c1"))
            assert HABIT not in str(history.agent_messages)
            assert STYLE not in str(history.agent_messages)

    asyncio.run(check())


def test_picture_only_skips_interpretation_and_additional_memory_reads(monkeypatch):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            repo = c.patient_memory.repository
            health = c.patient_memory.health.repository
            snapshot = AsyncMock(wraps=repo.snapshot)
            by_kind = AsyncMock(wraps=health.by_kind)
            monkeypatch.setattr(repo, "snapshot", snapshot)
            monkeypatch.setattr(health, "by_kind", by_kind)
            _, report, args = _prepare(backend, with_text=False)
            model = activate(c, [tool_call(report, {**args, "delivery": "generate"})])
            run = await c.application.execute(request("只生成报告图片", scope=S))

            assert run.record.status == "succeeded"
            assert len(model.seen) == run.record.metrics["llm_calls"] == 1
            assert "已生成" in answers(run.record)
            assert RULES not in str(model.seen) and HABIT not in str(model.seen)
            assert snapshot.await_count == 1
            assert by_kind.await_count == 0

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True], ids=["direct", "generate_and_interpret"])
@pytest.mark.parametrize("gate", ["disabled", "other_patient"])
def test_interpretation_without_access_to_saved_memory(picture, gate):
    async def check():
        enabled = gate != "disabled"
        async with runtime(**SETTINGS, patient_memory_enabled=enabled) as (c, backend):
            scope = S
            if enabled:
                await _remember(c)
                scope = bound_patient(patient_scope("tenant", "other", "333"))
            analysis, report, args = _prepare(backend)
            action = _interpret(analysis, report, args, picture)
            model = activate(c, [action, AIMessage(EXPLANATION)])
            run = await c.application.execute(request(f"解读报告，{FOCUS}。", scope=scope))

            assert run.record.status == "succeeded" and EXPLANATION in answers(run.record)
            assert len(model.seen) == 2
            assert FOCUS in str(model.seen[-1])
            assert STYLE not in str(model.seen) and HABIT not in str(model.seen)

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True])
def test_report_private_context_redacted_in_trace(picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            action = _interpret(*_prepare(backend), picture)
            model = activate(c, [action, AIMessage(EXPLANATION)])
            ctx = context(c, "请解读报告，只用一句话", scope=bind_access_scope(S, c.settings))
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            final = str(model.seen[-1])
            assert "只用一句话" in final and HABIT in final and STYLE in final
            raw = json.dumps(trace.records, ensure_ascii=False)
            assert "[restricted_memory]" in raw
            assert HABIT not in raw and STYLE not in raw
            assert ctx.report_style == "" and ctx.health_session is None

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True])
def test_report_memory_unavailable_preserves_interpretation_and_style(monkeypatch, picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            unavailable = AsyncMock(side_effect=TimeoutError)
            monkeypatch.setattr(c.patient_memory.health.repository, "by_kind", unavailable)
            action = _interpret(*_prepare(backend), picture)
            model = activate(c, [action, AIMessage(EXPLANATION)])
            run = await c.application.execute(request("请解读报告", scope=S))
            unavailable.assert_awaited_once()
            assert run.record.status == "succeeded" and EXPLANATION in answers(run.record)
            assert len(model.seen) == 2 and STYLE in model.seen[-1][0].content
            assert HABIT not in str(model.seen[-1])

    asyncio.run(check())


def test_generated_report_reuses_current_recall_and_all_text_preferences(monkeypatch):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            for key, value in (
                ("tone", "warm"),
                ("language", "en"),
                ("answer_format", "bullets"),
                ("emotion", "amaze"),
            ):
                await c.patient_memory.repository.apply(
                    owner_key(S), MemoryArgs(**preference(value, key)), uuid4()
                )
            by_kind = AsyncMock()
            monkeypatch.setattr(c.patient_memory.health.repository, "by_kind", by_kind)
            action = _interpret(*_prepare(backend), True)
            model = activate(c, [action, AIMessage(EXPLANATION)])
            query = "生成最新训练结果并结合我平时的锻炼习惯详细讲讲"
            await c.application.execute(request(query, scope=S))
            by_kind.assert_not_awaited()
            final = model.seen[-1][0].content
            assert query in final and final.count(HABIT) == 1
            style = final.partition("<response_style>")[2].partition("</response_style>")[0]
            for item in ("回答简短些", "使用英文", "语气温和", "分点表达"):
                assert item in style
            assert "amaze" not in final and "recalled_preferences" not in final

    asyncio.run(check())
