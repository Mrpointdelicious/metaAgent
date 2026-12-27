"""P0 工作窗口使用同会话快照和完整轮次，不额外调用模型。"""

import asyncio
import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_to_dict

from meta_agent.agent.context import (
    bounded_history,
    compact_result,
    fit_tool_results,
    fresh_history,
)
from meta_agent.context.budget import estimate_tokens
from tests.helpers.integration import context
from tests.helpers.runtime import request, runtime
from tests.test_patient_memory import SCOPE, activate
from tests.test_single_agent import tool_call


def cost(messages):
    return estimate_tokens(messages_to_dict(messages))


def test_multi_turn_keeps_early_text_without_replaying_previous_tool_calls():
    async def check():
        async with runtime() as (c, _):
            for number in range(8):
                model = activate(c, [AIMessage(content=f"已回答第{number}个问题")])
                run = await c.application.execute(
                    request(f"第{number}个问题", f"request-{number}", scope=SCOPE)
                )
                assert run.record.status == "succeeded"
                assert len(model.seen) == 1
            assert [m.content for m in model.seen[0] if isinstance(m, HumanMessage)] == [
                f"第{n}个问题" for n in range(8)
            ]
            ids = [m.id for m in model.seen[0] if isinstance(m, HumanMessage)]
            assert ids == [t["turn_id"] for t in run.context.memory.turns]

    asyncio.run(check())


def test_snapshot_rebuilds_missing_pairs_and_preserves_only_current_valid_tool_chain():
    async def check():
        async with runtime() as (c, _):
            ctx = context(c, "第九问", scope=SCOPE)
            ctx.memory.turns = [
                {"turn_id": f"t{i}", "user": "重复提问", "assistant": f"回答{i}"} for i in range(8)
            ]
            latest = [
                HumanMessage(content="重复提问", id="t7"),
                tool_call("get_patient_profile", call_id="profile"),
                ToolMessage("不再需要的档案", tool_call_id="profile", name="get_patient_profile"),
                tool_call("read_patient_memory", call_id="read"),
                ToolMessage("旧记忆", tool_call_id="read", name="read_patient_memory"),
                tool_call("get_patient_consultation", call_id="clinical"),
                ToolMessage(
                    json.dumps({"evidence_id": "expired", "data": "x" * 110000}),
                    tool_call_id="clinical",
                ),
                AIMessage(content="回答7"),
            ]
            recent = [
                HumanMessage(content="重复提问", id="t6"),
                AIMessage(content="旧草稿"),
                *latest,
            ]
            assert cost(latest) > ctx.settings.agent_history_tokens
            result = await fresh_history(recent, ctx, patient_history=True, has_profile=True)
            assert cost(latest) > ctx.settings.agent_history_tokens  # 不改动原始回执
            assert [m.content for m in result if isinstance(m, AIMessage) and m.content] == [
                f"回答{i}" for i in range(8)
            ]
            assert [m.tool_call_id for m in result if isinstance(m, ToolMessage)] == ["clinical"]
            assert json.loads(result[-2].content)["status"] == "expired"
            assert "旧记忆" not in str(result) and "不再需要的档案" not in str(result)
            assert "旧草稿" not in str(result)
            ctx.record.metrics["branch"] = "consultation_room"
            assert await fresh_history([], ctx, patient_history=True) == []

    asyncio.run(check())


def test_trim_whole_turns_and_protect_active_pair_even_when_over_history_budget():
    old = [HumanMessage("旧问题"), AIMessage("旧回答")]
    latest = [HumanMessage("上一问"), AIMessage("上一答")]
    current = [
        HumanMessage("当前问"),
        tool_call("search_knowledge"),
        ToolMessage("长" * 4000, tool_call_id="call-1"),
    ]
    messages = [*old, *latest, *current]
    assert bounded_history(messages, cost(latest), separate_current=True) == [*latest, *current]
    assert bounded_history(messages, 100, fits=lambda seq: False) == current
    assert bounded_history(messages, cost([*latest, *current])) == [*latest, *current]


def test_large_tool_fits_32k_but_shrinks_only_the_model_copy_in_small_window():
    async def check():
        async with runtime() as (c, _):
            settings = c.settings
            assert settings.agent_tool_output_tokens == settings.agent_history_tokens == 32768
            body = {
                "tool_name": "get_patient_consultation",
                "status": "succeeded",
                "data": {"note": "x" * 60000},
                "evidence_id": "e1",
            }
            assert compact_result(body, settings.agent_tool_output_tokens) == body
            messages = [
                HumanMessage("当前问"),
                tool_call(body["tool_name"]),
                ToolMessage(json.dumps(body), tool_call_id="call-1"),
            ]
            projected = fit_tool_results(messages, 2000, cost)
            assert cost(projected) <= 2000
            compact = json.loads(projected[-1].content)
            assert compact["context_truncated"] and compact["evidence_id"] == "e1"
            assert projected[-1].tool_call_id == "call-1"
            assert json.loads(messages[-1].content) == body

    asyncio.run(check())
