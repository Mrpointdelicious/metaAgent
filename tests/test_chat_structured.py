"""
创建日期：2026-12-08
文件功能：验证 M1 同址双格式、首次业务交付、历史权限、跨格式重试与短期存储。
"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from referencing import Registry, Resource

from meta_agent.api.routes import stream_dify
from meta_agent.app import create_app
from meta_agent.application.service import ApplicationRun
from meta_agent.contracts import (
    AnswerView,
    ConversationState,
    RunRecord,
    TaskResult,
    TaskSpec,
    ValidatedPlan,
)
from meta_agent.events.stream import EventEmitter
from tests.helpers.identity import clinical_scope, operator_scope, patient_inputs
from tests.helpers.runtime import Backend, runtime, scene_response
from tests.helpers.settings import AppTestSettings
from tests.test_consultation_sessions import activate, category
from tests.test_remote_knowledge import SOURCES
from tests.test_single_agent import tool_call

ROOT = Path(__file__).parents[1] / "docs" / "chat-v2"
SCHEMA = json.loads((ROOT / "minimal/answer-extension.schema.json").read_text(encoding="utf-8"))
CONTENT = json.loads((ROOT / "content.schema.json").read_text(encoding="utf-8"))
REGISTRY = Registry().with_resources(
    [
        (urljoin(SCHEMA["$id"], "../content.schema.json"), Resource.from_contents(CONTENT)),
        (SCHEMA["$id"], Resource.from_contents(SCHEMA)),
    ]
)
VALIDATE = Draft202012Validator(SCHEMA, registry=REGISTRY).validate
READONLY = Draft202012Validator(
    {"$ref": SCHEMA["$id"] + "#/$defs/ReadOnlyAnswer"}, registry=REGISTRY
).validate
HEADERS = {"Authorization": "Bearer synthetic", "Origin": "https://ui.example.test"}
CHAT = "/v1/chat-messages"
FORMAT = "X-Chat-Response-Format"


def frames(response):
    return [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")
    ]


def payload(query="你好", **extra):
    return {
        "user": "actor",
        "query": query,
        "response_mode": "blocking",
        "inputs": {"role": "patient", "space_id": "space", "timestamp": "150.260"},
        **extra,
    }


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("path", [CHAT, "/compat/dify/v1/chat-messages", "/v1/chat"])
def test_same_url_cors_and_history(path, structured):
    settings = AppTestSettings(
        service_bearer_token="synthetic", chat_structured_response_enabled=structured
    )
    with TestClient(create_app(settings)) as client:
        activate(client.app.state.container, ["欢迎。"])
        options = client.options(path, headers={**HEADERS, "Access-Control-Request-Method": "POST"})
        assert (
            options.status_code == 200 and "POST" in options.headers["access-control-allow-methods"]
        )
        first = client.post(path, json=payload(), headers=HEADERS)
        assert first.status_code == 200
        body = first.json()
        assert "knowledge_retrieval" in body["metadata"]
        cid = body["conversation_id"]
        params = {"user": "actor", "role": "patient", "conversation_id": cid, "space_id": "space"}
        history = client.get("/v1/messages", params=params, headers=HEADERS)
        assert history.status_code == 200
        row = history.json()["data"][0]
        for response in (first, history):
            assert FORMAT in response.headers["access-control-expose-headers"]
            assert response.headers.get(FORMAT) == ("structured" if structured else None)
        for obj in (body, row):
            if structured:
                VALIDATE(obj)
                assert obj["answer"] == "欢迎。"
                assert obj["metadata"]["input_timestamp"] == "150.260"
            else:
                assert obj["answer"] == "[timestamp=150.260][Answer:]欢迎。"
        assert len(row) == (10 if structured else 9)


@pytest.mark.parametrize("mode", ["blocking", "streaming"])
def test_first_open_page_retry_rollback_and_native_snapshot(mode):
    settings = AppTestSettings(
        service_bearer_token="synthetic", chat_structured_response_enabled=True
    )
    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        activate(c, [tool_call("open_chat_history"), "已打开。"])
        body = payload("打开历史对话", response_mode=mode, request_id="open-once")
        response = client.post(CHAT, headers=HEADERS, json=body)
        assert response.headers[FORMAT] == "structured"
        items = frames(response) if mode == "streaming" else [response.json()]
        actions = []
        for frame in items:
            metadata = frame.get("metadata", {})
            if frame["event"] == "message":
                VALIDATE(frame)
                actions.extend(metadata.get("actions", []))
                assert "[web]" not in frame["answer"]
            else:
                assert not metadata.get("actions") and not metadata.get("clinical_events")
            if frame["event"] == "workflow_finished":
                READONLY(frame["data"]["outputs"])
        assert len(actions) == 1
        action = actions[0]
        assert action["type"] == "open_page" and action["command_order"] == 1
        assert "spaceId=space" in action["url"]
        aid = action["action_id"]
        assert items[-1]["metadata"]["action_delivery"][aid] == (
            "dispatched" if mode == "streaming" else "delivery_unknown"
        )
        retry = client.post(CHAT, headers=HEADERS, json=body).json()
        VALIDATE(retry)
        assert retry["metadata"]["reused"] and not retry["metadata"].get("actions")
        rid = retry["task_id"]
        native = client.post(
            f"/v1/runs/{rid}/status",
            headers=HEADERS,
            json={"user": body["user"], "inputs": body["inputs"]},
        )
        assert native.status_code == 200
        assert (
            aid not in native.text and "[web]" not in native.text and FORMAT not in native.headers
        )
        settings.chat_structured_response_enabled = False
        old = client.post(CHAT, headers=HEADERS, json=body)
        assert FORMAT not in old.headers and "[web]" not in old.text and aid not in old.text
        assert old.json()["metadata"]["reused"]
        rows = client.get(
            "/v1/messages",
            headers=HEADERS,
            params={
                "user": "actor",
                "role": "patient",
                "space_id": "space",
                "conversation_id": retry["conversation_id"],
            },
        ).json()["data"]
        assert len(rows) == 1 and "[web]" not in rows[0]["answer"]


@pytest.mark.parametrize("mode", ["blocking", "streaming"])
def test_consultation_scene_once_and_plain_replay(mode):
    settings = AppTestSettings(
        service_bearer_token="synthetic",
        chat_structured_response_enabled=True,
        scene_actions_enabled=True,
        public_scene_controls={"space": {7: {"[ClickPoint:]0"}}},
    )
    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        c.application.backend = backend = Backend()
        backend.overrides["navigate_scene"] = scene_response
        activate(
            c,
            [
                category("指令功能"),
                tool_call("navigate_scene", {"target": "打开个人中心"}),
                "已完成。",
            ],
        )
        data = payload("打开个人中心", response_mode=mode, request_id="scene")
        data["inputs"].update(pos="问诊房间", scene_version=7)
        response = client.post(CHAT, headers=HEADERS, json=data)
        items = frames(response) if mode == "streaming" else [response.json()]
        actions = []
        for frame in items:
            if frame["event"] == "message":
                VALIDATE(frame)
                assert "input_timestamp" not in frame.get("metadata", {})
                assert "[ClickPoint:]" not in frame["answer"]
                actions.extend(frame.get("metadata", {}).get("actions", []))
        assert len(actions) == 1 and actions[0]["command_code"] == "[ClickPoint:]0"
        assert items[-1]["metadata"]["action_delivery"][actions[0]["action_id"]] == (
            "dispatched" if mode == "streaming" else "delivery_unknown"
        )
        retry = client.post(CHAT, headers=HEADERS, json=data).json()
        VALIDATE(retry)
        assert len(backend.calls) == 1 and not retry["metadata"].get("actions")


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("source", ["remote", "local", "portfolio"])
def test_isolated_history_requires_explicit_scope_before_any_lookup(
    structured, source, monkeypatch
):
    config = {
        "remote": {"knowledge_sources": SOURCES},
        "local": {"knowledge_corpus_path": "synthetic-only"},
        "portfolio": {"portfolio_enabled": True},
    }[source]
    settings = AppTestSettings(
        service_bearer_token="synthetic", chat_structured_response_enabled=structured, **config
    )
    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        selector = c.application.conversations

        async def unexpected(*args, **kwargs):
            pytest.fail("缺失空间时不允许查库")

        with monkeypatch.context() as m:
            for name in ("list_page", "message_page", "migrate_history"):
                m.setattr(selector, name, unexpected)
            for base in ("/v1/conversations", "/v1/messages"):
                params = {"conversation_id": "x"} if base.endswith("messages") else {}
                for missing in (None, "", "   "):
                    space = {"space_id": missing} if missing is not None else {}
                    identity = {"user": "actor", "role": "patient"}
                    assert (
                        client.get(
                            base, headers=HEADERS, params={**identity, **params, **space}
                        ).status_code
                        == 422
                    )
                    assert (
                        client.post(
                            base + "/query",
                            headers=HEADERS,
                            params=params,
                            json={"user": "actor", "inputs": {"role": "patient", **space}},
                        ).status_code
                        == 422
                    )
        activate(c, ["第一空间。", "第二空间。", "无空间。"])
        ids = []
        for space in ("A", "B", ""):
            body = payload(inputs={"role": "patient", "spaceId": space})
            response = client.post(CHAT, json=body, headers=HEADERS)
            ids.append(response.json()["conversation_id"])
        params = {"user": "actor", "role": "patient", "space_id": "A"}
        listed = client.get("/v1/conversations", headers=HEADERS, params={**params, "limit": 1})
        assert [row["id"] for row in listed.json()["data"]] == ids[:1]
        assert not listed.json()["has_more"]
        for cid in ids[1:]:
            assert (
                client.get(
                    "/v1/messages", headers=HEADERS, params={**params, "conversation_id": cid}
                ).status_code
                == 404
            )
        assert (
            client.post(
                "/v1/messages/query",
                headers=HEADERS,
                params={"conversation_id": ids[0]},
                json={"user": "actor", "inputs": {"role": "patient", "spaceid": "A"}},
            ).status_code
            == 200
        )


@pytest.mark.parametrize("structured", [False, True])
def test_history_checks_patient_grant_and_institution(structured, monkeypatch):
    settings = AppTestSettings(
        service_bearer_token="synthetic",
        service_bearer_token_operator=SecretStr("operator"),
        patient_identity_require_token=False,
        chat_structured_response_enabled=structured,
    )

    async def grant(scope, token, _settings):
        if scope.role == "operator":
            return replace(scope, resource_grant=operator_scope().resource_grant)
        return clinical_scope(scope=scope)

    monkeypatch.setattr("meta_agent.api.routes.verify_resource", grant)
    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        activate(c, ["患者答复", category(), "就诊答复", "运营答复"])
        for actor, inputs, headers in (
            ("actor", patient_inputs(), HEADERS),
            (
                "doctor",
                {
                    "role": "clinician",
                    "consultation_id": "visit-a",
                    "pos": "问诊房间",
                    "resource_context_token": "proof",
                },
                HEADERS,
            ),
            (
                "operator",
                {
                    "role": "operator",
                    "tenant_id": "tenant",
                    "current_business_id": 1,
                    "resource_context_token": "proof",
                },
                {"Authorization": "Bearer operator"},
            ),
        ):
            data = payload(user=actor, inputs=inputs)
            first = client.post(CHAT, headers=headers, json=data)
            cid = first.json()["conversation_id"]
            params = {
                "user": actor,
                "role": inputs["role"],
                "tenant_id": inputs.get("tenant_id", settings.default_tenant_id),
            }
            assert (
                client.get("/v1/conversations", headers=headers, params=params).json()["data"] == []
            )
            assert (
                client.get(
                    "/v1/messages", headers=headers, params={**params, "conversation_id": cid}
                ).status_code
                == 404
            )
            allowed = client.post(
                "/v1/messages/query",
                headers=headers,
                params={"conversation_id": cid},
                json={"user": actor, "inputs": inputs},
            )
            assert allowed.status_code == 200 and allowed.json()["data"], actor


def test_runtime_views_ttl_and_sensitive_context():
    async def check():
        async with runtime(cache_ttl_seconds=0, doctor_ttl_seconds=0) as (c, _):
            repo = c.repository
            view = AnswerView(text="可见")
            await repo.save_run_views("tenant", "run", {"evt": view})
            assert await repo.run_views("tenant", "run") == {"evt": view}
            assert not await repo.run_views("other", "run")
            await repo.delete("runs", "tenant", "run")
            assert not await repo.run_views("tenant", "run")
            for ttl in (c.settings.cache_ttl_seconds, c.settings.doctor_ttl_seconds):
                await repo.put("cache", "x", "k", {"a": 1}, ttl)
                assert await repo.get("cache", "x", "k") is None
            url = "https://example.test/image?access_grant=TEST_PRIVATE"
            raw = f"[Cweb]{url}[web]https://example.test/[Answer:]正文"
            memory = ConversationState(
                turns=[{"user": "请保存  原话。", "assistant": raw, "extra": "ignore"}],
                agent_messages=[{"type": "ai", "data": {"content": raw, "token": "TEST_PRIVATE"}}],
            )
            await repo.save_conversation("th", memory, last_turn_id="t1")
            saved = await repo.get_raw("conversations", "th", "state")
            assert "TEST_PRIVATE" not in json.dumps(saved) and saved["last_turn_id"] == "t1"
            assert saved["value"]["turns"] == [
                {"user": "请保存  原话。", "assistant": "[Answer:]正文"}
            ]

    asyncio.run(check())


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("disconnect", [False, True])
def test_transport_only_marks_open_page_after_delivery(incremental, disconnect):
    async def check():
        async with runtime() as (c, _):
            record = RunRecord(
                run_id="run_1",
                request_id="request",
                request_hash="digest",
                scope_key="scope",
                conversation_id="cid",
                status="succeeded",
                metrics={"branch": "consultation_room" if incremental else "default"},
                plan=ValidatedPlan(
                    request_id="request",
                    goal_ids=["goal"],
                    tasks=[
                        TaskSpec(
                            task_id="open",
                            goal_ids=["goal"],
                            capability="knowledge.search",
                            idempotency_key="fixed",
                        )
                    ],
                ),
                results={
                    "open": TaskResult(
                        task_id="open",
                        outputs={
                            "tool_name": "open_chat_history",
                            "web_url": "https://example.test/history",
                        },
                    )
                },
            )
            emitter = EventEmitter(record, c.repository)
            ctx = SimpleNamespace(
                record=record, emitter=emitter, answer_events={}, answer_fingerprints={}
            )
            if not incremental:
                await c.application.composer.emit_answer("goal", "即将被替换", [], [], ctx)
            await c.application.composer.emit_answer("goal", "打开记录", [], [], ctx)
            await emitter.emit("completed", c.application.completion(record))
            await emitter.finish()
            request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(container=c)))
            stream = stream_dify(ApplicationRun(record, emitter), request, structured=True)
            message = json.loads((await anext(stream)).split("data: ")[1])
            VALIDATE(message)
            assert message["event"] == "message" and message["answer"] == "打开记录"
            [action] = message["metadata"]["actions"]
            aid = action["action_id"]
            assert record.action_delivery == {aid: "delivery_unknown"}
            if disconnect:
                await stream.aclose()
                expected = "delivery_unknown"
            else:
                tail = [
                    json.loads(line[6:])
                    async for chunk in stream
                    for line in chunk.splitlines()
                    if line.startswith("data: ")
                ]
                assert tail[-1]["event"] == "message_end"
                assert tail[-1]["metadata"]["action_delivery"] == {aid: "dispatched"}
                assert not any(frame.get("metadata", {}).get("actions") for frame in tail)
                expected = "dispatched"
            saved = await c.repository.run("scope", "run_1")
            assert saved.action_delivery == {aid: expected}
            assert "action_transport_ms" not in saved.metrics

    asyncio.run(check())


def test_knowledge_history_can_be_paged_with_current_authorization(client, auth_headers):
    inputs = patient_inputs()
    ids = []
    for text in ("会话一", "会话二"):
        body = payload(text, inputs=inputs)
        ids.append(client.post(CHAT, headers=auth_headers, json=body).json()["conversation_id"])
    url = "/v1/conversations/query"
    identity = {"user": "actor", "inputs": inputs}
    page = client.post(url, headers=auth_headers, params={"limit": 1}, json=identity).json()
    assert page["has_more"] and page["data"][0]["id"] == ids[1]
    rest = client.post(
        url,
        headers=auth_headers,
        params={"limit": 1, "last_id": ids[1]},
        json=identity,
    ).json()
    assert not rest["has_more"] and rest["data"][0]["id"] == ids[0]


def test_readiness_and_no_legacy_fallback_when_mysql_unavailable(client, auth_headers, monkeypatch):
    from meta_agent.contracts import DomainError

    c = client.app.state.container

    async def unavailable(*args, **kwargs):
        raise DomainError("chat_history_unavailable", "测试故障", retryable=True)

    monkeypatch.setattr(c.chat_history, "ready", unavailable)
    assert client.get("/health/ready").status_code == 503
    monkeypatch.setattr(c.chat_history, "get", unavailable)
    response = client.post(CHAT, headers=auth_headers, json=payload(conversation_id="missing"))
    assert response.status_code == 503
    response = client.get(
        "/v1/messages",
        headers=auth_headers,
        params={"role": "patient", "user": "actor", "conversation_id": "missing"},
    )
    assert response.status_code == 503


@pytest.mark.parametrize("structured", [False, True])
@pytest.mark.parametrize("mode", ["blocking", "streaming"])
def test_history_failure_after_success_is_not_replayed(structured, mode, monkeypatch):
    from meta_agent.contracts import DomainError

    settings = AppTestSettings(
        service_bearer_token="synthetic", chat_structured_response_enabled=structured
    )
    attempts = []

    async def unavailable(*args, **kwargs):
        attempts.append(1)
        raise DomainError("chat_history_unavailable", "sensitive-storage-details")

    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        activate(c, [tool_call("open_chat_history"), "已打开。"])
        monkeypatch.setattr(c.chat_history, "append", unavailable)
        data = payload("打开历史对话", request_id="cannot-save", response_mode=mode)
        result = client.post(CHAT, headers=HEADERS, json=data)
        assert result.status_code == 200 and "sensitive-storage-details" not in result.text
        if mode == "streaming":
            items = frames(result)
            error = next(item for item in items if item["event"] == "error")
            assert error["code"] == "chat_history_save_failed"
            assert items[-1]["metadata"]["status"] == "failed"
        else:
            assert result.json()["metadata"]["status"] == "failed"
            assert "未能确认保存" in result.json()["answer"]
            assert not result.json()["metadata"].get("actions") and "[web]" not in result.text

        retry = client.post(CHAT, headers=HEADERS, json=data).json()
        assert retry["metadata"]["reused"] and retry["metadata"]["status"] == "failed"
        assert "未能确认保存" in retry["answer"] and "已打开" not in retry["answer"]
        assert not retry["metadata"].get("actions") and "[web]" not in retry["answer"]
        assert len(attempts) == 1
        params = {"user": "actor", "role": "patient", "space_id": "space"}
        assert not client.get("/v1/conversations", headers=HEADERS, params=params).json()["data"]


def test_cleanup_keeps_context_refreshed_after_expiry_scan(monkeypatch):
    async def check():
        async with runtime() as (c, _):
            repo = c.repository
            await repo.put("conversations", "th", "state", {}, 0)
            scan = repo.store.asearch
            refreshed = False

            async def search(self, *args, **kwargs):
                nonlocal refreshed
                page = await scan(*args, **kwargs)
                if page and not refreshed:
                    refreshed = True
                    await repo.save_conversation("th", ConversationState(), last_turn_id="fresh")
                return page

            monkeypatch.setattr(type(repo.store), "asearch", search)
            assert await repo.cleanup() == 0 and refreshed
            assert (await repo.get_raw("conversations", "th", "state"))["last_turn_id"] == "fresh"

    asyncio.run(check())


def test_empty_message_id_never_falls_through_to_list(client, auth_headers):
    params = {"conversation_id": " ", "user": "actor", "role": "patient", "space_id": "space"}
    assert client.get("/v1/messages", params=params, headers=auth_headers).status_code == 422
    access = {"user": "actor", "inputs": payload()["inputs"]}
    assert (
        client.post(
            "/v1/messages/query?conversation_id=", json=access, headers=auth_headers
        ).status_code
        == 422
    )
