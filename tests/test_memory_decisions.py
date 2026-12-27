"""
创建日期：2026-12-23
文件功能：验证 Agent 分类、逐条写入及拒绝后同轮重试隔离，不调用外部模型。
"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from meta_agent.memory.schemas import HEALTH_TOOL, TOOL_NAME, PreferenceError
from tests.helpers.runtime import answers, request, runtime
from tests.test_health_statements import claim
from tests.test_patient_health_memory import S, read_memory, receipt, save, talk
from tests.test_patient_memory import activate, preference
from tests.test_single_agent import tool_call


@pytest.mark.parametrize(
    ("text", "kind", "topic"),
    [
        ("我早上爱出去遛弯", "routine", "activity"),
        ("我每天下午喝一杯牛奶", "routine", "diet"),
        ("从今天起打算每天散步", "goal", "activity"),
        ("饭后总要眯会儿", "routine", "sleep"),
        ("我上夜班时习惯用耳塞", "routine", "other"),
        ("我对某种花粉有反应", "allergy", "allergy"),
    ],
)
def test_agent_controls_topic_and_eligibility_without_a_vocabulary(text, kind, topic):
    query = f"{text}。家人今天来看我。"
    saved = claim(query, kind, text, topic=topic)
    assert saved.statement.rstrip("。") == text and saved.topic == topic
    with pytest.raises(PreferenceError, match="patient_statement_required"):
        claim(query, kind, text, topic=topic, basis="ineligible")


@pytest.mark.parametrize(
    ("kind", "topic"),
    [
        ("medication", "condition"),
        ("routine", "medication"),
        ("symptom", "sleep"),
        ("goal", "allergy"),
    ],
)
def test_inconsistent_agent_fields_cannot_bypass_review(kind, topic):
    with pytest.raises(PreferenceError, match="statement_kind_mismatch"):
        claim("我每天服用降压药", kind, topic=topic)


def test_failed_tool_closes_for_turn_even_if_model_rewrites_arguments(monkeypatch):
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            repository = c.patient_memory.health.repository
            write = AsyncMock(wraps=repository.apply_with_result)
            monkeypatch.setattr(repository, "apply_with_result", write)
            fact = "我每天下午喝一杯牛奶。"
            model = activate(
                c,
                [
                    save("每天下午喝一杯牛奶。", topic="diet", eligible=False),
                    save(fact, topic="diet", call_id="rewritten"),
                    tool_call(TOOL_NAME, preference(), call_id="style"),
                    AIMessage("[[memory_result]]"),
                ],
            )
            run = await c.application.execute(request(fact + "以后请简短回答。", scope=S))
            assert run.record.status == "succeeded"
            assert HEALTH_TOOL in model.seen_tools[0]
            assert all(
                HEALTH_TOOL not in tools and TOOL_NAME in tools for tools in model.seen_tools[1:]
            )
            results = [
                json.loads(m.content)["code"]
                for m in model.seen[-1]
                if isinstance(m, ToolMessage) and m.name == HEALTH_TOOL
            ]
            assert results == ["patient_statement_required", "memory_retry_blocked"]
            write.assert_not_awaited()
            assert answers(run.record).removeprefix("[Answer:]") == "明白了。"
            assert not run.context.memory_attempts and not run.context.memory_receipts
            again = await talk(c, fact, "new-run", save(fact, topic="diet"))
            assert receipt(again)["code"] == "saved"
            write.assert_awaited_once()
            read = await talk(c, "我的饮食习惯？", "read", read_memory("habits"))
            assert fact in read.seen[-1][0].content

    asyncio.run(check())


def test_parallel_duplicate_is_reserved_before_first_write_and_other_fact_succeeds(monkeypatch):
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            repository = c.patient_memory.health.repository
            write = AsyncMock(wraps=repository.apply_with_result)
            monkeypatch.setattr(repository, "apply_with_result", write)
            walk, milk = "我每天早上遛弯。", "下午都喝杯奶。"
            calls = [
                save(walk),
                save(walk[:-1], call_id="duplicate"),
                save(milk, topic="diet", call_id="diet"),
            ]
            model = activate(
                c,
                [
                    AIMessage("", tool_calls=[item.tool_calls[0] for item in calls]),
                    AIMessage("[[memory_result]]"),
                ],
            )
            run = await c.application.execute(request(walk + milk, scope=S))
            codes = [
                json.loads(m.content)["code"]
                for m in model.seen[-1]
                if isinstance(m, ToolMessage) and m.name == HEALTH_TOOL
            ]
            assert sorted(codes) == ["memory_retry_blocked", "saved", "saved"]
            assert write.await_count == 2
            text = answers(run.record)
            assert text.removeprefix("[Answer:]") == "明白了。"
            assert HEALTH_TOOL not in model.seen_tools[-1]

    asyncio.run(check())
