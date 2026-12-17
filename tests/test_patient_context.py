"""
创建日期：2026-12-07
文件功能：验证默认患者 Agent 的会话级患者基本信息快照缓存、降级与提示词读取。
"""

import asyncio
from types import SimpleNamespace

from meta_agent.agent.role_context import model_context
from meta_agent.application.patient_context import (
    PATIENT_BASIC_KEY,
    ensure_patient_basic,
    patient_basic_prompt,
    remember_patient_basic,
)
from meta_agent.contracts import ConversationState
from meta_agent.domains.patient_basic import SOURCE_PROJECT_PROFILE, PatientBasic
from meta_agent.roles import ROLE_AGENTS


def make_ctx(*, enabled: bool = True, ttl: int = 300, timeout: float = 3.0):
    return SimpleNamespace(
        settings=SimpleNamespace(
            patient_basic_enabled=enabled,
            patient_basic_ttl_seconds=ttl,
            patient_basic_timeout_seconds=timeout,
        ),
        memory=ConversationState(),
        record=SimpleNamespace(metrics={}, run_id="run_test"),
        patient_basic=None,
    )


def test_first_turn_fetches_once_and_second_turn_reads_cache() -> None:
    ctx = make_ctx()
    calls = 0

    async def fetch() -> PatientBasic:
        nonlocal calls
        calls += 1
        return PatientBasic(status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"sex": "男"})

    first = asyncio.run(ensure_patient_basic(ctx, fetch, now=100.0))
    second = asyncio.run(ensure_patient_basic(ctx, fetch, now=200.0))

    assert calls == 1
    assert first is not None and first.facts["sex"] == "男"
    assert second == first
    assert ctx.record.metrics["patient_basic_status"] == "cached"
    state = ctx.memory.get_variable(PATIENT_BASIC_KEY)
    assert state["facts"]["sex"] == "男"
    assert state["fetched_at"] == 100.0


def test_expired_snapshot_is_refetched() -> None:
    ctx = make_ctx(ttl=60)
    calls = 0

    async def fetch() -> PatientBasic:
        nonlocal calls
        calls += 1
        return PatientBasic(
            status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"age": str(calls)}
        )

    asyncio.run(ensure_patient_basic(ctx, fetch, now=100.0))
    asyncio.run(ensure_patient_basic(ctx, fetch, now=200.0))

    assert calls == 2
    assert ctx.patient_basic.facts["age"] == "2"


def test_disabled_flag_skips_fetch() -> None:
    ctx = make_ctx(enabled=False)
    calls = 0

    async def fetch() -> PatientBasic:
        nonlocal calls
        calls += 1
        return PatientBasic(status="loaded", facts={"sex": "男"})

    result = asyncio.run(ensure_patient_basic(ctx, fetch, now=100.0))

    assert result is None
    assert calls == 0
    assert ctx.patient_basic is None
    assert ctx.record.metrics["patient_basic_status"] == "disabled"


def test_failure_is_negative_cached_and_does_not_raise() -> None:
    ctx = make_ctx()
    calls = 0

    async def fail() -> PatientBasic:
        nonlocal calls
        calls += 1
        raise RuntimeError("upstream down")

    first = asyncio.run(ensure_patient_basic(ctx, fail, now=100.0))
    second = asyncio.run(ensure_patient_basic(ctx, fail, now=120.0))
    third = asyncio.run(ensure_patient_basic(ctx, fail, now=200.0))

    assert first is not None and first.status == "unavailable"
    assert second is not None and second.status == "unavailable"
    assert third is not None and third.status == "unavailable"
    assert calls == 2
    assert ctx.record.metrics["patient_basic_status"] in {"negative_cache", "unavailable"}
    state = ctx.memory.get_variable(PATIENT_BASIC_KEY)
    assert state["status"] == "unavailable"
    assert state["retry_at"] > 0


def test_timeout_is_degraded_to_unavailable() -> None:
    ctx = make_ctx(timeout=0.01)

    async def slow() -> PatientBasic:
        await asyncio.sleep(0.05)
        return PatientBasic(status="loaded", facts={"sex": "男"})

    result = asyncio.run(ensure_patient_basic(ctx, slow, now=100.0))

    assert result is not None
    assert result.status == "unavailable"
    assert result.retry_at == 160.0


def test_skipped_result_is_not_persisted() -> None:
    ctx = make_ctx()

    async def skip() -> PatientBasic:
        return PatientBasic(status="skipped")

    result = asyncio.run(ensure_patient_basic(ctx, skip, now=100.0))

    assert result is not None and result.status == "skipped"
    assert ctx.memory.get_variable(PATIENT_BASIC_KEY) is None
    assert ctx.patient_basic.status == "skipped"


def test_remember_patient_basic_stamps_and_persists_loaded_snapshot() -> None:
    ctx = make_ctx()
    basic = PatientBasic(status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"sex": "女"})

    stamped = remember_patient_basic(ctx, basic, now=50.0)

    assert stamped.fetched_at == 50.0
    state = ctx.memory.get_variable(PATIENT_BASIC_KEY)
    assert state["fetched_at"] == 50.0
    assert state["facts"]["sex"] == "女"


def test_patient_basic_prompt_returns_empty_without_snapshot_and_block_with_snapshot() -> None:
    ctx = make_ctx()
    ctx.settings.patient_basic_max_chars = 700

    assert patient_basic_prompt(ctx) == ""

    ctx.patient_basic = PatientBasic(
        status="loaded",
        source=SOURCE_PROJECT_PROFILE,
        facts={"sex": "男", "age": "70"},
    )
    prompt = patient_basic_prompt(ctx)

    assert "- 性别：男" in prompt
    assert "- 年龄：70岁" in prompt


def test_model_context_injects_patient_block() -> None:
    ctx = SimpleNamespace(
        profile=ROLE_AGENTS.for_role("patient"),
        settings=SimpleNamespace(
            agent_history_tokens=8000,
            patient_basic_max_chars=700,
            agent_system_prompt="",
        ),
        system_prompt="",
        patient_basic=PatientBasic(
            status="loaded",
            source=SOURCE_PROJECT_PROFILE,
            facts={"sex": "男", "age": "68"},
        ),
        scope=SimpleNamespace(identity_note=None, resource_grant=None),
    )

    prompt, history = asyncio.run(model_context(ctx, [], None))

    assert "【患者基本信息" in prompt
    assert "- 性别：男" in prompt
    assert "- 年龄：68岁" in prompt
    assert history == []
