"""
创建日期：2026-12-24
文件功能：普通患者报告的终态交付，解读的事实依据限于同一份已核验报告的可见文字。
"""

import json

from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.application.composer import safe_text
from meta_agent.contracts import TaskResult
from meta_agent.medical_tools.registry import PATIENT_ENDPOINTS
from meta_agent.memory.schemas import ordinary_patient_scope

REPORT_TOOLS = frozenset(name for name in PATIENT_ENDPOINTS if name.startswith("generate_"))


def report_task(ctx) -> TaskResult | None:
    """展示协议只接收一张图。始终按本轮任务顺序选同一份已验证制品。"""
    return next(
        (
            task
            for task in ctx.record.results.values()
            if task.outputs.get("tool_name") in REPORT_TOOLS
            and task.status in {"succeeded", "partial"}
            and (task.outputs.get("artifact") or {}).get("url")
        ),
        None,
    )


def wants_interpretation(ctx, args) -> bool:
    return (
        args.get("delivery") == "generate_and_interpret"
        and ordinary_patient_scope(ctx.scope)
        and ctx.record.metrics.get("branch", "default") == "default"
    )


def report_notice(tool: str) -> str:
    if "assessment" in tool:
        if "longitudinal" in tool:
            return "连续量表趋势报告已生成，请查看下方图片。"
        return "单次量表报告已生成，请查看下方图片。"
    if "longitudinal" in tool:
        return "连续训练趋势报告已生成，请查看下方图片。"
    return "单次训练报告已生成，请查看下方图片。"


async def _visible_text(ctx, task: TaskResult) -> str:
    artifact = task.outputs["artifact"]
    evidence_id = artifact["evidence_id"]
    if evidence_id not in task.evidence_ids:
        return ""
    evidence = await ctx.repository.evidence(ctx.scope.scope_hash, evidence_id)
    if (
        not evidence
        or evidence.request_id != ctx.record.request_id
        or evidence.tool_name != task.outputs["tool_name"]
    ):
        return ""
    data = evidence.payload.get("data") or {}
    text = data.get("report_text")
    if data.get("artifact_ref") != artifact["artifact_ref"] or not isinstance(text, str):
        return ""
    return text.strip() if len(text) <= 6000 else ""


async def report_messages(ctx, task: TaskResult, messages) -> list:
    """投影主 Agent 的消息副本，报告正文只替换本次已校验制品的回执。"""
    text = await _visible_text(ctx, task)
    if not text:
        return []
    current = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage))
    # 保留承接对话，移除既往工具和本轮的候选列表、内部分析及其他业务回执。
    projected = [
        m
        for m in messages[: current + 1]
        if isinstance(m, HumanMessage)
        or (isinstance(m, AIMessage) and not m.tool_calls and not m.invalid_tool_calls)
    ]
    calls = {}
    found = False
    for message in messages[current + 1 :]:
        if isinstance(message, AIMessage):
            calls.update({call["id"]: call for call in message.tool_calls})
            continue
        if not isinstance(message, ToolMessage):
            continue
        call = calls.get(message.tool_call_id)
        if not call or call["name"] != message.name:
            continue
        if message.name == task.outputs["tool_name"] and not found:
            try:
                receipt = json.loads(message.content)
            except (TypeError, ValueError):
                continue
            if receipt.get("evidence_id") != task.outputs["artifact"]["evidence_id"]:
                continue
            found = True
            args = {"delivery": "generate_and_interpret"}
            content = text
        elif found and message.name == "read_patient_memory":
            args = call["args"]
            content = message.content
        else:
            continue
        projected.extend(
            [
                AIMessage(content="", tool_calls=[{**call, "args": args}]),
                ToolMessage(content=content, name=message.name, tool_call_id=message.tool_call_id),
            ]
        )
    return projected if found else []


def finish_interpretation(task: TaskResult, response: ModelResponse | None) -> ModelResponse:
    """出图后主模型可以继续查询本人记忆，失败时保留图片，不重跑生成工具。"""
    message = response.result[0] if response and len(response.result) == 1 else None
    if isinstance(message, AIMessage) and not message.invalid_tool_calls:
        if message.tool_calls:
            return response
        if message.text.strip():
            task.outputs["interpretation_status"] = "succeeded"
            cleaned = message.model_copy(update={"content": safe_text(message.text.strip())})
            return ModelResponse(result=[cleaned])
    task.outputs["interpretation_status"] = "unavailable"
    return ModelResponse(result=[AIMessage("报告已生成，暂时无法解读，请先查看图片。")])
