"""
创建日期：2026-12-17
文件功能：以真实 LangMem 工具和 Agent 中间件验证患者健康记忆、语义召回及隔离。
"""

import asyncio
import json
import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from meta_agent.agent.tools import tool_allowed
from meta_agent.app import create_app
from meta_agent.contracts import DomainError
from meta_agent.flows.default import Flow
from meta_agent.memory.context import project_preference_history, without_health_calls
from meta_agent.memory.schemas import HEALTH_TOOL, TOOL_NAME, MemoryReadArgs, memory_enabled
from meta_agent.memory.service import build_health_tool
from meta_agent.orchestration.capabilities import bind_access_scope, denial
from meta_agent.orchestration.identity import trusted_scope_from_inputs, validate_patient_envelope
from meta_agent.prompts.registry import load_template
from meta_agent.tools.demo import attach_synthetic_scope, demo_response
from tests.helpers.identity import patient_scope
from tests.helpers.integration import context
from tests.helpers.memory_identity import bound_patient
from tests.helpers.runtime import Backend, report_response, request, runtime
from tests.helpers.settings import AppTestSettings
from tests.test_archive_model import trace_for
from tests.test_patient_memory import SCOPE, RecordingModel, activate, preference
from tests.test_single_agent import tool_call

S = bound_patient(SCOPE)
VECTORS = dict(
    patient_memory_enabled=True,
    patient_embedding_url="http://localhost:9876/v1/embeddings",
    patient_embedding_model="test-zh",
    patient_embedding_revision="v1",
    patient_embedding_dim=2,
)
HABIT = "我平时只能在晚饭后锻炼"
PARAPHRASE = "我想恢复体能，怎么安排时间才容易坚持？"
ACTIVITY_QUERY = "日常锻炼的时间和习惯"


def save(statement, kind="routine", previous=None, *, topic=None, eligible=True, call_id="call-1"):
    # 这里模拟 Agent 发出的结构化调用。topic 由测试明确指定，不由被测代码推断。
    if topic is None:
        topic = "activity" if kind in ("goal", "routine") else kind
    basis = "self_correction" if previous else "self_report"
    args = {
        "content": {
            "kind": kind,
            "statement": statement,
            "topic": topic,
            "basis": basis if eligible else "ineligible",
        }
    }
    if previous:
        args.update(id=previous["memory_id"], action="update")
        args["content"]["expected_version"] = previous["version"]
    return tool_call(HEALTH_TOOL, args, call_id=call_id)


def read_memory(category, **kwargs):
    return tool_call("read_patient_memory", {"category": category, **kwargs})


def recall_activity(query=ACTIVITY_QUERY, *, memory_only=True):
    return tool_call(
        "read_patient_memory",
        {"categories": ["routine"], "query": query, "memory_only": memory_only},
        call_id="activity-read",
    )


def recall_allergy(*, memory_only=True):
    return tool_call(
        "read_patient_memory",
        {"categories": ["allergy"], "include_clinical": True, "memory_only": memory_only},
        call_id="allergy-read",
    )


def receipt(model):
    return next(
        json.loads(m.content)
        for m in model.seen[-1]
        if isinstance(m, ToolMessage) and m.name == HEALTH_TOOL
    )


async def talk(c, query, rid, *actions, scope=S):
    model = activate(c, [*actions, AIMessage("已答复。")])
    run = await c.application.execute(request(query, rid, scope=scope, conversation=f"c-{rid}"))
    assert run.record.status == "succeeded"
    assert run.context.health_session is None
    return model


def test_spoken_routine_saves_agent_summary_and_deduplicates_same_summary():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            query = "嗯，我平时喜欢散散步，嗯，早上的早上的时候大概30多分钟吧，半小时左右。"
            summary = "我平时喜欢早上散步约半小时。"
            first = await talk(c, query, "spoken", save(summary))
            hint = load_template("memory_health_guidance").text.strip()
            assert hint in first.seen[0][0].content
            assert hint not in first.seen[-1][0].content
            assert receipt(first)["code"] == "saved"
            assert summary in first.seen[-1][0].content
            same = await talk(c, query, "spoken-again", save(summary))
            assert receipt(same)["code"] == "unchanged"
            assert receipt(same)["memory_id"] == receipt(first)["memory_id"]
            assert receipt(same)["version"] == 1
            natural = "我平常上午每天上午出去散散步，就大概30分钟左右吧。"
            auto = await talk(c, natural, "natural")
            assert hint in auto.seen[0][0].content
            assert "无需询问是否保存" in auto.seen[0][0].content
            for i, other in enumerate(
                ("我今天早起了一次。", "我平常运动吗？", natural + "不要记。")
            ):
                denied = await talk(c, other, f"denied-{i}")
                assert hint in denied.seen[0][0].content
                assert len(denied.seen) == 1
            unbound = await talk(c, natural, "unbound", scope=SCOPE)
            assert hint not in unbound.seen[0][0].content

    asyncio.run(check())


def test_health_memory_uses_existing_patient_binding():
    body = demo_response("resolve_patient_identity", S.patient_payload({}))
    assert S.verified_patient_self and S.scope_hash == SCOPE.scope_hash
    assert not bound_patient(SCOPE, actor_role="student").verified_patient_self
    assert not bound_patient(SCOPE, subject="other").verified_patient_self
    assert not bound_patient(SCOPE, purpose="doctor_rehab_v2").verified_patient_self
    assert not bound_patient(SCOPE, doctor_delegation={}).verified_patient_self
    for token in (" ", "patient_identity_v2.!.x", "doctor_identity_v2.abcd.x", "opaque"):
        assert not replace(S, identity_context_token=token).bind(body).verified_patient_self
    assert not {"owner", "scope", "patient_id", "confirmed"}.intersection(build_health_tool().args)
    assert build_health_tool().args["action"]["enum"] == ["create", "update"]


def test_unsigned_patient_uses_resolved_identity_and_server_setting():
    settings = AppTestSettings(patient_memory_enabled=True, patient_identity_require_token=False)
    scope = replace(SCOPE, identity_context_token="", allow_unsigned_patient_identity=True)
    scope = bind_access_scope(scope, settings)

    def allowed(candidate):
        ctx = SimpleNamespace(scope=candidate, settings=settings, health_memory_unavailable=False)
        result = memory_enabled(ctx, HEALTH_TOOL)
        assert tool_allowed(ctx, HEALTH_TOOL) is result
        assert (denial(candidate, settings, HEALTH_TOOL) is None) is result
        return result

    assert allowed(scope)
    for change in (
        {"patient_ref": None},
        {"scope_fingerprint": ""},
        {"patient_entry": False},
        {"allow_unsigned_patient_identity": False},
        {"identity_context_token": " "},
        {"consultation_id": "visit"},
        {"agent_kind": "ai_summary"},
        {"role": "clinician"},
        {"role": "student"},
    ):
        assert not allowed(replace(scope, **change))
    settings.patient_identity_require_token = True
    assert not allowed(scope)


@pytest.mark.parametrize("signed", [True, False])
def test_health_memory_via_patient_chat(settings, auth_headers, monkeypatch, signed):
    settings.orchestration_mode = "agent"
    settings.patient_memory_enabled = True
    settings.patient_identity_require_token = signed
    settings.patient_basic_enabled = False
    settings.default_tenant_id = S.tenant_id
    inputs = {"role": "patient", "patient_identity": S.patient_identity.model_dump()}
    if signed:
        inputs["identity_context_token"] = S.identity_context_token
    model = RecordingModel(
        messages=iter(
            [
                save(HABIT),
                AIMessage("已保存。"),
                recall_activity(),
                AIMessage("已找到。"),
                AIMessage("无记录。"),
                *([] if signed else [recall_activity(memory_only=False)]),
                AIMessage("无记录。"),
            ]
        )
    )
    monkeypatch.setattr("meta_agent.infrastructure.container.create_planner_model", lambda _: model)
    with TestClient(create_app(settings)) as client:

        def chat(query, data):
            response = client.post(
                "/v1/chat",
                headers=auth_headers,
                json={
                    "user": S.end_user_id,
                    "query": query,
                    "inputs": data,
                    "conversation_id": "",
                    "response_mode": "blocking",
                },
            )
            assert response.status_code == 200
            return response.json()["conversation_id"]

        original = chat(HABIT, inputs)
        assert receipt(model)["status"] == "success"
        assert chat("我平时什么时候锻炼？", inputs) != original
        assert HABIT in model.seen[-1][0].content
        chat("我平时什么时候锻炼？", dict(inputs, identity="学生"))
        assert HEALTH_TOOL not in model.seen_tools[-1]
        assert HABIT not in model.seen[-1][0].content
        other = dict(inputs, verified_patient_self=True, scope_hash=S.scope_hash)
        other.pop("identity_context_token", None)
        if signed:
            other.pop("patient_identity")
        else:
            other["space_id"] = "other"
        chat("我平时什么时候锻炼？", other)
        assert (HEALTH_TOOL in model.seen_tools[-1]) is not signed
        assert HABIT not in model.seen[-1][0].content


def test_health_write_no_confirmation_scoped_recall_update_and_m2():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            first = "我对青霉素过敏"
            saved = await talk(c, first, "a", save(first, "allergy"))
            assert HEALTH_TOOL in saved.seen_tools[0]
            result = receipt(saved)
            assert result["status"] == "success" and result["version"] == 1
            assert first in saved.seen[-1][0].content
            ambiguous = "我还对花生过敏"
            more = await talk(
                c,
                ambiguous,
                "add",
                recall_allergy(memory_only=False),
                save(ambiguous, "allergy", result, eligible=False),
            )
            assert receipt(more)["status"] == "error"
            assert "confirmation_required" not in str(saved.seen)
            repeat = receipt(await talk(c, first, "b", save(first, "allergy")))
            assert repeat == dict(result, code="unchanged", change="unchanged", previous_version=1)
            corrected = "我没有青霉素过敏史"
            second = await talk(
                c,
                "更正一下，" + corrected,
                "c",
                recall_allergy(memory_only=False),
                save(corrected, "allergy", result),
            )
            updated = receipt(second)
            assert updated["memory_id"] == result["memory_id"] and updated["version"] == 2
            assert first in second.seen[1][0].content
            assert first not in second.seen[-1][0].content
            stale = await talk(
                c, first, "d", recall_allergy(memory_only=False), save(first, "allergy", result)
            )
            assert receipt(stale)["code"] == "memory_version_conflict"

            for i, other in enumerate(
                (
                    SCOPE,
                    bound_patient(patient_scope("tenant", "actor", "333")),
                    replace(S, space_id="other"),
                    bound_patient(patient_scope("tenant", "other", "3799")),
                    replace(S, client_id="secondary"),
                    replace(S, tenant_id="other"),
                    bound_patient(
                        patient_scope(
                            "tenant",
                            "actor",
                            "3799",
                            data_scope="current_tenant",
                            current_business_id=7,
                        )
                    ),
                    replace(S, role="clinician"),
                )
            ):
                denied = other is SCOPE or other.role != "patient"
                actions = () if denied else (recall_allergy(),)
                model = await talk(c, "我之前说过什么过敏情况？", f"p{i}", *actions, scope=other)
                assert corrected not in str(model.seen)
                if denied:
                    assert HEALTH_TOOL not in model.seen_tools[0]
                    assert "read_patient_memory" not in model.seen_tools[0]

            ctx = context(c, "我之前说过什么过敏情况？", scope=bind_access_scope(S, c.settings))
            trace = trace_for(ctx)
            model = activate(c, [recall_allergy(), AIMessage("按已知情况答复。")])
            with trace.bind():
                await Flow(c.application).execute(ctx)
            assert corrected not in model.seen[0][0].content
            assert corrected in model.seen[-1][0].content
            assert "本人自述" in model.seen[-1][0].content
            raw = json.dumps(trace.records, ensure_ascii=False)
            assert corrected not in raw and "<patient_health_memory>" not in raw
            assert "[restricted_memory]" in raw

    asyncio.run(check())


def test_rejected_tool_arguments_do_not_write_even_if_model_calls_tool():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            for i, (query, call) in enumerate(
                [
                    ("我没有糖尿病", save("我有糖尿病", "condition", eligible=False)),
                    ("我妈妈有糖尿病", save("我妈妈有糖尿病", "condition", eligible=False)),
                    ("我有糖尿病，别保存", save("我有糖尿病", "condition", eligible=False)),
                    (
                        "我有糖尿病",
                        tool_call(
                            HEALTH_TOOL,
                            {
                                "content": {"kind": "condition", "statement": "我有糖尿病"},
                                "confirmed": True,
                            },
                        ),
                    ),
                    ("我有糖尿病", tool_call(HEALTH_TOOL, {"action": "delete"})),
                ]
            ):
                assert receipt(await talk(c, query, str(i), call))["status"] == "error"
            reader = await talk(c, "我有糖尿病史吗？", "read", read_memory("health"))
            assert '"statement":"我有糖尿病"' not in reader.seen[-1][0].content

    asyncio.run(check())


def test_live_semantic_recall_once_per_turn_and_failure_fallback():
    async def check():
        calls = []

        def encode(req):
            data = json.loads(req.content)
            calls.extend(data["input"])
            return httpx.Response(
                200,
                json={
                    "data": [{"index": i, "embedding": [1, 0]} for i in range(len(data["input"]))]
                },
            )

        async with (
            runtime(**VECTORS) as (c, _),
            httpx.AsyncClient(transport=httpx.MockTransport(encode)) as mock,
        ):
            health = c.patient_memory.health
            emb = health.embedding
            await emb.close()
            emb._client = mock
            written = await talk(c, "请记住，" + HABIT + "。", "write", save(HABIT))
            assert receipt(written)["status"] == "success"
            assert HABIT in calls  # 与持久化的摘要相同，不从本轮问题补回标点。
            calls.clear()
            model = await talk(
                c,
                PARAPHRASE,
                "semantic",
                recall_activity(memory_only=False),
                tool_call(TOOL_NAME, preference()),
            )
            assert calls == [ACTIVITY_QUERY]
            assert len(model.seen) == 3
            assert HABIT not in model.seen[0][0].content
            for step in model.seen[1:]:
                assert HABIT in step[0].content
            calls.clear()
            other = await talk(
                c, PARAPHRASE, "space", recall_activity(), scope=replace(S, space_id="new")
            )
            assert HABIT not in str(other.seen)
            assert not calls
            for i, query in enumerate(
                ("你好", "帮我打开聊天记录", "下载健康报告", "运动 token=123", PARAPHRASE)
            ):
                model = await talk(c, query, f"skip{i}")
                assert HABIT not in str(model.seen)
            for i, summary in enumerate((None, "", PARAPHRASE, "运动 token=123", "密码为1234")):
                local = await talk(c, PARAPHRASE, f"local{i}", recall_activity(summary))
                assert HABIT in local.seen[-1][0].content
            complete = await talk(c, PARAPHRASE, "complete", read_memory("habits"))
            assert HABIT in complete.seen[-1][0].content
            assert not calls
            emb.query = AsyncMock(side_effect=TimeoutError)
            fallback = await talk(c, PARAPHRASE, "fallback", recall_activity())
            emb.query.assert_awaited_once_with(ACTIVITY_QUERY)
            assert HABIT in fallback.seen[-1][0].content

    asyncio.run(check())


def test_recalled_habit_is_not_a_general_knowledge_question(monkeypatch):
    async def check():
        async with runtime(**VECTORS) as (c, _):
            encode = AsyncMock(return_value=[[1, 0]])
            monkeypatch.setattr(c.patient_memory.health.embedding, "_encode", encode)
            habit = "我每天晚饭后散步半小时来提升体能"
            await talk(c, habit, "save", save(habit))
            query = "我每天晚饭后花半小时提升体能的生活习惯是什么？"
            personal = await talk(c, query, "personal", recall_activity())
            prompt = personal.seen[0][0].content
            assert habit not in prompt and load_template("memory_knowledge").text in prompt
            assert "本轮用户输入是介绍" not in prompt
            assert "search_knowledge" not in personal.seen_tools[-1]
            assert habit in personal.seen[-1][0].content
            for i, question in enumerate(
                ("如何提升体能？", "我的运动习惯是什么，怎么改善？", "我应该养成的运动习惯是什么？")
            ):
                mixed = await talk(c, question, f"general-{i}")
                assert "search_knowledge" in mixed.seen_tools[0]
                assert "先检索知识资料" in mixed.seen[0][0].content

    asyncio.run(check())


def test_siliconflow_outage_is_invisible_to_agent_and_preserves_p1(caplog):
    config = {
        **VECTORS,
        "patient_embedding_url": "https://api.siliconflow.cn/v1/embeddings",
        "patient_embedding_api_key": "synthetic-embedding-key",
        "patient_embedding_model": "BAAI/bge-m3",
        "patient_embedding_dim": 1024,
    }
    calls = []

    def encode(req):
        calls.append(json.loads(req.content)["input"])
        if len(calls) == 1:
            return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1] * 1024}]})
        return httpx.Response(400, json={"code": 30001, "message": "private provider error"})

    async def check():
        async with (
            runtime(**config) as (c, _),
            httpx.AsyncClient(transport=httpx.MockTransport(encode)) as mock,
        ):
            emb = c.patient_memory.health.embedding
            await emb.close()
            emb._client = mock
            assert receipt(await talk(c, HABIT, "seed", save(HABIT)))["status"] == "success"
            question = "我平时怎么锻炼？"
            fallback = await talk(c, question, "offline", recall_activity())
            assert emb.paused and HABIT in fallback.seen[-1][0].content
            assert {HEALTH_TOOL, TOOL_NAME}.issubset(fallback.seen_tools[0])
            assert HABIT not in str((await talk(c, PARAPHRASE, "no-semantic")).seen)
            second = "我通常晚上十点睡觉"
            saved = await talk(c, second, "save", save(second, topic="sleep"))
            assert receipt(saved)["status"] == "success"
            reader = await talk(c, "我平时几点睡觉？", "read", recall_activity("就寝时间"))
            assert second in reader.seen[-1][0].content
            assert calls == [[HABIT], [ACTIVITY_QUERY]]
            prompt = str([m.seen for m in (fallback, saved, reader)])
            for marker in ("30001", "private provider error", "synthetic-embedding-key"):
                assert marker not in prompt and marker not in caplog.text
            assert "embedding_unavailable" not in prompt and "记忆暂时不可用" not in prompt

        async with runtime(**{**config, "patient_embedding_api_key": ""}) as (c, _):
            assert c.patient_memory.health.embedding is None
            assert receipt(await talk(c, HABIT, "no-key", save(HABIT)))["status"] == "success"

    asyncio.run(check())


@pytest.mark.parametrize(
    "scope",
    [
        replace(S, agent_kind="consultation_room"),
        replace(S, agent_kind="ai_summary"),
        replace(S, agent_kind="ai_consultation"),
        replace(S, agent_kind="ai_medical_order"),
        replace(S, agent_kind="ai_prescription"),
        replace(S, agent_kind="ai_realtime_analysis"),
        replace(S, consultation_id="room"),
        replace(S, client_flow="ai_summary"),
        replace(S, role="clinician"),
        replace(S, role="operator"),
        replace(S, role="student"),
        replace(S, allowed_tools=frozenset({TOOL_NAME})),
        SCOPE,
        replace(S, identity_context_token="", allow_unsigned_patient_identity=True),
    ],
)
def test_patient_only_even_with_policy_fallback(scope):
    settings = AppTestSettings(patient_memory_enabled=True, disable_capability_policy=True)
    ctx = SimpleNamespace(scope=scope, settings=settings, health_memory_unavailable=False)
    assert not memory_enabled(ctx, HEALTH_TOOL)
    assert not tool_allowed(ctx, HEALTH_TOOL)
    assert denial(scope, settings, HEALTH_TOOL)


def test_memory_history_removes_provider_blocks_but_keeps_dialogue_and_evidence():
    marker = "private_tool_argument"
    block = {"type": "tool_use", "id": "health", "name": HEALTH_TOOL, "input": {"x": marker}}
    message = AIMessage(
        content=[block, {"type": "text", "text": "可见回答"}],
        invalid_tool_calls=[{"name": HEALTH_TOOL, "args": marker, "id": "invalid"}],
        additional_kwargs={
            "tool_calls": [{"id": "health", "function": {"name": HEALTH_TOOL, "arguments": marker}}]
        },
    )
    past = [
        HumanMessage("原始输入"),
        message,
        ToolMessage(marker, tool_call_id="health"),
        ToolMessage(marker, tool_call_id="unmatched", name=HEALTH_TOOL),
        ToolMessage("业务证据", tool_call_id="other", name="ordinary"),
    ]
    for clean in (
        without_health_calls(past),
        project_preference_history(past + [HumanMessage("新问题")]),
    ):
        assert marker not in str(clean)
        assert all(text in str(clean) for text in ("原始输入", "可见回答", "业务证据"))
    assert marker in str(message)


def test_postgres_agent_round_trip_and_vector_after_restart(monkeypatch):
    dsn = os.environ.get("META_AGENT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("需要独立的 META_AGENT_TEST_POSTGRES_DSN")
    assert urlsplit(dsn).path in ("/metaagent_test", "/meta_agent_test")

    async def check():
        from psycopg import AsyncConnection

        from meta_agent.infrastructure.container import create_container
        from meta_agent.infrastructure.migrate import migrate
        from meta_agent.memory.embedding import EmbeddingService

        settings = AppTestSettings(
            app_env="test", persistence_backend="postgres", postgres_dsn=dsn, **VECTORS
        )
        scope = replace(S, tenant_id=str(uuid4()))
        async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
            ext = await conn.execute("SELECT to_regtype('public.vector')")
            if not (await ext.fetchone())[0]:
                pytest.skip("隔离库未安装 pgvector")
            await migrate(settings)
            await migrate(settings)

            async def encode(self, texts):
                return [[1, 0] for _ in texts]

            monkeypatch.setattr(EmbeddingService, "_encode", encode)
            c = await create_container(settings)
            try:
                c.application.backend = Backend()
                result = await talk(c, HABIT, "pg-write", save(HABIT), scope=scope)
                saved = receipt(result)
                assert saved["status"] == "success"
                memory_id = saved["memory_id"]
                sql = "SELECT count(*) FROM memory.agent_memory_embedding WHERE memory_id=%s"
                cursor = await conn.execute(sql, (memory_id,))
                assert (await cursor.fetchone())[0] == 1
            finally:
                await c.close()

            c = await create_container(settings)
            try:
                c.application.backend = Backend()
                model = await talk(c, PARAPHRASE, "pg-read", recall_activity(), scope=scope)
                assert HABIT in model.seen[-1][0].content
                recall = await talk(
                    c,
                    "我有哪些运动习惯？",
                    "pg-habits",
                    read_memory("habits", topic="activity"),
                    scope=scope,
                )
                assert HABIT in recall.seen[-1][0].content
                diet = await talk(
                    c, "我的饮食习惯？", "pg-diet", read_memory("habits", topic="diet"), scope=scope
                )
                assert HABIT not in diet.seen[-1][0].content
                await conn.execute(
                    "UPDATE memory.patient_health_memory SET state='inactive' WHERE memory_id=%s",
                    (memory_id,),
                )
                model = await talk(c, PARAPHRASE, "pg-hidden", recall_activity(), scope=scope)
                assert HABIT not in str(model.seen)
            finally:
                await c.close()
                await conn.execute(
                    "DELETE FROM memory.patient_health_memory WHERE memory_id=%s", (memory_id,)
                )

    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)


def test_health_history_projection_preserves_m1_and_all_four_requested_habits():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            items = [f"我每周散步{n}次" for n in range(1, 5)]
            for i, text in enumerate(items):
                activate(c, [save(text), AIMessage("已记录。")])
                run = await c.application.execute(request(text, str(i), scope=S, conversation="c"))
                assert run.record.status == "succeeded"
                history = await c.repository.conversation(run.context.scope.thread_id("c"))
                assert history.turns[-1]["user"] == text
                assert history.turns[-1]["assistant"] == "明白了。"
                assert HEALTH_TOOL not in str(history.agent_messages)
            read = tool_call("read_patient_memory", {"mode": "complete", "categories": ["routine"]})
            model = await talk(c, "请列出全部运动习惯。", "all-four", read)
            prompt = model.seen[-1][0].content
            assert all(text in prompt for text in items)
            assert "<patient_health_memory>" in prompt
            receipt = next(
                m
                for m in model.seen[-1]
                if isinstance(m, ToolMessage) and m.name == "read_patient_memory"
            )
            assert json.loads(receipt.content) == {
                "status": "success",
                "item_count": len(items),
                "coverage": "complete",
                "result_location": "patient_health_memory.items",
            }

    asyncio.run(check())


def test_unavailable_vector_index_keeps_explicit_structured_recall(monkeypatch):
    from meta_agent.memory.health_store import InMemoryHealthRepository

    async def unavailable(self):
        raise RuntimeError("test vector unavailable")

    monkeypatch.setattr(InMemoryHealthRepository, "vector_ready", unavailable)

    async def check():
        async with runtime(**VECTORS) as (c, _):
            assert c.patient_memory.health.embedding is None
            assert receipt(await talk(c, HABIT, "write", save(HABIT)))["status"] == "success"
            model = await talk(c, "我平时怎么锻炼？", "read", recall_activity())
            assert HABIT in model.seen[-1][0].content

    asyncio.run(check())


def test_health_authorization_is_independent_of_preference_whitelist():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            scope = replace(S, allowed_tools=frozenset({HEALTH_TOOL, "get_patient_profile"}))
            model = await talk(c, HABIT, "health-only", save(HABIT), scope=scope)
            assert HEALTH_TOOL in model.seen_tools[0] and TOOL_NAME not in model.seen_tools[0]
            assert receipt(model)["status"] == "success"
            assert "<patient_response_preferences>" not in model.seen[0][0].content

    asyncio.run(check())


def test_scoped_recall_keeps_the_available_source_when_the_other_is_down(monkeypatch):
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            await talk(c, HABIT, "habit", save(HABIT))
            await talk(c, "以后说简短点", "length", tool_call(TOOL_NAME, preference()))
            with monkeypatch.context() as patch:
                failed = AsyncMock(side_effect=RuntimeError("private failure"))
                patch.setattr(c.patient_memory.health.repository, "by_kind", failed)
                model = await talk(
                    c, "聊运动时我喜欢什么回复方式？", "style", read_memory("preferences")
                )
                failed.assert_not_awaited()
                assert '"value":"short"' in model.seen[-1][0].content
                model = await talk(
                    c, "习惯和回复偏好呢？", "mixed", read_memory("habits", also="preferences")
                )
                failed.assert_awaited_once()
                assert HABIT not in str(model.seen)
                assert '"value":"short"' in model.seen[-1][0].content
                assert "private failure" not in str(model.seen)
            failed = AsyncMock(side_effect=RuntimeError("private failure"))
            monkeypatch.setattr(c.patient_memory.repository, "snapshot", failed)
            model = await talk(
                c, "我的爱好和交流要求呢？", "both", read_memory("habits", also="preferences")
            )
            failed.assert_awaited_once()
            assert TOOL_NAME not in model.seen_tools[0]
            assert HABIT in model.seen[-1][0].content
            assert "<recalled_preferences>" not in model.seen[-1][0].content
            assert "private failure" not in str(model.seen)

    asyncio.run(check())


def test_agent_can_request_only_own_habits_in_fresh_conversation_without_embedding():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            fact = "我早上喜欢散散步，大约半小时。"
            await talk(c, fact, "habit-source", save(fact))
            private = "我对花生过敏。"
            await talk(c, private, "allergy-source", save(private, "allergy"))
            for i, query in enumerate(("你知道我平时的习惯了吧？", "你知道我有哪些习惯吗？")):
                model = await talk(c, query, f"new-chat-{i}", read_memory("habits"))
                assert "read_patient_memory" in model.seen_tools[0]
                assert fact not in model.seen[0][0].content
                assert fact in model.seen[-1][0].content
                assert private not in model.seen[-1][0].content
                assert "read_patient_memory" in model.seen_tools[-1]
                assert {TOOL_NAME, HEALTH_TOOL}.isdisjoint(model.seen_tools[-1])
                assert all(fact not in str(m.content) for m in model.seen[-1][1:])
            other = await talk(
                c,
                "我平时喜欢什么？",
                "other-space",
                read_memory("habits"),
                scope=replace(S, space_id="elsewhere"),
            )
            assert fact not in str(other.seen)
            unbound = await talk(c, "我有哪些习惯？", "unbound-habits", scope=SCOPE)
            assert "read_patient_memory" not in unbound.seen_tools[0]
            assert len(c.patient_memory.health.repository._rows) == 2

    asyncio.run(check())


def test_agent_can_recall_style_and_habits_without_disclosing_medical_facts():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            await talk(c, "以后说简短点", "length", tool_call(TOOL_NAME, preference()))
            await talk(
                c, "请一直用温和的语气", "tone", tool_call(TOOL_NAME, preference("warm", "tone"))
            )
            habit = "我平时早上散步约半小时。"
            goal = "我希望每周游泳两次。"
            allergy = "我对花生过敏。"
            await talk(c, habit, "walk", save(habit))
            await talk(c, goal, "goal", save(goal, "goal"))
            await talk(c, allergy, "allergy", save(allergy, "allergy"))
            for category, query, expected in (
                ("preferences", "我喜欢你怎么回答？", set()),
                ("habits", "我的习惯呢？", {habit}),
                ("goals", "我的目标呢？", {goal}),
                ("all", "你知道我的喜好和回复偏好吗？", {habit, goal}),
                ("health", "我上次提到的过敏呢？", {allergy}),
            ):
                args = {"topic": "allergy"} if category == "health" else {}
                model = await talk(c, query, f"recall-{category}", read_memory(category, **args))
                prompt = model.seen[-1][0].content
                explicit = category in ("preferences", "all")
                assert "<response_style>" in prompt and "回答简短些" in prompt
                assert ('"key":"answer_length","value":"short"' in prompt) == explicit
                assert ('"key":"tone","value":"warm"' in prompt) == explicit
                assert {fact for fact in (habit, goal, allergy) if fact in prompt} == expected
                assert "read_patient_memory" in model.seen_tools[-1]
                assert {TOOL_NAME, HEALTH_TOOL}.isdisjoint(model.seen_tools[-1])
                assert "search_knowledge" not in model.seen_tools[-1]
                assert all(habit not in str(m.content) for m in model.seen[-1][1:])
            pair = await talk(
                c, "我的喜好和交流要求呢？", "pair", read_memory("habits", also="preferences")
            )
            prompt = pair.seen[-1][0].content
            assert habit in prompt and "<recalled_preferences>" in prompt
            assert goal not in prompt and allergy not in prompt
            mixed = await talk(
                c,
                "我的习惯怎么样，怎么改善？",
                "with-advice",
                read_memory("habits", memory_only=False),
            )
            assert "search_knowledge" in mixed.seen_tools[-1]
            assert {TOOL_NAME, HEALTH_TOOL}.issubset(mixed.seen_tools[-1])
            assert len(c.patient_memory.health.repository._rows) == 3

    asyncio.run(check())


def test_complete_recall_filters_by_topic_and_keeps_style_private():
    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            diet = "我下午习惯喝豆浆。"
            await talk(c, diet, "diet", save(diet, topic="diet"))
            for i, fact in enumerate(("我周末常爬山。", "我平时喜欢打球。", "我每天散步。")):
                await talk(c, fact, f"activity-{i}", save(fact))
            await talk(
                c, "我打算每天喝奶。", "goal", save("我打算每天喝奶。", "goal", topic="diet")
            )
            recall = await talk(c, "我的喜好呢？", "recall", read_memory("habits", topic="diet"))
            prompt = recall.seen[-1][0].content
            assert diet in prompt and prompt.count('"kind":"routine"') == 1
            assert '"kind":"goal"' not in prompt and "<recalled_preferences>" not in prompt
            block = prompt.split("<patient_health_memory>")[1].split("</patient_health_memory>")[0]
            assert '"id":' not in block and '"version":' not in block
            assert "当前没有已保存" not in prompt
            assert all(diet not in str(m.content) for m in recall.seen[-1][1:])
            assert len(c.patient_memory.health.repository._rows) == 5

    asyncio.run(check())


@pytest.mark.parametrize(
    "args",
    [
        {"category": "all", "topic": "condition"},
        {"category": "preferences", "topic": "diet"},
        {"category": "habits", "topic": "medication"},
        {"category": "health", "also": "preferences"},
        {"category": "goals", "also": "health"},
        {"category": "preferences", "also": "habits", "topic": "voice"},
        {"category": "habits", "patient_id": "someone-else"},
    ],
)
def test_read_scope_rejects_unrelated_topics_and_identity_overrides(args):
    with pytest.raises(ValidationError):
        MemoryReadArgs.model_validate(args)


def test_patient_memory_ref_shares_habits_across_entries_without_sharing_reports():
    ref = "patient_memory_v1_" + "a" * 32

    def resolved(scope, memory_ref=ref):
        body = demo_response("resolve_patient_identity", scope.patient_payload({}))
        body["data"]["patient_memory_ref"] = memory_ref
        bound = scope.bind(body)
        assert bound.scope_hash == scope.scope_hash
        assert bound.patient_payload({}) == scope.patient_payload({})
        return bound

    writer = resolved(S)
    reader = resolved(
        replace(
            bound_patient(
                patient_scope(
                    S.tenant_id,
                    "mobile-user",
                    "mobile-login",
                    identity_type="login_name",
                    data_scope="current_tenant",
                    current_business_id=7,
                    space_id="hospital",
                )
            ),
            client_id="secondary",
        )
    )
    assert writer.patient_ref != reader.patient_ref and writer.scope_hash != reader.scope_hash
    payload = writer.patient_payload({})
    report = attach_synthetic_scope(report_response(payload), payload)
    validate_patient_envelope(writer, report["tool_name"], report)
    with pytest.raises(DomainError) as exc:
        validate_patient_envelope(reader, report["tool_name"], report)
    assert exc.value.code == "patient_scope_mismatch"

    inputs = {
        "patient_identity": S.patient_identity.model_dump(),
        "identity_context_token": S.identity_context_token,
        "patient_memory_ref": ref,
    }
    spoof = trusted_scope_from_inputs(inputs, S.end_user_id, S.tenant_id)
    assert spoof.patient_memory_ref is None
    legacy = spoof.bind(demo_response("resolve_patient_identity", spoof.patient_payload({})))
    assert legacy.patient_memory_ref is None

    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            saved = receipt(await talk(c, HABIT, "write", save(HABIT), scope=writer))
            assert saved["code"] == "saved"
            question = "我之前说过什么习惯？"
            model = await talk(c, question, "read", read_memory("habits"), scope=reader)
            assert HABIT in model.seen[-1][0].content
            same = receipt(await talk(c, HABIT, "repeat", save(HABIT), scope=reader))
            assert same["code"] == "unchanged" and same["memory_id"] == saved["memory_id"]
            assert same["version"] == saved["version"] == 1
            other = bound_patient(patient_scope(S.tenant_id, S.end_user_id, "333"))
            for i, scope in enumerate(
                (
                    resolved(other, "patient_memory_v1_" + "b" * 32),
                    replace(writer, tenant_id="another-platform"),
                    legacy,
                )
            ):
                model = await talk(c, question, f"isolated-{i}", read_memory("habits"), scope=scope)
                assert "read_patient_memory" in model.seen_tools[0]
                assert HABIT not in str(model.seen)

    asyncio.run(check())


def test_patient_memory_ref_adopts_only_the_current_legacy_binding():
    body = demo_response("resolve_patient_identity", S.patient_payload({}))
    body["data"]["patient_memory_ref"] = "patient_memory_v1_" + "c" * 32
    bound = S.bind(body)
    mobile = replace(bound, client_id="secondary")

    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            saved = receipt(await talk(c, HABIT, "legacy", save(HABIT), scope=S))
            question = "我平时有什么习惯？"
            for rid, scope, found in (
                ("before", mobile, False),
                ("adopt", bound, True),
                ("shared", mobile, True),
                ("moved", S, False),
            ):
                model = await talk(c, question, rid, read_memory("habits"), scope=scope)
                assert (HABIT in model.seen[-1][0].content) is found
            same = receipt(await talk(c, HABIT, "after-adopt", save(HABIT), scope=mobile))
            assert same["memory_id"] == saved["memory_id"]
            assert same["code"] == "unchanged" and same["version"] == saved["version"]

    asyncio.run(check())
