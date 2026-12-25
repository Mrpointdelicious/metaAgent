"""
创建日期：2026-12-25
文件功能：为直接解读和出图后解读提供统一的表达偏好与本人自述。
"""

import json
from collections.abc import Callable

from meta_agent.archive.trace import protect
from meta_agent.medical_tools.registry import PATIENT_ENDPOINTS
from meta_agent.memory.schemas import HEALTH_TOOL, memory_enabled, ordinary_patient_scope
from meta_agent.orchestration.identity import owner_key
from meta_agent.prompts.registry import load_template

# 临时方案：两条解读路径在模型调用前共用这层上下文，待报告解读入口统一后移除。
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


def _data_block(name, value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    return f"\n<{name}>{data}</{name}>"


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
    if estimate(styled) > budget:
        return prompt

    def append_private(block):
        nonlocal styled
        if estimate(styled + block) <= budget:
            protect(block)
            private_blocks.append(block)
            styled += block

    # 普通轮已有本轮提问、风格和可能已召回的自述。出图后的独立轮只带必要信息。
    if generated:
        append_private(_data_block("本轮提问", ctx.query))
        if (
            ctx.report_style
            and memory_enabled(ctx)
            and ctx.preference_owner == owner_key(ctx.scope)
        ):
            append_private("\n" + ctx.report_style)
    elif any(block.startswith("\n<patient_health_memory>") for block in private_blocks):
        return styled

    if memory_service and memory_service.health and memory_enabled(ctx, HEALTH_TOOL):
        items = await memory_service.health.report_items(ctx)
        if items:
            append_private(_data_block("本人自述", items))
    return styled
