"""
创建日期：2026-12-07
文件功能：默认患者 Agent 的会话级患者基本信息快照与固定提示词读取。

会话保留证据引用。已有证据无效时由调用方通过 get_patient_profile 重新读取。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from meta_agent.archive.trace import capture
from meta_agent.domains.patient_basic import PatientBasic, from_profile_tool
from meta_agent.memory.schemas import ordinary_patient_scope
from meta_agent.prompts.registry import configured_template

if TYPE_CHECKING:
    from meta_agent.application.context import RunContext

logger = logging.getLogger(__name__)

PATIENT_BASIC_KEY = "patient_basic"
NEGATIVE_RETRY_SECONDS = 60


def patient_basic_allowed(ctx: RunContext) -> bool:
    """只有普通主 Agent 通过 get_patient_profile 权限检查后才绑定本轮范围。"""
    scope = ctx.scope
    client = getattr(ctx, "client", None)
    excluded = getattr(client, "excluded_tools", ())
    return (
        ctx.settings.patient_basic_enabled
        and ctx.patient_basic_scope == scope.patient_data_scope
        and scope.has_patient
        and ordinary_patient_scope(scope)
        and ctx.record.metrics.get("branch", "default") == "default"
        and (scope.allowed_tools is None or "get_patient_profile" in scope.allowed_tools)
        and "get_patient_profile" not in excluded
        and "patient.read" not in excluded
    )


def patient_salutation_allowed(ctx: RunContext) -> bool:
    """姓名仅用于当前获准的本人档案。已缓存的档案仍按本轮身份判断。"""
    scope = ctx.scope
    return (
        patient_basic_allowed(ctx)
        and scope.patient_entry
        and (
            scope.verified_patient_self
            or (
                not scope.identity_context_token
                and scope.allow_unsigned_patient_identity
                and not ctx.settings.patient_identity_require_token
            )
        )
    )


async def _restore(ctx: RunContext, current: float) -> PatientBasic | None:
    state = ctx.memory.get_variable(PATIENT_BASIC_KEY)
    if not isinstance(state, dict) or state.get("scope_hash") != ctx.scope.patient_data_scope:
        return None
    cached = PatientBasic.from_state(state)
    if cached is None or cached.patient_ref != ctx.scope.patient_ref:
        return None
    if not cached.can_retry(now=current):
        if cached.fetched_at > 0 and cached.retry_at - cached.fetched_at <= NEGATIVE_RETRY_SECONDS:
            return cached
        return None
    if patient_salutation_allowed(ctx) and not state.get("salutation_requested"):
        # 旧档案接口从未返回姓名。升级后首次读取需回源一次。
        return None
    if not cached.evidence_id or not cached.is_fresh(
        now=current, ttl_seconds=ctx.settings.patient_basic_ttl_seconds
    ):
        return None
    # 会话只保留指针。用原证据的有效期和授权范围限制快照寿命，绝不续期。
    evidence = await ctx.repository.evidence(ctx.scope.scope_hash, cached.evidence_id)
    if not evidence or evidence.tool_name != "get_patient_profile":
        return None
    basic = from_profile_tool(evidence.payload)
    if basic.status != "loaded" or (basic.patient_ref and basic.patient_ref != cached.patient_ref):
        return None
    return replace(
        cached,
        facts=basic.facts,
        salutation=basic.salutation if patient_salutation_allowed(ctx) else "",
    )


async def ensure_patient_basic(
    ctx: RunContext,
    fetch: Callable[[], Awaitable[PatientBasic]],
    *,
    now: float | None = None,
) -> PatientBasic | None:
    """读取或建立会话级患者基本信息快照。"""
    current = now if now is not None else time.time()
    ctx.patient_basic = None
    if not patient_basic_allowed(ctx):
        _record(
            ctx, "disabled" if not ctx.settings.patient_basic_enabled else "skipped", None, current
        )
        return None
    try:
        async with asyncio.timeout(ctx.settings.patient_basic_timeout_seconds) as deadline:
            cached = await _restore(ctx, current)
            capture(
                "cache.lookup",
                endpoint="get_patient_profile",
                cache_layer="patient_basic",
                hit=cached is not None,
                evidence_id=cached.evidence_id if cached else None,
            )
            if cached is not None:
                ctx.patient_basic = cached
                _record(
                    ctx,
                    "cached" if cached.status == "loaded" else "negative_cache",
                    cached,
                    current,
                )
                return cached
            ctx.profile_prefetch = deadline
            try:
                basic = await fetch()
            finally:
                ctx.profile_prefetch = None
    except Exception as exc:  # 取数失败只降级，不能阻断会话。
        logger.warning(
            "patient basic load failed",
            extra={
                "event_type": "patient_basic_load_failed",
                "run_id": getattr(ctx.record, "run_id", ""),
                "fields": {"error": type(exc).__name__},
            },
        )
        basic = PatientBasic(status="unavailable")

    return remember_patient_basic(ctx, basic, now=current)


def remember_patient_basic(
    ctx: RunContext,
    basic: PatientBasic,
    *,
    now: float | None = None,
) -> PatientBasic:
    """首次预取与显式刷新共用相同的归属校验和写入规则。"""
    if not patient_basic_allowed(ctx):
        return PatientBasic(status="skipped")
    current = now if now is not None else time.time()
    if basic.patient_ref and basic.patient_ref != ctx.scope.patient_ref:
        basic = PatientBasic(status="unavailable")
    stamped = replace(
        basic,
        patient_ref=ctx.scope.patient_ref,
        salutation=basic.salutation if patient_salutation_allowed(ctx) else "",
        fetched_at=current,
        retry_at=current + NEGATIVE_RETRY_SECONDS if basic.status == "unavailable" else 0.0,
    )
    if stamped.status != "skipped":
        state = stamped.to_state()
        state.pop("facts")
        state["scope_hash"] = ctx.scope.patient_data_scope
        if patient_salutation_allowed(ctx):
            state["salutation_requested"] = True
        ctx.memory.set_variable(PATIENT_BASIC_KEY, state)
    ctx.patient_basic = stamped
    _record(ctx, stamped.status, stamped, current)
    return stamped


def patient_basic_prompt(ctx: RunContext) -> str:
    """返回注入患者端 system prompt 的固定块；没有快照时返回空串。"""
    basic = getattr(ctx, "patient_basic", None)
    if (
        not isinstance(basic, PatientBasic)
        or not patient_basic_allowed(ctx)
        or basic.patient_ref != ctx.scope.patient_ref
        or (ctx.memory.get_variable(PATIENT_BASIC_KEY) or {}).get("scope_hash")
        != ctx.scope.patient_data_scope
    ):
        return ""
    max_chars = int(getattr(ctx.settings, "patient_basic_max_chars", 700))
    bundle = getattr(ctx, "prompt_bundle", None)
    template = (
        bundle.patient_basic if bundle else configured_template(ctx.settings, "patient_basic")
    )
    if template is None:
        return ""
    return basic.prompt_block(max_fact_chars=max_chars, template=template)


def _record(
    ctx: RunContext,
    status: str,
    basic: PatientBasic | None,
    now: float,
) -> None:
    ctx.record.metrics["patient_basic_status"] = status
    log_fields: dict[str, object] = {"status": status}
    if basic is not None:
        ctx.record.metrics["patient_basic_source"] = basic.source
        ctx.record.metrics["patient_basic_fields"] = len(basic.facts)
        ctx.record.metrics["patient_basic_missing"] = list(basic.missing)
        log_fields.update(source=basic.source, field_count=len(basic.facts))
        if basic.fetched_at:
            age_seconds = round(max(0.0, now - basic.fetched_at), 1)
            ctx.record.metrics["patient_basic_age_seconds"] = age_seconds
            log_fields["age_seconds"] = age_seconds
    logger.info(
        "patient basic resolved",
        extra={
            "event_type": "patient_basic_resolved",
            "run_id": getattr(ctx.record, "run_id", ""),
            "fields": log_fields,
        },
    )


__all__ = [
    "PATIENT_BASIC_KEY",
    "ensure_patient_basic",
    "patient_basic_allowed",
    "patient_basic_prompt",
    "remember_patient_basic",
]
