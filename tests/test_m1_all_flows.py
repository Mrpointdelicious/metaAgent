"""
创建日期：2026-12-17
文件功能：M1 在真实 HTTP 分流、授权、会话选择与持久化链路中的跨场景回归。
"""

import asyncio
import json
import os
import sys
import time
from contextlib import ExitStack, contextmanager
from functools import partial
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from meta_agent.agent.tools import tool_allowed
from meta_agent.api.security import ClientIdentity
from meta_agent.app import create_app
from meta_agent.application.service import ApplicationRequest
from meta_agent.domains.routing import CLINICAL_BRANCHES
from meta_agent.flows.consultation_room import subtasks
from meta_agent.flows.consultation_room.prompts import CATEGORIES
from meta_agent.memory.schemas import TOOL_NAME, memory_enabled
from meta_agent.orchestration.capabilities import CLINICAL_TASKS
from meta_agent.orchestration.resources import verify_resource
from tests.helpers.identity import patient_scope
from tests.helpers.runtime import runtime
from tests.helpers.settings import AppTestSettings
from tests.test_consultation_sessions import activate, category
from tests.test_patient_memory import activate as activate_with_preferences
from tests.test_single_agent import tool_call

FIXED = (
    "ai_consultation",
    "ai_medical_order",
    "ai_prescription",
    "ai_realtime_analysis",
    "ai_summary",
)
FLOWS = ("default", "consultation_room", *FIXED)
DSN = os.getenv("META_AGENT_TEST_POSTGRES_DSN", "")
PRIVATE = (
    "prescription-secret",
    "summary-secret",
    "proof-visit-a",
    "13000000005",
    "13000000006",
    "private-event-detail",
)


def _authority(request):
    """仅替换业务授权后端，保留真实授权校验和作用域计算。"""
    req = json.loads(request.content)
    visit = req["consultation_id"]
    if req["resource_context_token"] != f"proof-{visit}":
        return httpx.Response(403)
    return httpx.Response(
        200,
        json={
            **{key: req[key] for key in ("user", "tenant_id", "role", "client_id")},
            "consultation_id": visit,
            "patient_ref": f"subject-{visit}",
            "patient_phone": "13000000005",
            "requester_phone": "13000000006",
            "capabilities": sorted(set(CLINICAL_TASKS.values())),
            "expires_at": int(time.time()) + 3600,
        },
    )


def _access(user, branch, visit="visit-a"):
    inputs = {"identity": "医生"}
    if branch == "default":
        inputs["pos"] = "大厅"
    else:
        inputs.update(consultation_id=visit, resource_context_token=f"proof-{visit}")
        if branch == "consultation_room":
            inputs["pos"] = "问诊房间"
        elif branch == "ai_consultation":
            inputs["pos"] = "大厅"
    return {"user": user, "inputs": inputs}


def _headers(branch):
    name = branch if branch in FIXED else "primary"
    return {"Authorization": f"Bearer m1-token-{name}"}


@contextmanager
def _without_preferences(container, model):
    """问诊仍有业务会话和 M1 历史，但不能读写长期偏好或向模型提供记忆工具。"""
    service = container.patient_memory
    with ExitStack() as stack:
        calls = [
            stack.enter_context(patch.object(obj, name, wraps=getattr(obj, name)))
            for obj, name in (
                (service, "model_context"),
                (service, "wrap_tool_call"),
                (service.repository, "snapshot"),
                (service.repository, "apply"),
            )
        ]
        yield
        for call in calls:
            call.assert_not_called()
        assert all(TOOL_NAME not in names for names in model.seen_tools)
        assert "<patient_response_preferences>" not in str(model.seen)


def _exercise_round(client, user, sessions, number):
    container = client.app.state.container
    app = container.application
    activate(container, [f"普通回答{number}", category(), f"问诊室回答{number}"])

    # 保留五个功能令牌的流程注册、能力检查、状态记录和事件投递，只替换外部业务管线。
    async def pipeline(ctx, model):
        branch = ctx.scope.agent_kind
        assert [t["user"] for t in ctx.memory.turns] == ([] if number == 1 else [f"{branch}问题1"])
        if branch == "ai_prescription":
            assert ctx.flow_inputs["token"] == "prescription-secret"
        if branch == "ai_summary":
            assert ctx.flow_inputs["dialogue"] == "summary-secret"
        text = f"{branch}回答{number}"
        results = {
            "ai_medical_order": {
                "ChiefComplaint": text,
                "Diagnosis": "合成诊断",
                "Management": "合成建议",
                "extra": "private-event-detail",
            },
            "ai_prescription": {
                "online_prescriptions": [{"data": "private-event-detail"}],
                "offline_prescriptions": [],
                "summary": text,
            },
            "ai_summary": {"part": text, "all": text},
            "ai_realtime_analysis": {
                "event": "analysis_record",
                "display_text": text,
                "payload": {"data": "private-event-detail"},
            },
        }
        return json.dumps(results[branch], ensure_ascii=False) if branch in results else text

    for branch in FIXED:
        app.flows[branch]._pipeline = pipeline

    for branch in FLOWS:
        access = _access(user, branch)
        headers = _headers(branch)
        payload = {
            "user": user,
            "inputs": {
                **access["inputs"],
                "token": "prescription-secret",
                "dialogue": "summary-secret",
            },
            "conversation_id": sessions.get(branch, ""),
            "query": f"{branch}问题{number}",
            "response_mode": "blocking",
            "request_id": f"{user}-{branch}-{number}",
        }
        response = client.post("/v1/chat-messages", headers=headers, json=payload)
        assert response.status_code == 200, (branch, response.text)
        message = response.json()
        assert message["metadata"]["status"] == "succeeded", (branch, message)
        cid = message["conversation_id"]
        assert cid and sessions.setdefault(branch, cid) == cid
        retry = client.post("/v1/chat-messages", headers=headers, json=payload)
        assert retry.json()["task_id"] == message["task_id"]
        assert retry.json()["metadata"]["reused"]
        assert "private-event-detail" not in retry.text

        listed = client.post("/v1/conversations/query", headers=headers, json=access)
        assert listed.status_code == 200, (branch, listed.text)
        assert [(r["id"], r["agent_kind"]) for r in listed.json()["data"]] == [(cid, branch)]
        url = f"/v1/messages/query?conversation_id={cid}"
        response = client.post(url, headers=headers, json=access)
        assert response.status_code == 200, (branch, response.text)
        rows = response.json()["data"]
        expected = {"default": "普通", "consultation_room": "问诊室"}.get(branch, branch)
        assert [row["query"] for row in rows] == [f"{branch}问题{i}" for i in range(number, 0, -1)]
        for row, i in zip(rows, range(number, 0, -1), strict=True):
            assert row["id"] == f"{cid}:{i - 1}"
            assert f"{expected}回答{i}" in row["answer"]
        for secret in PRIVATE:
            assert secret not in listed.text + response.text
        other = (
            _access(user, branch, visit="visit-b")
            if branch != "default"
            else _access("other-user", branch)
        )
        assert client.post(url, headers=headers, json=other).status_code == 404
        other_client = _headers("default" if branch in FIXED else "ai_summary")
        assert client.post(url, headers=other_client, json=access).status_code == 404
    assert len(set(sessions.values())) == len(FLOWS)


def _check_stored_rows(user, sessions):
    """直接读两个持久表，防止仅在 API 输出层脱敏、去重或拼装历史。"""
    import psycopg

    with psycopg.connect(DSN) as db:
        rows = db.execute(
            """
            SELECT c.agent_kind, c.conversation_id, c.next_seq, c.last_turn_id,
                   t.seq, t.turn_id, to_jsonb(c)::text, to_jsonb(t)::text
            FROM chat.agent_conversation c
            JOIN chat.agent_conversation_turn t USING (thread_id)
            WHERE c.end_user_id = %s
            ORDER BY c.agent_kind, t.seq
            """,
            (user,),
        ).fetchall()
    assert [(row[0], row[4]) for row in rows] == [
        (name, seq) for name in sorted(FLOWS) for seq in (0, 1)
    ]
    for branch, cid, count, last_turn, seq, turn_id, header, body in rows:
        assert cid == sessions[branch] and count == 2
        assert (last_turn == turn_id) == (seq == 1)
        for secret in PRIVATE:
            assert secret not in header + body


@pytest.fixture
def flow_settings(monkeypatch):
    monkeypatch.setattr(
        "meta_agent.api.routes.verify_resource",
        partial(verify_resource, transport=httpx.MockTransport(_authority)),
    )
    return AppTestSettings(
        app_env="test",
        persistence_backend="memory",
        conversation_turn_limit=1,
        service_bearer_token="m1-token-primary",
        service_clients=[
            {"name": name, "token": f"m1-token-{name}", "flow": name} for name in FIXED
        ],
        resource_authorization_token="authority-test",
        resource_authorization_url="https://authority.test/check",
    )


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_all_chat_flows_store_and_resume_without_crossing_grants(flow_settings, backend):
    """PG 模式重开容器后继续全部七类会话，历史应超出仅一轮的在线上下文窗口。"""
    postgres = backend == "postgres"
    settings = flow_settings
    if postgres:
        if not DSN:
            pytest.skip("需要独立的 META_AGENT_TEST_POSTGRES_DSN")
        assert urlsplit(DSN).path == "/metaagent_test", "仅允许专用 metaagent_test 库"
        settings.persistence_backend = "postgres"
        settings.postgres_dsn = DSN
        settings.auto_setup_persistence = True

    def open_client():
        options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
        return TestClient(create_app(settings), backend_options=options)

    user = "m1-" + uuid4().hex
    sessions = {}
    with ExitStack() as stack:
        client = stack.enter_context(open_client())
        _exercise_round(client, user, sessions, 1)
        if postgres:
            stack.close()
            settings.auto_setup_persistence = False
            client = stack.enter_context(open_client())
        _exercise_round(client, user, sessions, 2)
    if postgres:
        _check_stored_rows(user, sessions)


def test_consultation_room_saves_every_task_as_a_read_only_turn(flow_settings, monkeypatch):
    """同一场问诊依次切换十类任务，历史只提供展示结果，不能重新触发临床事件。"""
    simulated = {
        "病历填写": ("run_medical_record", "medical_record_fill"),
        "邀请医生": ("run_invite_doctor", "doctor_recommendation"),
        "评估分析": ("run_analysis", "analysis_record"),
        "处方配置": ("run_prescription", "prescription_recommendation"),
        "量表测评": ("run_scale_assessment", "prescription_recommendation"),
        "医嘱填写": ("run_medical_order", "medical_advice_fill"),
    }
    tasks = ["基础问答", "指令功能", *simulated, "纪要总结", "结束问诊"]
    assert set(tasks) == CATEGORIES == subtasks.HANDLERS.keys()
    outputs = []
    for task in tasks:
        outputs.append(category(task))
        if task in simulated:
            handler, event = simulated[task]
            response = json.dumps(
                {
                    "event": event,
                    "display_text": f"[Answer:]{task}完成",
                    "payload": {"data": "private-event-detail"},
                },
                ensure_ascii=False,
            )
            monkeypatch.setattr(subtasks, handler, AsyncMock(return_value=response))
        elif task != "结束问诊":
            outputs.append(f"{task}完成")
    access = _access("m1-doctor", "consultation_room")
    flow_settings.patient_memory_enabled = True
    with (
        TestClient(create_app(flow_settings), headers=_headers("consultation_room")) as client,
        ExitStack() as stack,
    ):
        container = client.app.state.container
        model = activate_with_preferences(container, [AIMessage(text) for text in outputs])
        stack.enter_context(_without_preferences(container, model))
        cid = ""
        for task in tasks:
            result = client.post(
                "/v1/chat-messages",
                json={**access, "conversation_id": cid, "query": task, "response_mode": "blocking"},
            ).json()
            assert result["metadata"]["status"] == "succeeded", (task, result)
            if not cid:
                cid = result["conversation_id"]
            assert result["conversation_id"] == cid
        history = client.post("/v1/messages/query", params={"conversation_id": cid}, json=access)
        turns = history.json()["data"][::-1]
        assert [turn["query"] for turn in turns] == tasks
        assert "private-event-detail" not in history.text
        for turn in turns[:-1]:
            assert f"{turn['query']}完成" in turn["answer"]
        assert "是否结束本次问诊" in turns[-1]["answer"]
        for handler, _ in simulated.values():
            getattr(subtasks, handler).assert_awaited_once()


def test_patient_preferences_only_available_in_default_flow(monkeypatch):
    """同一已绑定患者在普通会话成功写入偏好后，进入任一问诊流程都不可使用偏好。"""
    monkeypatch.setattr("meta_agent.flows.ai_consultation.search_maxkb", AsyncMock(return_value={}))

    async def check():
        async with runtime(patient_memory_enabled=True, consultation_intent_llm=False) as (c, _):
            scope = patient_scope("tenant", "patient")
            model = activate_with_preferences(
                c,
                [
                    tool_call(
                        TOOL_NAME, {"content": {"key": "answer_length", "value": "detailed"}}
                    ),
                    AIMessage("已记住。"),
                ],
            )
            ordinary = await c.application.execute(
                ApplicationRequest("以后请详细回答", scope, "", "preference")
            )
            assert ordinary.record.status == "succeeded"
            assert TOOL_NAME in model.seen_tools[0]
            assert '"value":"detailed"' in model.seen[-1][0].content

            model = activate_with_preferences(
                c, [AIMessage(category()), AIMessage("问诊室回答"), AIMessage("AI 问诊回答")]
            )
            for branch in FIXED:
                monkeypatch.setattr(
                    c.application.flows[branch], "_pipeline", AsyncMock(return_value="临床答复")
                )
            with _without_preferences(c, model):
                assert {"consultation_room", *FIXED} == CLINICAL_BRANCHES
                for branch in ("consultation_room", *FIXED):
                    room = branch == "consultation_room"
                    run = await c.application.execute(
                        ApplicationRequest(
                            "irego怎么开机",
                            scope,
                            "",
                            branch,
                            raw_inputs={"pos": "问诊房间"} if room else {},
                            client=ClientIdentity("primary", flow="" if room else branch),
                        )
                    )
                    assert run.context.scope.agent_kind == branch
                    assert run.context.scope.has_patient
                    assert not memory_enabled(run.context)
                    assert not tool_allowed(run.context, TOOL_NAME)
                    # Dedicated flow credentials retain their five-key routing semantics.
                    # Patient preference tools must stay unavailable even when a flow runs.
                    assert run.record.completed and run.record.confirmed_status == "succeeded"
                assert len(model.seen) == 2

    asyncio.run(check())


@pytest.mark.parametrize("backend", ["memory", "postgres"])
def test_durable_history_and_bridge_survive_expiry_and_restart(flow_settings, backend):
    from tests.test_native_api import payload

    settings = flow_settings
    settings.chat_archive_enabled = True
    options = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    if backend == "postgres":
        if not DSN:
            pytest.skip("需要独立的 META_AGENT_TEST_POSTGRES_DSN")
        assert urlsplit(DSN).path == "/metaagent_test"
        settings.persistence_backend = "postgres"
        settings.postgres_dsn = DSN
        settings.auto_setup_persistence = True
    user = "m1-ttl-" + uuid4().hex
    headers = _headers("default")
    inputs = dict(
        identity="医生",
        pos="大厅",
        space_id="A",
        source_app="bridge",
        caller_conversation_id="outside",
    )
    msg = payload("甲问题", request_id=user + "-1", user=user, conversation_id="", inputs=inputs)
    path = "/v1/chat-messages"
    with ExitStack() as stack:

        def start():
            return stack.enter_context(TestClient(create_app(settings), backend_options=options))

        client = start()
        c = client.app.state.container
        activate(c, ["甲回答", "乙回答", "丙回答", "丁回答"])
        first = client.post(path, headers=headers, json=msg).json()
        cid = first["conversation_id"]
        key = first["task_id"]

        async def expire():
            await c.application.archive.drain()
            archive = await c.application.archive.store.get(key)
            owner, thread = archive["owner_key"], archive["thread_id"]
            assert await c.repository.context_snapshot(thread)
            await c.repository.put("conversations", thread, "state", {"turns": []}, -1)
            await c.repository.delete("conversation_index", owner, cid)
            await c.repository.delete("conversation_bindings_v2", owner, cid)
            await c.repository.cleanup()
            assert await c.repository.context_snapshot(thread) is None
            assert (await c.chat_history.get(owner, cid))["last_turn_id"] == key

        client.portal.call(expire)
        if backend == "postgres":
            stack.close()
            client = start()
            c = client.app.state.container
            activate(c, ["乙回答", "丙回答", "丁回答"])
        access = {"user": user, "inputs": inputs}

        def read(who, **extra):
            return client.post(
                "/v1/messages/query",
                headers=headers,
                params={"conversation_id": cid, **extra},
                json=who,
            )

        listing = client.post("/v1/conversations/query", headers=headers, json=access)
        assert [row["id"] for row in listing.json()["data"]] == [cid]
        assert read(access).json()["data"][0]["answer"] == "甲回答"
        assert read({**access, "user": "other"}).status_code == 404
        assert read({**access, "inputs": dict(inputs, space_id="B")}).status_code == 404
        second = client.post(
            path, headers=headers, json={**msg, "request_id": user + "-2", "query": "乙问题"}
        )
        assert second.json()["conversation_id"] == cid
        assert read(access, limit=1).json()["has_more"]
        assert read(access, limit=1, first_id=f"{cid}:1").json()["data"][0]["query"] == "甲问题"
        third = client.post(
            path,
            headers=headers,
            json={
                **msg,
                "request_id": user + "-3",
                "query": "丙问题",
                "inputs": {"identity": "医生", "pos": "大厅", "space_id": "A"},
                "conversation_id": cid,
            },
        )
        assert third.json()["conversation_id"] == cid
        assert [row["query"] for row in read(access).json()["data"]] == [
            "丙问题",
            "乙问题",
            "甲问题",
        ]
        other = client.post(
            path,
            headers=headers,
            json={
                **msg,
                "request_id": user + "-4",
                "query": "丁问题",
                "inputs": dict(inputs, space_id="B"),
            },
        )
        assert other.json()["conversation_id"] != cid
