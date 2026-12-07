"""
创建日期：2026-12-07
文件功能：会话级患者基本信息快照：首轮取数、缓存、失败降级与提示词读取。

设计约束：
- 同一会话只取一次；后续轮次直接读 memory.variables，不再调用患者信息 API；
- 取数失败只降级，不阻断会话；失败结果负缓存 60 秒；
- metrics 只记录状态/来源/字段数，不记录患者原始值。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from meta_agent.contracts import DomainError
from meta_agent.domains.patient_basic import PatientBasic, from_profile_tool

if TYPE_CHECKING:
    from meta_agent.application.context import RunContext

logger = logging.getLogger(__name__)

PATIENT_BASIC_KEY = "patient_basic"
NEGATIVE_RETRY_SECONDS = 60


async def ensure_patient_basic(
    ctx: RunContext,
    fetch: Callable[[], Awaitable[PatientBasic]],
    *,
    now: float | None = None,
) -> PatientBasic | None:
    """读取或建立会话级患者基本信息快照。

    `fetch` 由调用方提供：默认患者 Agent 用 v2 `get_patient_profile`，
    问诊房间/AI 问诊用 webyun 病历接口。这样 application 层不反向依赖 flows。
    """
    if not ctx.settings.patient_basic_enabled:
        _record(ctx, "disabled", None, now if now is not None else time.time())
        return None

    current = now if now is not None else time.time()
    cached = PatientBasic.from_state(ctx.memory.get_variable(PATIENT_BASIC_KEY))
    if cached is not None and cached.is_fresh(
        now=current, ttl_seconds=ctx.settings.patient_basic_ttl_seconds
    ):
        ctx.patient_basic = cached
        _record(ctx, "cached", cached, current)
        return cached
    if cached is not None and not cached.can_retry(now=current):
        ctx.patient_basic = cached
        _record(ctx, "negative_cache", cached, current)
        return cached

    try:
        async with asyncio.timeout(ctx.settings.patient_basic_timeout_seconds):
            basic = await fetch()
    except Exception as exc:  # 取数失败只降级，不能阻断会话。
        logger.warning(
            "patient basic load failed",
            extra={
                "event_type": "patient_basic_load_failed",
                "run_id": getattr(ctx.record, "run_id", ""),
                "fields": {"error": type(exc).__name__},
            },
        )
        basic = PatientBasic(status="unavailable", retry_at=current + NEGATIVE_RETRY_SECONDS)

    if basic.status == "loaded":
        basic = replace(basic, fetched_at=current, retry_at=0.0)
    elif basic.status == "unavailable" and basic.retry_at <= current:
        basic = replace(basic, retry_at=current + NEGATIVE_RETRY_SECONDS)

    if basic.status != "skipped":
        ctx.memory.set_variable(PATIENT_BASIC_KEY, basic.to_state())
    ctx.patient_basic = basic
    _record(ctx, basic.status, basic, current)
    return basic


async def ensure_scoped_patient_basic(
    ctx: RunContext,
    fallback: Callable[[], Awaitable[PatientBasic]],
) -> PatientBasic | None:
    """患者 v2 身份可用时优先走 get_patient_profile，否则走调用方的 webyun 读取。

    问诊房间和 AI 问诊既可能带 v2 患者身份，也可能只有 patientphone：
    前者更可信，优先用；后者回退到 webyun 病历接口。
    """
    if getattr(ctx.scope, "has_patient", False):
        return await ensure_patient_basic(ctx, lambda: load_v2_profile(ctx))
    return await ensure_patient_basic(ctx, fallback)


def remember_patient_basic(
    ctx: RunContext,
    basic: PatientBasic,
    *,
    now: float | None = None,
) -> PatientBasic:
    """把已有的患者基本信息写入会话快照（如病历填写已取到全量数据时复用）。"""
    current = now if now is not None else time.time()
    stamped = replace(basic, fetched_at=current)
    if stamped.status == "loaded":
        ctx.memory.set_variable(PATIENT_BASIC_KEY, stamped.to_state())
    ctx.patient_basic = stamped
    _record(ctx, stamped.status, stamped, current)
    return stamped


async def load_v2_profile(ctx: RunContext) -> PatientBasic:
    """通过 v2 get_patient_profile 读取一次患者档案，并保存证据。"""
    body = await ctx.call("get_patient_profile", {})
    if (
        not isinstance(body, dict)
        or body.get("tool_name") != "get_patient_profile"
        or body.get("contract_version") != "2.0.0"
    ):
        raise DomainError("invalid_contract", "患者档案接口返回格式不正确。", outcome="unavailable")
    basic = from_profile_tool(
        body, sex_codes=getattr(ctx.settings, "patient_basic_sex_codes", None)
    )
    if basic.status != "loaded":
        return basic
    try:
        evidence = await ctx.repository.save_evidence(
            ctx.scope.scope_hash,
            "get_patient_profile",
            ctx.record.request_id,
            body,
            body["contract_version"],
        )
    except Exception:
        logger.warning(
            "patient basic evidence save failed",
            extra={
                "event_type": "patient_basic_evidence_failed",
                "run_id": getattr(ctx.record, "run_id", ""),
            },
        )
        return basic
    return replace(basic, evidence_id=evidence.evidence_id)


def patient_basic_prompt(
    ctx: RunContext,
    audience: Literal["patient", "clinician"] = "patient",
) -> str:
    """返回注入 system prompt 的固定块；没有快照时返回空串。"""
    basic = getattr(ctx, "patient_basic", None)
    if not isinstance(basic, PatientBasic):
        return ""
    max_chars = int(getattr(ctx.settings, "patient_basic_max_chars", 700))
    return basic.prompt_block(audience, max_fact_chars=max_chars)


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
    "ensure_scoped_patient_basic",
    "load_v2_profile",
    "patient_basic_prompt",
    "remember_patient_basic",
]
