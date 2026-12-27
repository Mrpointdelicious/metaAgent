"""
创建日期：2026-12-25
文件功能：为直接解读和出图后解读提供统一的表达偏好与本人自述。
"""

from collections.abc import Callable

from meta_agent.medical_tools.registry import PATIENT_ENDPOINTS
from meta_agent.memory.schemas import ordinary_patient_scope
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
    if memory_service and memory_service.health:
        block = await memory_service.health.model_context(
            ctx,
            report_mode="generate_and_interpret" if generated else "direct",
            fits=lambda block: estimate(styled + block) <= budget,
        )
        if block:
            private_blocks.append(block)
            styled += block
    return styled
