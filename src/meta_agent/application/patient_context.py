"""
创建日期：2026-12-07
文件功能：默认患者 Agent 的会话级患者基本信息快照与固定提示词读取。

数据来源只由调用方传入的 fetch 决定；当前唯一调用方是 runtime 用现有
get_patient_profile 工具读取，不在本模块实现任何患者数据访问。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from meta_agent.domains.patient_basic import PatientBasic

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
    """读取或建立会话级患者基本信息快照。"""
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


def remember_patient_basic(
    ctx: RunContext,
    basic: PatientBasic,
    *,
    now: float | None = None,
) -> PatientBasic:
    """模型显式刷新 get_patient_profile 后同步会话快照。"""
    current = now if now is not None else time.time()
    stamped = replace(basic, fetched_at=current)
    if stamped.status == "loaded":
        ctx.memory.set_variable(PATIENT_BASIC_KEY, stamped.to_state())
    ctx.patient_basic = stamped
    _record(ctx, stamped.status, stamped, current)
    return stamped


def patient_basic_prompt(ctx: RunContext) -> str:
    """返回注入患者端 system prompt 的固定块；没有快照时返回空串。"""
    basic = getattr(ctx, "patient_basic", None)
    if not isinstance(basic, PatientBasic):
        return ""
    max_chars = int(getattr(ctx.settings, "patient_basic_max_chars", 700))
    return basic.prompt_block(max_fact_chars=max_chars)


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
    "patient_basic_prompt",
    "remember_patient_basic",
]
