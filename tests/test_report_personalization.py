"""
创建日期：2026-12-25
文件功能：离线验证患者报告直接解读和出图解读的表达偏好、自述范围与模型轮次。
"""

import asyncio
import json
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.agent.report_context import with_report_context
from meta_agent.application.conversations import owner_key
from meta_agent.contracts import utcnow
from meta_agent.flows.default import Flow
from meta_agent.memory.health import HealthItem, HealthRecord
from meta_agent.memory.health_store import PostgresHealthRepository
from meta_agent.memory.schemas import MemoryArgs, MemoryReadArgs
from meta_agent.orchestration.capabilities import bind_access_scope
from tests.helpers.identity import patient_scope
from tests.helpers.integration import context
from tests.helpers.memory_identity import bound_patient
from tests.helpers.runtime import answers, request, runtime
from tests.test_archive_model import payloads, trace_for
from tests.test_patient_health_memory import HABIT, S, recall_activity, receipt, save, talk
from tests.test_patient_memory import activate, preference
from tests.test_patient_report_delivery import EXPLANATION, REPORT_TEXT, SETTINGS, _prepare
from tests.test_single_agent import tool_call

STYLE = "<response_style>回答简短些。</response_style>"
RULES = "<report_interpretation_context>"
FOCUS = "这次请先讲最值得关注的一点"


async def _remember(c):
    # 在另一个会话保存自述，避免当前会话的聊天历史恰好包含相同内容。
    saved = receipt(await talk(c, HABIT, "habit", save(HABIT)))
    assert saved["status"] == "success"
    change = await c.patient_memory.repository.apply(
        owner_key(S), MemoryArgs(**preference()), uuid4()
    )
    return saved["memory_id"], str(change.id)


def _interpret(analysis, report, args, picture):
    if picture:
        return tool_call(report, {**args, "delivery": "generate_and_interpret"})
    return tool_call(analysis, args if "report_count" in args else {})


def _report_trace(trace):
    return [v for v in payloads(trace, "context.memory") if v.get("phase") == "report"]


@pytest.mark.parametrize("domain", ["irego", "iretour", "irecog", "assessment"])
@pytest.mark.parametrize("trend", [False, True], ids=["single", "trend"])
@pytest.mark.parametrize("picture", [False, True], ids=["direct", "generate_and_interpret"])
def test_main_agent_requests_memory_after_obtaining_evidence(domain, trend, picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            health_id, preference_id = await _remember(c)
            analysis, report, args = _prepare(backend, domain, trend)
            action = _interpret(analysis, report, args, picture)
            model = activate(
                c, [action, recall_activity(memory_only=False), AIMessage(EXPLANATION)]
            )
            kind = "最近四次的趋势" if trend else "最近一次的"
            verb = "生成并解读" if picture else "解读"
            query = f"请{verb}我的{domain}{kind}报告，结合我的锻炼习惯，{FOCUS}。"
            run = await c.application.execute(request(query, scope=S))

            assert run.record.status == "succeeded"
            assert EXPLANATION in answers(run.record)
            assert len(model.seen) == run.record.metrics["llm_calls"] == 3
            assert backend.started[analysis] == 1
            assert backend.started.get(report, 0) == int(picture)
            assert RULES not in model.seen[0][0].content
            before_read = model.seen[1]
            assert RULES in before_read[0].content and HABIT not in str(before_read)
            assert any(
                isinstance(m, ToolMessage) and m.name == (report if picture else analysis)
                for m in before_read
            )
            if picture:
                assert model.seen_tools[1] == ["read_patient_memory"]
                assert REPORT_TEXT in str(before_read) and "-private" not in str(before_read)
            final = model.seen[-1]
            prompt = final[0].content
            assert prompt.count(RULES) == 1
            rules = prompt.partition(RULES)[2].partition("</report_interpretation_context>")[0]
            assert "80" in rules
            assert STYLE in prompt
            assert "本人自述" in prompt and HABIT in prompt
            assert HABIT not in str(final[1:])
            text = str(final)
            assert FOCUS in text
            assert health_id not in text and preference_id not in text
            assert S.identity_context_token not in text
            if picture:
                assert REPORT_TEXT in text and "-private" not in text
                assert any(isinstance(m, HumanMessage) and m.content == query for m in final)
                assert any(
                    isinstance(m, ToolMessage) and m.name == report and REPORT_TEXT in m.content
                    for m in final
                )
            else:
                assert any(isinstance(m, ToolMessage) and m.name == analysis for m in final)
            history = await c.repository.conversation(run.context.scope.thread_id("c1"))
            assert HABIT not in str(history.agent_messages)
            assert STYLE not in str(history.agent_messages)

    asyncio.run(check())


def test_picture_only_skips_interpretation_and_additional_memory_reads(monkeypatch):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            repo = c.patient_memory.repository
            health = c.patient_memory.health.repository
            snapshot = AsyncMock(wraps=repo.snapshot)
            by_kind = AsyncMock(wraps=health.by_kind)
            monkeypatch.setattr(repo, "snapshot", snapshot)
            monkeypatch.setattr(health, "by_kind", by_kind)
            _, report, args = _prepare(backend, with_text=False)
            model = activate(c, [tool_call(report, {**args, "delivery": "generate"})])
            run = await c.application.execute(request("只生成报告图片", scope=S))

            assert run.record.status == "succeeded"
            assert len(model.seen) == run.record.metrics["llm_calls"] == 1
            assert "已生成" in answers(run.record)
            assert RULES not in str(model.seen) and HABIT not in str(model.seen)
            assert snapshot.await_count == 1
            assert by_kind.await_count == 0

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True], ids=["direct", "generate_and_interpret"])
def test_interpretation_without_memory_request_only_uses_report_evidence(monkeypatch, picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            lookup = AsyncMock()
            monkeypatch.setattr(c.patient_memory.health.repository, "by_kind", lookup)
            analysis, report, args = _prepare(backend)
            model = activate(
                c, [_interpret(analysis, report, args, picture), AIMessage(EXPLANATION)]
            )
            run = await c.application.execute(request("只讲本次报告，不结合以前的情况。", scope=S))
            assert run.record.status == "succeeded" and EXPLANATION in answers(run.record)
            assert len(model.seen) == run.record.metrics["llm_calls"] == 2
            assert backend.started[analysis] == 1
            assert backend.started.get(report, 0) == int(picture)
            assert RULES in model.seen[-1][0].content and STYLE in model.seen[-1][0].content
            assert HABIT not in str(model.seen)
            lookup.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True], ids=["direct", "generate_and_interpret"])
@pytest.mark.parametrize("gate", ["disabled", "other_patient"])
def test_interpretation_without_access_to_saved_memory(picture, gate):
    async def check():
        enabled = gate != "disabled"
        async with runtime(**SETTINGS, patient_memory_enabled=enabled) as (c, backend):
            scope = S
            if enabled:
                await _remember(c)
                scope = bound_patient(patient_scope("tenant", "other", "333"))
            analysis, report, args = _prepare(backend)
            action = _interpret(analysis, report, args, picture)
            reads = [recall_activity(memory_only=False)] if enabled else []
            model = activate(c, [action, *reads, AIMessage(EXPLANATION)])
            run = await c.application.execute(request(f"解读报告，{FOCUS}。", scope=scope))

            assert run.record.status == "succeeded" and EXPLANATION in answers(run.record)
            assert len(model.seen) == 2 + len(reads)
            if enabled:
                assert '"status":"empty"' in model.seen[-1][0].content
            else:
                assert all("read_patient_memory" not in names for names in model.seen_tools)
            assert FOCUS in str(model.seen[-1])
            assert STYLE not in str(model.seen) and HABIT not in str(model.seen)

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True])
def test_report_private_context_redacted_in_trace(picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            action = _interpret(*_prepare(backend), picture)
            model = activate(
                c, [action, recall_activity(memory_only=False), AIMessage(EXPLANATION)]
            )
            ctx = context(c, "请解读报告，只用一句话", scope=bind_access_scope(S, c.settings))
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            final = str(model.seen[-1])
            assert "只用一句话" in final and HABIT in final and STYLE in final
            raw = json.dumps(trace.records, ensure_ascii=False)
            assert "[restricted_memory]" in raw
            assert HABIT not in raw and STYLE not in raw
            (event,) = _report_trace(trace)
            assert event["mode"] == ("generate_and_interpret" if picture else "direct")
            assert event["read_status"] == "success" and event["included"]
            assert event["recalled_count"] == event["injected_count"] == 1
            assert ctx.preference_snapshot is None and ctx.health_session is None
            assert ctx.memory_read is None and not ctx.memory_reads

    asyncio.run(check())


@pytest.mark.parametrize("picture", [False, True])
def test_report_memory_unavailable_preserves_interpretation_and_style(monkeypatch, picture):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            unavailable = AsyncMock(side_effect=TimeoutError)
            monkeypatch.setattr(c.patient_memory.health.repository, "by_kind", unavailable)
            action = _interpret(*_prepare(backend), picture)
            model = activate(
                c, [action, recall_activity(memory_only=False), AIMessage(EXPLANATION)]
            )
            run = await c.application.execute(request("请解读报告", scope=S))
            unavailable.assert_awaited_once()
            assert run.record.status == "succeeded" and EXPLANATION in answers(run.record)
            assert len(model.seen) == 3 and STYLE in model.seen[-1][0].content
            assert '"status":"unavailable"' in model.seen[-1][0].content
            if picture:
                assert "[Cweb]" in answers(run.record) and REPORT_TEXT in str(model.seen[-1])
            assert HABIT not in str(model.seen[-1])

    asyncio.run(check())


def test_main_agent_can_read_memory_after_generation_without_exposing_other_evidence():
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            analysis, report, args = _prepare(backend)
            model = activate(
                c,
                [
                    tool_call(analysis, {}, "analysis"),
                    tool_call(report, {**args, "delivery": "generate_and_interpret"}, "report"),
                    recall_activity(memory_only=False),
                    AIMessage(EXPLANATION),
                ],
            )
            query = "帮我生成报告并结合运动习惯解读"
            run = await c.application.execute(request(query, scope=S))
            assert EXPLANATION in answers(run.record) and "[Cweb]" in answers(run.record)
            assert backend.started[report] == 1 and len(model.seen) == 4
            assert ["read_patient_memory"] in model.seen_tools
            final = model.seen[-1]
            assert [m.name for m in final if isinstance(m, ToolMessage)] == [
                report,
                "read_patient_memory",
            ]
            assert query in str(final) and REPORT_TEXT in str(final) and HABIT in str(final)
            assert "-private" not in str(final) and "access_grant=" not in str(final)
            assert run.context.memory_read is None

    asyncio.run(check())


def test_generated_report_can_request_clinical_context_after_routines(monkeypatch):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            symptom = "我走楼梯时右膝偶尔有点酸。"
            saved = receipt(await talk(c, symptom, "symptom", save(symptom, "symptom")))
            assert saved["status"] == "success"
            repo = c.patient_memory.health.repository
            by_kind = AsyncMock(wraps=repo.by_kind)
            monkeypatch.setattr(repo, "by_kind", by_kind)
            analysis, report, args = _prepare(backend)
            clinical = tool_call(
                "read_patient_memory",
                {
                    "categories": ["symptom"],
                    "query": "下肢活动时的不适",
                    "include_clinical": True,
                    "memory_only": False,
                },
                "clinical-read",
            )
            model = activate(
                c,
                [
                    _interpret(analysis, report, args, True),
                    recall_activity(memory_only=False),
                    clinical,
                    AIMessage(EXPLANATION),
                ],
            )
            query = "请出图，结合锻炼习惯和以前说过的不适解读这次训练。"
            run = await c.application.execute(request(query, scope=S))
            assert run.record.status == "succeeded" and EXPLANATION in answers(run.record)
            assert "[Cweb]" in answers(run.record)
            assert len(model.seen) == run.record.metrics["llm_calls"] == 4
            assert backend.started[report] == backend.started[analysis] == 1
            assert model.seen_tools[1:] == [["read_patient_memory"]] * 3
            assert by_kind.await_count == 2
            assert HABIT in str(model.seen[2]) and symptom not in str(model.seen[2])
            final = model.seen[-1]
            assert [m.name for m in final if isinstance(m, ToolMessage)] == [
                report,
                "read_patient_memory",
                "read_patient_memory",
            ]
            assert final[0].content.count(HABIT) == final[0].content.count(symptom) == 1
            assert REPORT_TEXT in str(final) and "-private" not in str(final)
            assert saved["memory_id"] not in str(final) and S.identity_context_token not in str(
                final
            )
            assert symptom not in str(final[1:]) and HABIT not in str(final[1:])
            assert symptom not in answers(run.record) and HABIT not in answers(run.record)

    asyncio.run(check())


def test_generated_report_reuses_current_recall_and_all_text_preferences(monkeypatch):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, backend):
            await _remember(c)
            for key, value in (
                ("tone", "warm"),
                ("language", "en"),
                ("answer_format", "bullets"),
                ("emotion", "amaze"),
            ):
                await c.patient_memory.repository.apply(
                    owner_key(S), MemoryArgs(**preference(value, key)), uuid4()
                )
            repo = c.patient_memory.health.repository
            by_kind = AsyncMock(wraps=repo.by_kind)
            current = AsyncMock(wraps=repo.current)
            monkeypatch.setattr(repo, "by_kind", by_kind)
            monkeypatch.setattr(repo, "current", current)
            action = _interpret(*_prepare(backend), True)
            model = activate(
                c, [recall_activity(memory_only=False), action, AIMessage(EXPLANATION)]
            )
            query = "生成最新训练结果并结合我平时的锻炼习惯详细讲讲"
            await c.application.execute(request(query, scope=S))
            by_kind.assert_awaited_once()
            current.assert_awaited_once()
            assert HABIT in model.seen[1][0].content
            final = model.seen[-1][0].content
            assert any(isinstance(m, HumanMessage) and m.content == query for m in model.seen[-1])
            assert final.count(HABIT) == 1
            style = final.partition("<response_style>")[2].partition("</response_style>")[0]
            for item in ("回答简短些", "使用英文", "语气温和", "分点表达"):
                assert item in style
            assert "amaze" not in final and "<recalled_preferences>" not in final

    asyncio.run(check())


@pytest.mark.parametrize("topic", [None, "activity"])
def test_report_postgres_topic_binding_and_budget_trace(monkeypatch, topic):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, _):
            ctx = context(c, "请解读报告", scope=bind_access_scope(S, c.settings))
            ctx.settings = c.settings.model_copy(update={"persistence_backend": "postgres"})
            ctx.memory_read = MemoryReadArgs(
                categories=("routine",), mode="complete", topic=topic, memory_only=False
            )
            item = HealthItem("routine", "activity", HABIT, "private-source")
            row = HealthRecord(uuid4(), item, 1, utcnow())
            # 替换 SQL 执行层，保留真实 by_kind 方法签名及按主题筛选的参数顺序。
            repo = PostgresHealthRepository(None)
            read = AsyncMock(return_value=[row])
            monkeypatch.setattr(repo, "_read", read)
            monkeypatch.setattr(c.patient_memory.health, "repository", repo)
            trace = trace_for(ctx)
            blocks = []
            with trace.bind():
                first = await with_report_context(
                    ctx, c.patient_memory, "prompt", blocks, len, generated=False
                )
                clipped = await with_report_context(
                    ctx,
                    c.patient_memory,
                    "prompt",
                    [],
                    lambda text: ctx.settings.model_context_tokens if HABIT in text else len(text),
                    generated=True,
                )
            assert read.await_count == 2
            sql, params = read.await_args_list[0].args
            assert ("AND h.topic=%s" in sql) == bool(topic)
            assert params[3:] == ((["routine"], topic, None) if topic else (["routine"], None))
            verify_sql, verify_params = read.await_args_list[1].args
            assert "h.memory_id=ANY(%s)" in verify_sql
            assert verify_params == (*params[:3], [row.id])
            assert HABIT in first and HABIT not in clipped
            sent, dropped = _report_trace(trace)
            assert sent["source"] == "postgres" and sent["read_status"] == "success"
            assert sent["injected_count"] == 1 and dropped["recalled_count"] == 1
            assert dropped["read_status"] == "budget_exceeded" and not dropped["included"]
            assert dropped["injected_count"] == 0 and HABIT not in str(trace.records)

    asyncio.run(check())


@pytest.mark.parametrize(
    ("error", "status", "reason"),
    [
        (None, "empty", None),
        (TimeoutError, "timeout", "read_timeout"),
        (TypeError, "error", "type_error"),
    ],
)
def test_report_trace_distinguishes_empty_and_failed_reads(monkeypatch, error, status, reason):
    async def check():
        async with runtime(**SETTINGS, patient_memory_enabled=True) as (c, _):
            ctx = context(c, "请解读报告", scope=bind_access_scope(S, c.settings))
            ctx.memory_read = MemoryReadArgs(
                categories=("routine",), mode="complete", memory_only=False
            )
            read = AsyncMock(
                return_value=[], side_effect=error("private-detail") if error else None
            )
            monkeypatch.setattr(c.patient_memory.health.repository, "by_kind", read)
            trace = trace_for(ctx)
            with trace.bind():
                prompt = await with_report_context(
                    ctx, c.patient_memory, "prompt", [], len, generated=True
                )
            (event,) = _report_trace(trace)
            assert RULES in prompt and event["read_status"] == status and event["reason"] == reason
            assert event["injected_count"] == event["recalled_count"] == 0
            assert not trace.gaps and "private-detail" not in str(trace.records)

    asyncio.run(check())
