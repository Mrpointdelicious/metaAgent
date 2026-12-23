"""
创建日期：2026-12-07
文件功能：验证默认患者 Agent 的会话级患者基本信息快照缓存、降级与提示词读取。
"""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from meta_agent.agent.role_context import model_context
from meta_agent.application.patient_context import (
    PATIENT_BASIC_KEY,
    ensure_patient_basic,
    patient_basic_prompt,
    remember_patient_basic,
)
from meta_agent.contracts import ConversationState
from meta_agent.domains.patient_basic import SOURCE_PROJECT_PROFILE, PatientBasic
from meta_agent.flows.default import Flow
from meta_agent.memory.schemas import HEALTH_TOOL
from meta_agent.roles import ROLE_AGENTS
from meta_agent.tools.demo import demo_response
from tests.helpers.identity import patient_scope
from tests.helpers.integration import context
from tests.helpers.memory_identity import bound_patient
from tests.helpers.runtime import request, runtime
from tests.test_archive_model import payloads, trace_for
from tests.test_patient_memory import SCOPE, activate
from tests.test_single_agent import tool_call


def make_ctx(*, enabled: bool = True, ttl: int = 300, timeout: float = 3.0):
    scope = patient_scope("tenant", "actor")
    evidence = SimpleNamespace(
        tool_name="get_patient_profile",
        payload={"data": {"profile": {"sex": "男"}}},
    )
    return SimpleNamespace(
        scope=scope,
        patient_basic_scope=scope.patient_data_scope,
        repository=SimpleNamespace(evidence=AsyncMock(return_value=evidence)),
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
        return PatientBasic(
            status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"sex": "男"}, evidence_id="ev_1"
        )

    first = asyncio.run(ensure_patient_basic(ctx, fetch, now=100.0))
    second = asyncio.run(ensure_patient_basic(ctx, fetch, now=200.0))

    assert calls == 1
    assert first is not None and first.facts["sex"] == "男"
    assert second == first
    assert ctx.record.metrics["patient_basic_status"] == "cached"
    state = ctx.memory.get_variable(PATIENT_BASIC_KEY)
    assert "facts" not in state
    assert state["evidence_id"] == "ev_1"
    ctx.repository.evidence.assert_awaited_once_with(ctx.scope.scope_hash, "ev_1")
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
    assert "facts" not in state and ctx.patient_basic.facts["sex"] == "女"


def test_patient_basic_prompt_returns_empty_without_snapshot_and_block_with_snapshot() -> None:
    ctx = make_ctx()
    ctx.settings.patient_basic_max_chars = 700

    assert patient_basic_prompt(ctx) == ""

    remember_patient_basic(
        ctx,
        PatientBasic(
            status="loaded",
            source=SOURCE_PROJECT_PROFILE,
            facts={"sex": "男", "age": "70"},
        ),
    )
    prompt = patient_basic_prompt(ctx)

    assert "- 性别：男" in prompt
    assert "- 年龄：70岁" in prompt


def test_model_context_injects_patient_block() -> None:
    ctx = make_ctx()
    ctx.profile = ROLE_AGENTS.for_role("patient")
    ctx.settings.agent_history_tokens = 8000
    ctx.settings.agent_system_prompt = ""
    ctx.prompt_bundle = None
    remember_patient_basic(
        ctx,
        PatientBasic(
            status="loaded", source=SOURCE_PROJECT_PROFILE, facts={"sex": "男", "age": "68"}
        ),
    )
    built = asyncio.run(model_context(ctx, [], None))

    assert "会话开始时读取的档案快照" not in built.prompt
    assert "自报本人姓氏或姓名" in built.prompt and "大爷" not in built.prompt
    assert "- 性别：男" in built.prompt
    assert "- 年龄：68岁" in built.prompt
    assert built.history == []
    assert not built.preferences


@pytest.mark.parametrize(
    "branch",
    [
        "consultation_room",
        "ai_consultation",
        "ai_medical_order",
        "ai_prescription",
        "ai_realtime_analysis",
        "ai_summary",
    ],
)
def test_clinical_flows_do_not_read_or_update_cached_profile(branch):
    ctx = make_ctx()
    remembered = remember_patient_basic(ctx, PatientBasic(facts={"sex": "女"}))
    ctx.scope = replace(ctx.scope, agent_kind=branch)
    fetch = AsyncMock()
    assert patient_basic_prompt(ctx) == ""
    assert asyncio.run(ensure_patient_basic(ctx, fetch)) is None
    fetch.assert_not_awaited()
    assert remember_patient_basic(ctx, remembered).status == "skipped"


def test_cached_snapshot_is_bound_to_profile_access_patient_and_scope():
    async def check():
        ctx = make_ctx()
        original = ctx.scope
        basic = PatientBasic(facts={"age": "66"}, evidence_id="ev_1")
        remember_patient_basic(ctx, basic, now=100)
        for other in (
            replace(original, patient_ref="someone-else"),
            replace(original, space_id="other"),
            replace(original, role="clinician"),
            replace(original, allowed_tools=frozenset()),
        ):
            ctx.scope = other
            ctx.patient_basic_scope = other.patient_data_scope
            assert patient_basic_prompt(ctx) == ""
            fetch = AsyncMock(return_value=PatientBasic(status="skipped"))
            await ensure_patient_basic(ctx, fetch, now=120)
            ctx.repository.evidence.assert_not_awaited()
            if other.role == "clinician" or other.allowed_tools is not None:
                fetch.assert_not_awaited()

    asyncio.run(check())


def test_agent_snapshot_reuses_live_evidence_and_keeps_memory_separate():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            scope = bound_patient(SCOPE)
            model = activate(c, [AIMessage("第一轮")])
            first = await c.application.execute(request("我今年多大？", scope=scope))
            assert first.record.metrics["patient_basic_status"] == "loaded"
            assert "年龄：65岁" in model.seen[0][0].content
            state = first.context.memory.get_variable(PATIENT_BASIC_KEY)
            assert "facts" not in state
            assert "patient_profile_context" not in first.record.metrics
            assert not c.patient_memory.health.repository._rows
            model = activate(c, [AIMessage("第二轮")])
            second = await c.application.execute(request("我是什么性别？", "r2", scope=scope))
            assert second.record.metrics["patient_basic_status"] == "cached"
            assert "性别：女" in model.seen[0][0].content
            assert not second.record.results
            assert [n for n, _ in backend.calls] == ["get_patient_profile"]
            await c.repository.delete(
                "evidence", first.context.scope.scope_hash, state["evidence_id"]
            )
            model = activate(c, [AIMessage("第三轮")])
            third = await c.application.execute(request("我多大？", "r3", scope=scope))
            assert third.record.metrics["patient_basic_status"] == "loaded"
            assert [n for n, _ in backend.calls] == ["get_patient_profile"] * 2

    asyncio.run(check())


def test_explicit_refresh_uses_filtered_profile_and_preserves_full_evidence():
    async def check():
        async with runtime(agent_tool_output_tokens=512) as (c, backend):
            ages = iter([51, 52])

            def profile(payload):
                body = demo_response("get_patient_profile", payload)
                body["data"]["profile"].update(age=next(ages), name="林春华", extra="x" * 20000)
                return body

            backend.overrides["get_patient_profile"] = profile
            model = activate(c, [tool_call("get_patient_profile"), AIMessage("已刷新")])
            run = await c.application.execute(request("刷新我的档案", scope=bound_patient(SCOPE)))
            assert "年龄：51岁" in model.seen[0][0].content
            assert "年龄：52岁" in model.seen[1][0].content
            assert "林春华" not in str(model.seen)
            assert all("- 可用称呼：林女士" in step[0].content for step in model.seen)
            assert any(isinstance(m, ToolMessage) for m in model.seen[1])
            state = run.context.memory.get_variable(PATIENT_BASIC_KEY)
            evidence = await c.repository.evidence(
                run.context.scope.scope_hash, state["evidence_id"]
            )
            assert "林女士" not in str(state)
            assert evidence.payload["data"]["profile"]["name"] == "林春华"
            assert evidence.payload["data"]["profile"]["age"] == 52
            model = activate(c, [AIMessage("已读取")])
            await c.application.execute(request("我多大？", "refresh", scope=bound_patient(SCOPE)))
            assert "年龄：52岁" in model.seen[0][0].content
            assert "- 可用称呼：林女士" in model.seen[0][0].content
            assert "林春华" not in str(model.seen)
            assert not any(
                isinstance(m, ToolMessage) and m.name == "get_patient_profile"
                for m in model.seen[0]
            )
            assert len(backend.calls) == 2

    asyncio.run(check())


def test_feature_disabled_does_not_cache_explicit_profile():
    async def check():
        async with runtime(patient_basic_enabled=False) as (c, backend):
            model = activate(c, [tool_call("get_patient_profile"), AIMessage("完成")])
            run = await c.application.execute(request("查档案", scope=SCOPE))
            assert run.context.memory.get_variable(PATIENT_BASIC_KEY) is None
            assert all("本次会话读取的档案数据" not in step[0].content for step in model.seen)
            assert [name for name, _ in backend.calls] == ["get_patient_profile"]

    asyncio.run(check())


def test_optional_prefetch_timeout_is_not_a_failed_request():
    async def check():
        async with runtime(patient_basic_timeout_seconds=0.5) as (c, backend):
            backend.delays["get_patient_profile"] = 1
            for i, expected in enumerate(("unavailable", "negative_cache")):
                model = activate(c, [AIMessage("仍然可以正常回答。")])
                run = await c.application.execute(request("你好", f"r{i}", scope=SCOPE))
                assert run.record.status == "succeeded"
                assert run.record.metrics["patient_basic_status"] == expected
                if not i:
                    assert [r.code for r in run.record.results.values()] == ["tool_timeout"]
                assert "未能读取" in model.seen[0][0].content
            assert len(backend.calls) == 1

    asyncio.run(check())


def test_profile_cache_and_long_term_recall_share_prompt_but_remain_distinct_in_m2():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            scope = bound_patient(SCOPE)
            statement = "我平时只能在晚饭后锻炼"
            args = {
                "content": {
                    "kind": "routine",
                    "statement": statement,
                    "topic": "activity",
                    "basis": "self_report",
                }
            }
            activate(c, [tool_call(HEALTH_TOOL, args), AIMessage("已保存。")])
            first = context(c, statement, scope=scope)
            initial = trace_for(first)
            with initial.bind():
                await Flow(c.application).execute(first)
            assert any(
                t["name"] == "get_patient_profile" and t["origin"] == "prefetch"
                for t in payloads(initial, "tool.begin")
            )

            second = context(c, "平常怎么锻炼？", scope=scope)
            second.memory = first.memory
            model = activate(c, [AIMessage("答复。")])
            trace = trace_for(second)
            with trace.bind():
                await Flow(c.application).execute(second)
            prompt = model.seen[0][0].content
            assert prompt.count("本次会话读取的档案数据") == 1 and "年龄：65岁" in prompt
            assert "<patient_health_memory>" in prompt and statement in prompt
            recorded = payloads(trace, "model.input")[0]["system_prompt"]
            assert recorded.count("本次会话读取的档案数据") == 1
            assert "<patient_health_memory>" not in recorded and statement not in recorded
            assert any(
                t.get("cache_layer") == "patient_basic" and t["hit"]
                for t in payloads(trace, "cache.lookup")
            )
            assert not payloads(trace, "tool.begin")
            assert [name for name, _ in backend.calls] == ["get_patient_profile"]

    asyncio.run(check())


def test_profile_name_comes_from_bound_patient_only_and_is_not_model_input():
    async def check():
        async with runtime() as (c, backend):

            def profile(payload):
                body = demo_response("get_patient_profile", payload)
                if payload.get("include_salutation"):
                    body["data"]["profile"].update(name="姚测", gender="男")
                return body

            backend.overrides["get_patient_profile"] = profile
            model = activate(c, [tool_call("get_patient_profile"), AIMessage("您好。")])
            run = await c.application.execute(request("我姓什么？", scope=bound_patient(SCOPE)))
            assert all("姚先生" in step[0].content for step in model.seen)
            assert "姚测" not in str(model.seen)
            assert "姚测" not in str(run.context.memory.get_variable(PATIENT_BASIC_KEY))
            assert len(backend.calls) == 2
            assert all(payload.get("include_salutation") for _, payload in backend.calls)
            other = bound_patient(SCOPE, actor_role="student")
            model = activate(c, [AIMessage("您好。")])
            await c.application.execute(request("您好", "no-name", scope=other))
            assert "姚先生" not in str(model.seen)
            activate(c, [AIMessage("您好。")])
            await c.application.execute(
                request("你好", "as-other", scope=other, conversation="new")
            )
            assert "include_salutation" not in backend.calls[-1][1]

            c.application.settings.patient_identity_require_token = False
            unsigned = replace(
                SCOPE, identity_context_token="", allow_unsigned_patient_identity=True
            )
            model = activate(c, [AIMessage("您好。")])
            await c.application.execute(
                request("你好", "as-self", scope=unsigned, conversation="signed-by-service")
            )
            assert "姚先生" in model.seen[0][0].content
            assert "姚测" not in str(model.seen)

    asyncio.run(check())
