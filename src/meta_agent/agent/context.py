"""
创建日期：2026-10-05
文件功能：压缩患者上下文，保留工具消息配对并检查证据时效。
"""

import json
from collections.abc import Callable
from typing import Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
    messages_to_dict,
)

from meta_agent.archive.trace import active, capture
from meta_agent.context.budget import estimate_tokens
from meta_agent.memory.context import project_preference_history
from meta_agent.memory.schemas import ordinary_patient_scope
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


def bounded_history(
    messages: list[BaseMessage],
    budget: int,
    *,
    fits: Callable[[list[BaseMessage]], bool] | None = None,
    separate_current: bool = False,
) -> list[BaseMessage]:
    """在预算内保留连续的最近整轮。最后一组（可能是正在执行的工具链）不拆分。"""
    groups = turn_groups(messages)
    if len(groups) < 2:
        return messages

    def within(candidate):
        if fits is not None:
            return fits(candidate)
        prior = candidate[: -len(groups[-1])] if separate_current else candidate
        return estimate_tokens(messages_to_dict(prior)) <= budget

    if within(messages):
        return messages
    # 对轮次边界二分，避免长会话反复序列化全部历史。
    low, high = 1, len(groups) - 1
    while low < high:
        mid = (low + high) // 2
        if within([m for group in groups[mid:] for m in group]):
            high = mid
        else:
            low = mid + 1
    result = [m for group in groups[low:] for m in group]
    if active():
        capture(
            "transform",
            stage="bounded_history",
            before_count=len(messages),
            after_count=len(result),
            token_budget=budget,
            dropped_groups=[
                {
                    "index": i,
                    "count": len(group),
                    "reason": "model_budget" if fits else "token_budget",
                }
                for i, group in enumerate(groups[:low])
            ],
        )
    return result


def fit_tool_results(messages, limit, estimate):
    """历史已让出空间后，只缩小本轮通用工具的模型副本，保留调用配对与证据引用。"""
    projected = list(messages)
    size = estimate(projected)
    candidates = sorted(
        (
            (len(m.content), i)
            for i, m in enumerate(messages)
            if isinstance(m, ToolMessage) and isinstance(m.content, str)
        ),
        reverse=True,
    )
    for _, i in candidates:
        if size <= limit:
            break
        message = messages[i]
        try:
            body = json.loads(message.content)
        except ValueError:
            continue
        if not isinstance(body, dict) or not body.get("tool_name") or not body.get("evidence_id"):
            continue
        target = max(0, estimate_tokens(body) - (size - limit))
        compact = compact_result(body, target)
        text = json.dumps(compact, ensure_ascii=False)
        if len(text) >= len(message.content):
            continue
        projected[i] = message.model_copy(update={"content": text})
        size = estimate(projected)
        capture(
            "transform",
            stage="tool_context_fit",
            evidence_id=body["evidence_id"],
            token_budget=target,
            truncated=True,
        )
    return projected


async def _snapshot_history(messages, ctx):
    """只使用已通过 M1 版本校验的同会话快照。近期保留工具配对，较早轮使用已交付文本。"""
    turns = ctx.memory.turns
    if (
        not turns
        or not ordinary_patient_scope(ctx.scope)
        or ctx.record.metrics.get("branch", "default") != "default"
    ):
        return await _refresh_evidence(messages, ctx)
    # 刚结束的一轮保留完整工具引用。更早的对话只需本人的问题与已交付回答。
    groups = turn_groups(messages)
    latest = groups[-1] if groups else []
    result = []
    for turn in turns:
        if not turn.get("user") or not turn.get("assistant"):
            continue
        if (
            turn is turns[-1]
            and latest
            and isinstance(latest[0], HumanMessage)
            and latest[0].id
            and latest[0].id == turn.get("turn_id")
        ):
            latest = await _refresh_evidence(latest, ctx)
            if estimate_tokens(messages_to_dict(latest)) <= ctx.settings.agent_history_tokens:
                result.extend(latest)
                continue
        result.extend(
            [
                HumanMessage(content=turn["user"], id=turn.get("turn_id")),
                AIMessage(content=turn["assistant"]),
            ]
        )
    if active():
        capture(
            "transform",
            stage="snapshot_history",
            snapshot_turns=len(turns),
            prior_groups=len(groups),
            projected_count=len(result),
        )
    return result


async def fresh_history(
    messages: list[BaseMessage], ctx, *, patient_history=False, has_profile=False
) -> list[BaseMessage]:
    if patient_history:
        messages = project_preference_history(
            messages, hide_past_profile=has_profile, completed=True
        )
        messages = await _snapshot_history(messages, ctx)
    else:
        messages = await _refresh_evidence(messages, ctx)
    return bounded_history(messages, ctx.settings.agent_history_tokens)


async def _refresh_evidence(messages: list[BaseMessage], ctx) -> list[BaseMessage]:
    """先替换失效回执再计算预算，避免旧大结果挤掉可用历史。"""
    messages = list(messages)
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
            content = json.dumps(
                {
                    "tool_name": "search_knowledge",
                    "status": "expired",
                    "patient_message": "旧知识结果须按当前发布重新检索，不能直接作为本轮证据。",
                },
                ensure_ascii=False,
            )
            messages[index] = message.model_copy(update={"content": content})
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
            content = json.dumps(
                {
                    "tool_name": payload.get("tool_name"),
                    "status": "expired",
                    "patient_message": "该查询证据已过期，请重新查询；旧记录不能作为当前事实。",
                },
                ensure_ascii=False,
            )
            messages[index] = message.model_copy(update={"content": content})
    return messages
