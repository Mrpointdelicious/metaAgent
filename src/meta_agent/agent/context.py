"""
创建日期：2026-10-05
文件功能：压缩患者上下文，保留工具消息配对并检查证据时效。
"""

import json
from typing import Any

from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage, messages_to_dict

from meta_agent.archive.trace import active, capture
from meta_agent.context.budget import estimate_tokens
from meta_agent.prompts.registry import load_template

# 兼容旧调用方直接导入，子代理运行时按配置选版。
BASIC_COMMAND_SYSTEM_PROMPT = load_template("basic_command").text


def compact_result(body: dict, budget: int) -> dict:
    """Keep an explicit truncation marker; full data remains in the evidence store."""
    omitted = False

    def shrink(value: Any, text_limit: int | None, list_limit: int | None):
        nonlocal omitted
        if isinstance(value, str) and text_limit is not None and len(value) > text_limit:
            omitted = True
            return value[:text_limit] + "（摘要截断，可缩小查询范围获取更多内容）"
        if isinstance(value, list):
            if list_limit is not None and len(value) > list_limit:
                omitted = True
            return [shrink(x, text_limit, list_limit) for x in value[:list_limit]]
        if isinstance(value, dict):
            return {
                k: shrink(
                    "报告已生成，请查看报告卡片。"
                    if isinstance(v, str) and "access_grant=" in v
                    else v,
                    text_limit,
                    list_limit,
                )
                for k, v in value.items()
                if k
                not in {
                    "display_name_private",
                    "phone",
                    "password",
                    "identity_context_token",
                    "access_grant",
                    "system_context",
                }
            }
        return value

    for text_limit, list_limit in [
        (None, None),
        (1600, 10),
        (800, 5),
        (400, 3),
        (200, 2),
        (100, 1),
    ]:
        result = shrink(body, text_limit, list_limit)
        if omitted:
            result["context_truncated"] = True
        if estimate_tokens(result) <= budget:
            return result
    return {
        "tool_name": body.get("tool_name"),
        "status": body.get("status"),
        "evidence_id": body.get("evidence_id"),
        "context_truncated": True,
        "patient_message": "查询结果过大，请减少page_size或缩小范围后重查。",
    }


def turn_groups(messages: list[BaseMessage]) -> list[list[BaseMessage]]:
    groups: list[list[BaseMessage]] = []
    for message in messages:
        if isinstance(message, HumanMessage) or not groups:
            groups.append([])
        groups[-1].append(message)
    return groups


def bounded_history(messages: list[BaseMessage], budget: int) -> list[BaseMessage]:
    all_groups = turn_groups(messages)
    groups = all_groups[-6:]
    while (
        len(groups) > 1
        and estimate_tokens(messages_to_dict([m for g in groups for m in g])) > budget
    ):
        groups.pop(0)
    result = [m for group in groups for m in group]
    if active() and len(messages) > len(result):
        capture(
            "transform",
            stage="bounded_history",
            before_count=len(messages),
            after_count=len(result),
            token_budget=budget,
            dropped_groups=[
                {
                    "index": i,
                    "count": len(g),
                    "reason": "max_turns" if i < len(all_groups) - 6 else "token_budget",
                }
                for i, g in enumerate(all_groups[: len(all_groups) - len(groups)])
            ],
        )
    return result


async def fresh_history(messages: list[BaseMessage], ctx) -> list[BaseMessage]:
    for index, message in enumerate(messages):
        if not isinstance(message, ToolMessage) or not isinstance(message.content, str):
            continue
        try:
            payload = json.loads(message.content)
        except (TypeError, ValueError):
            continue
        if (
            isinstance(payload, dict)
            and payload.get("tool_name") == "search_knowledge"
            and (payload.get("data") or {}).get("retrieval_trace_id")
        ):
            # Publication or qualification can change before the next conversational turn.
            # A live Store TTL is not proof that the source remains published.
            capture(
                "transform",
                stage="history_replacement",
                index=index,
                evidence_id=payload.get("evidence_id"),
                reason="publication_recheck",
            )
            message.content = json.dumps(
                {
                    "tool_name": "search_knowledge",
                    "status": "expired",
                    "patient_message": "旧知识结果须按当前发布重新检索，不能直接作为本轮证据。",
                },
                ensure_ascii=False,
            )
            continue
        eid = payload.get("evidence_id") if isinstance(payload, dict) else None
        if eid and await ctx.repository.evidence(ctx.scope.scope_hash, eid) is None:
            capture(
                "transform",
                stage="history_replacement",
                index=index,
                evidence_id=eid,
                reason="expired",
            )
            message.content = json.dumps(
                {
                    "tool_name": payload.get("tool_name"),
                    "status": "expired",
                    "patient_message": "该查询证据已过期，请重新查询；旧记录不能作为当前事实。",
                },
                ensure_ascii=False,
            )
    return bounded_history(messages, ctx.settings.agent_history_tokens)
