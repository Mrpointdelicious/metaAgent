"""
创建日期：2026-12-07
文件功能：验证会话级患者基本信息快照的缓存、降级、取数与提示词读取。
"""

import asyncio
from types import SimpleNamespace

import pytest

from meta_agent.agent.role_context import model_context
from meta_agent.application.patient_context import (
    PATIENT_BASIC_KEY,
    ensure_patient_basic,
    load_v2_profile,
    patient_basic_prompt,
    remember_patient_basic,
)
from meta_agent.contracts import ConversationState, DomainError
from meta_agent.domains.patient_basic import SOURCE_PROJECT_PROFILE, PatientBasic
from meta_agent.flows.consultation_room.medical_record import load_webyun_profile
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


def test_scoped_patient_basic_prefers_v2_when_identity_available(monkeypatch) -> None:
    import meta_agent.application.patient_context as module

    ctx = make_ctx()
    ctx.scope = SimpleNamespace(has_patient=True)
    calls: list[str] = []

    async def fake_v2(_ctx):
        calls.append("v2")
        return PatientBasic(status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"sex": "男"})

    async def fallback() -> PatientBasic:
        calls.append("webyun")
        return PatientBasic(status="loaded", source="webyun_medical_info", facts={"sex": "女"})

    monkeypatch.setattr(module, "load_v2_profile", fake_v2)

    result = asyncio.run(module.ensure_scoped_patient_basic(ctx, fallback))

    assert calls == ["v2"]
    assert result is not None and result.facts["sex"] == "男"


def test_scoped_patient_basic_falls_back_without_v2_identity(monkeypatch) -> None:
    import meta_agent.application.patient_context as module

    ctx = make_ctx()
    ctx.scope = SimpleNamespace(has_patient=False)
    calls: list[str] = []

    async def fake_v2(_ctx):
        calls.append("v2")
        return PatientBasic(status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"sex": "男"})

    async def fallback() -> PatientBasic:
        calls.append("webyun")
        return PatientBasic(status="loaded", source="webyun_medical_info", facts={"sex": "女"})

    monkeypatch.setattr(module, "load_v2_profile", fake_v2)

    result = asyncio.run(module.ensure_scoped_patient_basic(ctx, fallback))

    assert calls == ["webyun"]
    assert result is not None and result.facts["sex"] == "女"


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

    assert patient_basic_prompt(ctx, "patient") == ""

    ctx.patient_basic = PatientBasic(
        status="loaded",
        source=SOURCE_PROJECT_PROFILE,
        facts={"sex": "男", "age": "70"},
    )
    prompt = patient_basic_prompt(ctx, "patient")

    assert "- 性别：男" in prompt
    assert "- 年龄：70岁" in prompt


def test_model_context_injects_clinician_block() -> None:
    ctx = SimpleNamespace(
        profile=ROLE_AGENTS.for_role("clinician"),
        settings=SimpleNamespace(agent_history_tokens=8000, patient_basic_max_chars=700),
        system_prompt="BASE",
        patient_basic=PatientBasic(
            status="loaded",
            source=SOURCE_PROJECT_PROFILE,
            facts={"sex": "男", "age": "68"},
        ),
        scope=SimpleNamespace(resource_grant=None, identity_note=None, role="clinician"),
    )

    prompt, history = asyncio.run(model_context(ctx, [], None))

    assert "【当前患者基本信息" in prompt
    assert "- 性别：男" in prompt
    assert "- 年龄：68岁" in prompt
    assert history == []


def test_webyun_profile_skips_without_phone() -> None:
    ctx = SimpleNamespace(
        business_inputs={},
        settings=SimpleNamespace(patient_basic_sex_codes={}),
    )

    basic = asyncio.run(load_webyun_profile(ctx))

    assert basic.status == "skipped"


class FakeRepository:
    def __init__(self) -> None:
        self.saved: list[tuple] = []

    async def save_evidence(self, scope, tool, request_id, payload, version):
        self.saved.append((scope, tool, request_id, payload, version))
        return SimpleNamespace(evidence_id="ev_1")


def test_load_v2_profile_parses_and_saves_evidence() -> None:
    repository = FakeRepository()
    ctx = SimpleNamespace(
        settings=SimpleNamespace(patient_basic_sex_codes={"1": "男"}),
        scope=SimpleNamespace(scope_hash="scope"),
        record=SimpleNamespace(request_id="req", metrics={}, run_id="run_test"),
        repository=repository,
        patient_basic=None,
    )

    async def call(name, args):
        assert name == "get_patient_profile"
        assert args == {}
        return {
            "tool_name": "get_patient_profile",
            "contract_version": "2.0.0",
            "status": "success",
            "data": {
                "patient_ref": "patient_scope_v2_1",
                "profile": {"sex": "1", "age": 70, "profile_diagnosis": "脑卒中"},
            },
        }

    ctx.call = call
    basic = asyncio.run(load_v2_profile(ctx))

    assert basic.status == "loaded"
    assert basic.source == "project_profile_v2"
    assert basic.facts["sex"] == "男"
    assert basic.facts["age"] == "70"
    assert basic.evidence_id == "ev_1"
    assert repository.saved[0][1] == "get_patient_profile"
    assert repository.saved[0][4] == "2.0.0"


def test_load_v2_profile_rejects_invalid_envelope() -> None:
    ctx = SimpleNamespace(
        settings=SimpleNamespace(patient_basic_sex_codes={}),
        scope=SimpleNamespace(scope_hash="scope"),
        record=SimpleNamespace(request_id="req", metrics={}, run_id="run_test"),
        repository=FakeRepository(),
        patient_basic=None,
    )

    async def call(name, args):
        return {"tool_name": "other", "contract_version": "2.0.0", "status": "success"}

    ctx.call = call
    with pytest.raises(DomainError):
        asyncio.run(load_v2_profile(ctx))


def test_load_v2_profile_does_not_save_unavailable_response() -> None:
    repository = FakeRepository()
    ctx = SimpleNamespace(
        settings=SimpleNamespace(patient_basic_sex_codes={}),
        scope=SimpleNamespace(scope_hash="scope"),
        record=SimpleNamespace(request_id="req", metrics={}, run_id="run_test"),
        repository=repository,
        patient_basic=None,
    )

    async def call(name, args):
        return {
            "tool_name": "get_patient_profile",
            "contract_version": "2.0.0",
            "status": "unavailable",
            "data": None,
        }

    ctx.call = call
    basic = asyncio.run(load_v2_profile(ctx))

    assert basic.status == "unavailable"
    assert repository.saved == []
