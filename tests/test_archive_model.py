# 创建日期：2026-12-14
# 文件功能：验证采集模型输入、公开输出及工具调用关系。
"""Exercise the real Agent/middleware loop using synthetic responses and in-memory traces."""

import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from meta_agent.agent.tools import invoke_tool
from meta_agent.api.security import ClientIdentity
from meta_agent.archive.model import invoke_traced_model
from meta_agent.archive.trace import RunTrace, active, current_span
from meta_agent.contracts import DomainError, TaskSpec
from meta_agent.execution.dispatcher import DomainDispatcher
from meta_agent.execution.scheduler import TaskScheduler
from meta_agent.flows.consultation_room import Flow as ConsultationFlow
from meta_agent.flows.default import Flow
from meta_agent.memory.schemas import TOOL_NAME
from meta_agent.orchestration.identity import TrustedScope
from meta_agent.orchestration.resources import ResourceGrant
from meta_agent.planning.parser import StructuredIntentPlanner
from meta_agent.roles import FIXED_CLINICAL_CAPABILITIES
from meta_agent.tools.demo import demo_response
from tests.helpers.integration import context
from tests.helpers.runtime import report_response, runtime
from tests.test_consultation_sessions import category
from tests.test_patient_memory import SCOPE, activate, preference
from tests.test_single_agent import tool_call

REPORT = "generate_irego_single_session_report"
SESSION = {"session_ref": "synthetic-session"}


def records(trace, kind):
    return [r for r in trace.records if r["type"] == kind]


def payloads(trace, kind):
    return [r["data"] for r in records(trace, kind)]


def trace_for(ctx):
    return RunTrace({"run_id": ctx.record.run_id}, writer=None)


def test_agent_real_model_context_parallel_same_tool_links_and_answer_versions():
    async def check():
        async with runtime(patient_history_restricted=True) as (c, backend):
            name = "get_patient_consultation"
            calls = [{"id": f"id-{i}", "name": name, "args": {"page_size": i}} for i in (1, 2)]
            model = activate(
                c,
                [
                    AIMessage(content="", tool_calls=calls),
                    AIMessage(
                        content=[{"type": "text", "text": "公开答复"}],
                        additional_kwargs={"reasoning_content": "private_thinking"},
                    ),
                ],
            )
            ctx = context(c, "查两次病史", scope=SCOPE)
            ctx.client = ClientIdentity("primary", excluded_tools=frozenset({"open_chat_history"}))
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            assert not trace.gaps and not active()
            assert trace.summary["model_call_count"] == len(model.seen) == 2
            assert trace.summary["logical_tool_count"] == 3  # patient profile prefetch + 2 calls
            assert [n for n, _ in backend.calls].count(name) == 2
            first, second = payloads(trace, "model.input")
            assert first["messages"][-1]["content"] == ctx.query
            assert first["system_prompt"] == model.seen[0][0].content
            assert [t["name"] for t in first["tools"]] == model.seen_tools[0]
            assert all("open_chat_history" not in tools for tools in model.seen_tools)
            assert all(
                "open_chat_history" not in [t["name"] for t in item["tools"]]
                for item in (first, second)
            )
            proposed = records(trace, "model.output")[0]
            tool_events = {r["data"]["tool_call_id"]: r for r in records(trace, "tool.validated")}
            receipts = {m["tool_call_id"]: m for m in second["messages"] if m["role"] == "tool"}
            for index, call in enumerate(calls):
                event = tool_events[call["id"]]
                assert event["links"] == [{"rel": "selected_by", "target_id": proposed["span_id"]}]
                assert (
                    event["data"]["proposed_ref"]
                    == f"{proposed['seq']}#/data/tool_calls/{index}/args"
                )
                assert event["data"]["validated_args"]["page_size"] == call["args"]["page_size"]
                assert event["span_id"] == receipts[call["id"]]["logical_call_id"]
            assert len({r["span_id"] for r in tool_events.values()}) == 3
            assert "private_thinking" not in json.dumps(trace.records)
            stages = {p["stage"]: p for p in payloads(trace, "answer.version")}
            assert stages["extracted"]["text"] == "公开答复"
            assert stages["post_process"]["text"] == "[Answer:]公开答复"
            assert not trace.open_spans

    asyncio.run(check())


@pytest.mark.parametrize("reachable", [True, False])
def test_report_analysis_and_generation_have_independent_verified_evidence(reachable):
    async def check():
        async with runtime(patient_history_restricted=True) as (c, backend):
            backend.overrides[REPORT] = report_response
            backend.artifact_ok = reachable
            ctx = context(c, "生成训练报告图片", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                result = await invoke_tool(ctx, REPORT, SESSION)
            assert trace.summary["logical_tool_count"] == 1
            assert trace.summary["report_count"] == 1
            assert len(backend.calls) == 2
            stages = payloads(trace, "report.stage")
            assert [e["stage"] for e in stages] == [
                "analysis",
                "generation",
                "artifact",
                "availability",
            ]
            assert [e["result"] for e in stages[:3]] == ["ok"] * 3
            assert stages[3]["result"] == ("ok" if reachable else "failed")
            assert result["status"] == ("success" if reachable else "unavailable")
            evidence = {
                e["evidence_id"]: e["payload"]
                for e in payloads(trace, "evidence.accepted")
                if "payload" in e
            }
            assert len(evidence) == 2
            analysis = evidence[stages[0]["analysis_evidence_id"]]
            assert (
                analysis["data"]["source_snapshot"]
                == backend.calls[1][1]["expected_source_snapshot"]
            )
            assert stages[1]["generation_evidence_id"] in evidence

    asyncio.run(check())


def test_guarded_profile_cache_schema_rejection_and_patient_history_block():
    async def check():
        async with runtime(patient_history_restricted=True) as (c, backend):
            model = activate(
                c,
                [tool_call("get_patient_consultation", {"page_size": -1}), AIMessage("参数有误。")],
            )
            ctx = context(c, "查询", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
                await invoke_tool(ctx, "get_patient_profile", {})
                ctx.client = ClientIdentity(
                    "primary", excluded_tools=frozenset({"open_chat_history"})
                )
                denied = await invoke_tool(ctx, "open_chat_history", {})
            assert len(model.seen) == 2
            assert denied["code"] == "tool_not_allowed"
            assert [n for n, _ in backend.calls] == ["get_patient_profile"]
            assert trace.summary["cache_hit_count"] == 1
            assert trace.summary["logical_tool_count"] == 2
            rejected = [e for e in payloads(trace, "tool.validated") if not e["executed"]]
            assert {e["error_code"] for e in rejected} == {"schema_rejected", "tool_not_allowed"}
            assert rejected[0]["validation_errors"][0]["path"] == ["page_size"]

    asyncio.run(check())


def test_memory_never_copied_from_prompt_tool_calls_or_tool_echo():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            private = "synthetic_memory_payload_NEVER_EXPORT"
            calls = [
                tool_call(TOOL_NAME, preference("detailed")),
                tool_call(
                    TOOL_NAME, {"content": {"key": "language", "value": private}}, "invalid-1"
                ),
                AIMessage("已回答。"),
            ]
            model = activate(c, calls)
            ctx = context(c, "以后详细回答", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await Flow(c.application).execute(ctx)
            assert "<patient_response_preferences>" in model.seen[1][0].content
            stored = json.dumps(trace.records, ensure_ascii=False)
            assert private not in stored
            assert "<patient_response_preferences>" not in stored
            assert "[restricted_memory]" in stored
            assert any(e["included"] for e in payloads(trace, "context.memory"))
            assert any(e["stage"] == "memory_receipt" for e in payloads(trace, "transform"))

    asyncio.run(check())


def test_direct_models_keep_original_config_raw_message_and_cancellation():
    async def check():
        trace = RunTrace({"run_id": "test-direct"}, None)
        original = AIMessage(content="回答", response_metadata={"finish_reason": "stop"})
        result = {"raw": original, "parsed": {"fact_ids": ["f1"]}}
        model = SimpleNamespace(ainvoke=AsyncMock(return_value=result))
        config = {"tags": ["test"]}
        with trace.bind():
            answer = await invoke_traced_model(model, "fact_selector", "提问", config=config)
            assert answer is result
            model.ainvoke.assert_awaited_once_with("提问", config=config)
            model.ainvoke.side_effect = asyncio.CancelledError
            with pytest.raises(asyncio.CancelledError):
                await invoke_traced_model(model, "consultation.order", "second")
            assert current_span() is None
        assert trace.summary["model_call_count"] == 2
        (output,) = payloads(trace, "model.output")
        assert output["public_content"] == "回答" and output["parsed"] == result["parsed"]
        assert payloads(trace, "span.end")[-1]["status"] == "cancelled"

    asyncio.run(check())


def test_direct_classification_and_sub_agent_do_not_double_count_model_steps():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, backend):
            model = activate(c, [AIMessage(category()), AIMessage("答复")])
            ctx = context(c, "你好", scope=replace(SCOPE, agent_kind="consultation_room"))
            trace = trace_for(ctx)
            with trace.bind():
                await ConsultationFlow(c.application).execute(ctx)
            assert [e["component"] for e in payloads(trace, "model.input")] == [
                "consultation.classify",
                "agent",
            ]
            assert len(model.seen) == trace.summary["model_call_count"] == 2
            assert not payloads(trace, "context.memory")
            assert all(TOOL_NAME not in tools for tools in model.seen_tools)
            assert "<patient_response_preferences>" not in str(model.seen)
            assert not backend.calls

    asyncio.run(check())


@pytest.mark.parametrize(
    "branch,query,output,component",
    [
        ("ai_consultation", "irego怎么开机", "设备开机示例", "ai_consultation_knowledge"),
        (
            "ai_summary",
            "整理本轮内容",
            "【部分对话总结】示例。\n【全部对话总结】示例。",
            "ai_summary",
        ),
        ("ai_realtime_analysis", "患者：本轮演示", "合成分析", "ai_realtime_analysis_dialogue"),
        (
            "ai_medical_order",
            "患者：合成主诉",
            '{"ChiefComplaint":"合成主诉","Diagnosis":"","Management":""}',
            "ai_medical_order",
        ),
        ("ai_prescription", "你好", '{"has_medical_location_time":false}', "ai_prescription.gate"),
    ],
)
def test_fixed_flow_audits_model_and_projection_without_preferences(
    branch, query, output, component
):
    async def check():
        async with runtime(patient_memory_enabled=True, consultation_intent_llm=False) as (c, _):
            grant = ResourceGrant(
                tenant_id="tenant",
                role="clinician",
                user="doctor",
                client_id=branch,
                consultation_id="visit",
                patient_ref="patient-ref",
                patient_phone="13000000002",
                requester_phone="13000000001",
                capabilities={FIXED_CLINICAL_CAPABILITIES[branch]},
                expires_at=int(time.time()) + 300,
            )
            scope = TrustedScope(
                "tenant",
                "doctor",
                role="clinician",
                agent_kind=branch,
                client_id=branch,
                consultation_id="visit",
                resource_grant=grant,
            )
            model = activate(c, [AIMessage(output)])
            ctx = context(c, query, scope=scope)
            trace = trace_for(ctx)
            with trace.bind():
                await c.application.flows[branch].execute(ctx)
            assert not trace.open_spans and not trace.gaps
            assert trace.summary["model_call_count"] == len(model.seen) == 1
            (request,) = payloads(trace, "model.input")
            (response,) = payloads(trace, "model.output")
            assert request["component"] == response["component"] == component
            assert request["model_call_id"] == response["model_call_id"]
            assert request["messages"][0]["content"] == model.seen[0][0].content
            assert response["public_content"] == output
            decision = payloads(trace, "decision")[0]
            assert decision["decision_kind"] == "fixed_clinical_handler"
            assert decision["selected"] == [branch]
            assert decision["rule_id"] == FIXED_CLINICAL_CAPABILITIES[branch]
            (version,) = payloads(trace, "answer.version")
            assert version["stage"] == "clinical_projection"
            assert version["text"] == ctx.record.events[-1].payload["text"]
            assert not payloads(trace, "context.memory")
            assert not any(
                x in str(trace.records) for x in ("13000000001", "13000000002", TOOL_NAME)
            )

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["missing_snapshot", "wrong_record"])
def test_failed_report_dependencies_stop_generation_and_do_not_copy_rejected_payload(failure):
    async def check():
        async with runtime() as (c, backend):
            endpoint = "get_irego_session_analysis"
            result = demo_response(endpoint, SESSION)
            if failure == "missing_snapshot":
                result["data"]["source_snapshot"] = ""
            else:
                result["data"]["session"]["session_ref"] = "other_record_marker"
            backend.overrides[endpoint] = result
            ctx = context(c, "训练报告图片", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await invoke_tool(ctx, REPORT, SESSION)
            assert [name for name, _ in backend.calls] == [endpoint]
            assert [r["result"] for r in payloads(trace, "report.stage")] == [
                "failed",
                "skipped",
                "skipped",
                "skipped",
            ]
            assert "other_record_marker" not in json.dumps(trace.records)

    asyncio.run(check())


def test_compact_result_has_precise_reference_and_changed_paths():
    async def check():
        async with runtime() as (c, backend):
            endpoint = "get_patient_consultation"
            result = demo_response(endpoint, {})
            result["data"]["note"] = "a" * 60000
            backend.overrides[endpoint] = result
            ctx = context(c, "读取数据", scope=SCOPE)
            trace = trace_for(ctx)
            with trace.bind():
                await invoke_tool(ctx, endpoint, {})
            transform = next(
                r for r in payloads(trace, "transform") if r["stage"] == "compact_result"
            )
            evidence = next(
                r for r in records(trace, "evidence.accepted") if r["data"].get("payload")
            )
            assert transform["input_refs"] == [f"{evidence['seq']}#/data/payload"]
            assert transform["truncated"] and any(
                r["path"] == "/data/note" for r in transform["changed_paths"]
            )
            assert len(evidence["data"]["payload"]["data"]["note"]) == 60000

    asyncio.run(check())


def test_planner_repair_records_two_calls_and_freezes_each_input():
    async def check():
        async with runtime() as (c, _):
            model = SimpleNamespace(ainvoke=AsyncMock(side_effect=[None, {"decision": "respond"}]))
            model.with_structured_output = lambda *a, **kw: model
            ctx = context(c)
            planner = StructuredIntentPlanner(model, ctx.settings)
            trace = trace_for(ctx)
            with trace.bind():
                decision = await planner.parse(ctx.query, ctx.memory, ctx.llm_budget)
            assert decision.decision == "respond"
            original, repair = payloads(trace, "model.input")
            assert len(original["messages"]) == 2 and len(repair["messages"]) == 3
            assert repair["messages"][-1]["content"].startswith("结构不合法")
            assert any(d["decision_kind"] == "plan_rejected" for d in payloads(trace, "decision"))
            assert all(d["decision_kind"] != "tool_selection" for d in payloads(trace, "decision"))

    asyncio.run(check())


def test_scheduler_attempts_and_backoff_are_distinct_from_one_logical_call():
    async def check():
        async with runtime() as (c, backend):
            endpoint = "get_irego_patient_history"

            def read(payload):
                if backend.started[endpoint] == 1:
                    raise DomainError("temporary", "超时", retryable=True)
                return demo_response(endpoint, payload)

            backend.overrides[endpoint] = read
            ctx = context(c, "训练记录", scope=SCOPE)
            task = TaskSpec(
                task_id="t1",
                goal_ids=["g1"],
                capability="rehab.history",
                retry_limit=1,
                idempotency_key="task-test",
            )
            trace = trace_for(ctx)
            with trace.bind():
                await TaskScheduler(DomainDispatcher()).execute([task], ctx)
            assert ctx.record.results["t1"].status == "succeeded"
            starts = payloads(trace, "span.start")
            assert [s["attempt"] for s in starts if s["kind"] == "dispatch"] == [1, 2]
            assert len([s for s in starts if s["kind"] == "retry_wait"]) == 1
            assert payloads(trace, "scheduler.join")[-1]["completed_ids"] == ["t1"]
            assert trace.summary["logical_tool_count"] == 1
            (valid,) = payloads(trace, "tool.validated")
            assert valid["executed"]
            assert all(field["source"] == "schema_default" for field in valid["field_sources"])

    asyncio.run(check())
