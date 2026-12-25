"""
创建日期：2026-12-24
文件功能：普通患者报告的终态交付，解读的事实依据限于同一份已核验报告的可见文字。
"""

import asyncio
import logging

from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage

from meta_agent.agent.report_context import with_report_context
from meta_agent.application.composer import safe_text
from meta_agent.archive.model import invoke_agent_model
from meta_agent.archive.trace import capture
from meta_agent.context.budget import estimate_tokens
from meta_agent.contracts import TaskResult
from meta_agent.medical_tools.registry import PATIENT_ENDPOINTS
from meta_agent.memory.schemas import ordinary_patient_scope
from meta_agent.prompts.registry import PromptBundle, load_template

logger = logging.getLogger(__name__)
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


async def _interpret(request, handler, task: TaskResult, memory_service) -> str:
    ctx = request.runtime.context
    text = await _visible_text(ctx, task)
    if not text:
        return ""
    template = load_template("patient_report_interpretation")
    private_blocks = []
    text_tokens = estimate_tokens(text)
    prompt = await with_report_context(
        ctx,
        memory_service,
        template.text,
        private_blocks,
        lambda value: estimate_tokens(value) + text_tokens,
        generated=True,
    )
    estimate = estimate_tokens(prompt) + text_tokens
    if estimate + ctx.settings.planner_max_tokens > ctx.settings.model_context_tokens:
        return ""
    await ctx.llm_budget.take()
    ctx.record.metrics.setdefault("agent_context_estimated_tokens", []).append(estimate)
    messages = [HumanMessage(content=text)]
    seq = capture(
        "context.built",
        _prompt_bundle=PromptBundle(
            template,
            extra=load_template("patient_report_style") if prompt != template.text else None,
        ),
        before_count=len(request.messages),
        after_count=1,
        estimated_tokens=estimate,
        token_budget=ctx.settings.model_context_tokens,
        source_blocks=[
            {"kind": "report_text", "included": True, "task_id": task.task_id},
            {"kind": "dynamic_memory", "included": len(private_blocks) > 1},
        ],
    )
    response = await invoke_agent_model(
        request.override(system_prompt=prompt, messages=messages, tools=[], tool_choice=None),
        handler,
        prompt,
        messages,
        [],
        private_blocks,
        seq,
    )
    if len(response.result) != 1 or not isinstance(response.result[0], AIMessage):
        return ""
    message = response.result[0]
    ctx.record.metrics.setdefault("agent_model_steps", []).append(
        {"call": ctx.llm_budget.calls, "tools": []}
    )
    if message.usage_metadata:
        ctx.llm_budget.usage.append(dict(message.usage_metadata))
    if message.tool_calls or message.invalid_tool_calls:
        return ""
    # 只交付纯文本，报告内的控制标记不能变成前端指令。
    return safe_text(message.text.strip())


async def deliver_report(request, handler, task: TaskResult, memory_service=None) -> ModelResponse:
    ctx = request.runtime.context
    if not wants_interpretation(ctx, task.outputs.get("arguments") or {}):
        return ModelResponse(result=[AIMessage(report_notice(task.outputs["tool_name"]))])

    answer = ""
    try:
        # 留出图片交付和持久化的时间。解读失败时不重跑出图工具。
        timeout = min(ctx.remaining - 1, ctx.settings.agent_model_timeout_seconds)
        if timeout > 0:
            async with asyncio.timeout(timeout):
                answer = await _interpret(request, handler, task, memory_service)
    except Exception as exc:
        logger.warning("patient report interpretation unavailable: %s", type(exc).__name__)
    task.outputs["interpretation_status"] = "succeeded" if answer else "unavailable"
    capture(
        "transform",
        stage="report_interpretation",
        task_id=task.task_id,
        status=task.outputs["interpretation_status"],
    )
    return ModelResponse(result=[AIMessage(answer or "报告已生成，暂时无法解读，请先查看图片。")])
