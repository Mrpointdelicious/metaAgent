"""
创建日期：2026-12-25
文件功能：为直接解读和出图后解读提供统一的表达偏好与本人自述。
"""

import json
from collections.abc import Callable

from meta_agent.archive.trace import capture, protect
from meta_agent.medical_tools.registry import PATIENT_ENDPOINTS
from meta_agent.memory.health_service import ReportRecall
from meta_agent.memory.schemas import HEALTH_TOOL, memory_enabled, ordinary_patient_scope
from meta_agent.prompts.registry import load_template

ANALYSIS_TOOLS = frozenset(name for name in PATIENT_ENDPOINTS if name.endswith("_analysis"))


def has_report_analysis(ctx) -> bool:
    return (
        ordinary_patient_scope(ctx.scope)
        and ctx.record.metrics.get("branch", "default") == "default"
        and any(
            task.outputs.get("tool_name") in ANALYSIS_TOOLS
            and task.status in {"succeeded", "partial"}
            for task in ctx.record.results.values()
        )
    )


def _trace_recall(recall: ReportRecall, generated: bool, *, over_budget: bool = False):
    count = len(recall.items)
    capture(
        "context.memory",
        phase="report",
        mode="generate_and_interpret" if generated else "direct",
        source=recall.source,
        read_status="budget_exceeded" if over_budget else recall.status,
        reason="context_budget" if over_budget else recall.reason,
        recalled_count=count,
        injected_count=0 if over_budget else count,
        included=not over_budget and bool(count),
        _state="metadata_only",
        _reason="patient_health_memory",
    )


async def with_report_context(
    ctx,
    memory_service,
    prompt: str,
    private_blocks: list[str],
    estimate: Callable[[str], int],
    *,
    generated: bool,
) -> str:
    """只用剩余上下文预算，优先保留原始证据，私有块沿用模型归档脱敏。"""
    budget = ctx.settings.model_context_tokens - ctx.settings.planner_max_tokens
    styled = prompt + "\n" + load_template("patient_report_style").text
    fits = estimate(styled) <= budget
    # 主 Agent 已提供本轮提问和表达偏好。只复用预算裁剪后仍在模型输入中的自述。
    if ctx.health_session and any(
        block.startswith("\n<patient_health_memory>") and block in prompt
        for block in private_blocks
    ):
        existing = ReportRecall("reused", "main_context", ctx.health_session.report_items)
        _trace_recall(existing, generated)
        return styled if fits else prompt
    if not fits:
        _trace_recall(ReportRecall("skipped"), generated, over_budget=True)
        return prompt
    if not (memory_service and memory_service.health and memory_enabled(ctx, HEALTH_TOOL)):
        _trace_recall(ReportRecall("skipped", reason="disabled_or_denied"), generated)
        return styled

    recall = await memory_service.health.report_items(ctx)
    if recall.items:
        data = json.dumps(recall.items, ensure_ascii=False, separators=(",", ":"))
        block = "\n<本人自述>" + data.replace("<", "\\u003c") + "</本人自述>"
        if estimate(styled + block) > budget:
            _trace_recall(recall, generated, over_budget=True)
            return styled
        protect(block)
        private_blocks.append(block)
        styled += block
    _trace_recall(recall, generated)
    return styled
