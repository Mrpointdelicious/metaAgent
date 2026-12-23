"""
创建日期：2026-11-23
文件功能：按选定方案构建模型上下文，敏感信息只能来自对应角色的可信范围。
"""

from dataclasses import dataclass

from langchain_core.messages import BaseMessage

from meta_agent.agent.context import bounded_history
from meta_agent.application.patient_context import patient_basic_prompt
from meta_agent.archive.trace import capture, protect
from meta_agent.memory.context import project_preference_history
from meta_agent.memory.schemas import HEALTH_TOOL, memory_enabled
from meta_agent.prompts.registry import PromptBundle, select_prompt


@dataclass(slots=True, repr=False)
class ModelContext:
    """模型本次调用的上下文，私有块仅供预算裁剪与脱敏使用。"""

    prompt: str
    history: list[BaseMessage]
    private_blocks: list[str]
    bundle: PromptBundle
    preferences: bool


async def model_context(ctx, messages, memory_service) -> ModelContext:
    profile = ctx.profile
    history = bounded_history(messages, ctx.settings.agent_history_tokens)
    private_blocks = []
    bundle = ctx.prompt_bundle or select_prompt(ctx.settings, profile.role)
    preferences = profile.role == "patient" and memory_service is not None and memory_enabled(ctx)
    prompt = bundle.render(preferences=preferences)
    if profile.role == "patient":
        if preferences:
            memory = await memory_service.model_context(ctx)
            if memory:
                private_blocks.append(memory)
                protect(memory)
            capture(
                "context.memory",
                included=bool(memory),
                _state="metadata_only",
                _reason="patient_preferences",
            )
            prompt += memory
        if memory_service and memory_enabled(ctx, HEALTH_TOOL) and memory_service.health:
            block = await memory_service.health.model_context(ctx)
            if block:
                private_blocks.append(block)
                protect(block)
                prompt += block
        # 不将旧记忆工具调用及回执带入问诊或记忆已禁用的模型输入。
        basic = patient_basic_prompt(ctx)
        # 有本轮档案快照时，不把旧查询回执作为第二份档案送给模型。
        history = project_preference_history(history, hide_past_profile=bool(basic))
        if basic:
            prompt += "\n" + basic
        if ctx.scope.identity_note:
            prompt += "\n未能确认本人患者身份：" + ctx.scope.identity_note + "。不要据此推断病史。"
    if profile.role in {"clinician", "operator"}:
        grant = ctx.scope.resource_grant
        if grant and grant.valid_for(ctx.scope):
            if profile.role == "operator":
                sections = ", ".join(sorted(grant.sections))
                prompt += f"\n已核验机构编号：{grant.hospital_id}；获准指标板块：{sections}。"
            else:
                prompt += "\n本次就诊的获准能力：" + ", ".join(sorted(grant.capabilities)) + "。"
        else:
            prompt += "\n当前没有已核验的业务资源，不能读取个人病历或受限机构指标。"
    return ModelContext(prompt, history, private_blocks, bundle, preferences)
