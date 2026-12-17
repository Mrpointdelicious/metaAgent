# 创建日期：2026-12-14
# 文件功能：验证受理、交付、故障降级和幂等行为。
"""M2 end-to-end behavior using synthetic M1 clients only."""

import asyncio
import json
from hashlib import sha256

import pytest
from fastapi.testclient import TestClient

from meta_agent.app import create_app
from meta_agent.archive.trace import RunTrace, capture, protect, span
from tests.helpers.runtime import Backend, request, runtime, scene_response
from tests.test_native_api import payload


async def read(writer, key):
    await writer.drain()
    row = await writer.store.get(key)
    raw = b"".join([p async for p in writer.store.parts(key)])
    assert sha256(raw).hexdigest() == row["content_hash"]
    events = [json.loads(line) for line in raw.splitlines()]
    return row, events


@pytest.mark.parametrize("url", ["/v1/chat", "/v1/chat-messages"])
@pytest.mark.parametrize("mode", ["blocking", "streaming"])
def test_actual_server_frames_and_retry(settings, auth_headers, url, mode):
    settings.chat_archive_enabled = True
    settings.patient_history_restricted = True
    with TestClient(create_app(settings)) as client:
        writer = client.app.state.container.application.archive
        msg = payload(response_mode=mode, conversation_id="")
        resp = client.post(url, json=msg, headers=auth_headers)
        assert resp.status_code == 200, resp.text
        actual = (
            [json.loads(x[6:]) for x in resp.text.splitlines() if x.startswith("data: ")]
            if mode == "streaming"
            else [resp.json()]
        )
        key = actual[0].get("run_id") or actual[0]["task_id"]
        row, events = client.portal.call(read, writer, key)
        assert row["archive_state"] == "complete", row
        assert row["run_outcome"] == "succeeded"
        assert row["history_state"] == "committed"
        assert row["transport_state"] == "closed"
        assert row["first_business_ms"] is not None
        assert row["http_attempt_count"] == 0
        assert row["logical_tool_count"] >= 1
        assert row["last_seq"] == len(events)
        assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
        assert not any("archive_meta" in str(item) for item in actual)
        types = [e["type"] for e in events]
        assert types[-1] == "trace.summary"
        assert (
            types.index("history.commit")
            < types.index("run.terminal")
            < types.index("transport.closed")
        )
        if url == "/v1/chat-messages":
            assert types.index("run.terminal") < types.index("transport.frame")
        frames = [e["data"]["payload"] for e in events if e["type"] == "transport.frame"]
        assert frames == actual
        assert len([e for e in events if e["type"] == "run.terminal"]) == 1
        assert "test-service-token" not in str(events)
        retry = client.post(url, json=msg, headers=auth_headers)
        assert retry.status_code == 200
        assert client.portal.call(read, writer, key) == (row, events)
        assert writer.pending_bytes == 0 and not writer.live


def test_patient_history_independent_of_archive(settings, auth_headers):
    settings.patient_history_restricted = True
    with TestClient(create_app(settings)) as client:
        assert not client.app.state.container.application.archive
        msg = payload()
        body = client.post("/v1/chat", json=msg, headers=auth_headers).json()
        assert body["status"] == "succeeded"
        params = {"conversation_id": msg["conversation_id"]}
        access = {"inputs": msg["inputs"], "user": msg["user"]}
        for path in ("/v1/messages", "/v1/conversations"):
            assert (
                client.post(
                    path + "/query", params=params, json=access, headers=auth_headers
                ).status_code
                == 403
            )
            assert (
                client.get(
                    path,
                    params={**params, "user": "actor", "role": "patient"},
                    headers=auth_headers,
                ).status_code
                == 403
            )
        for op in ("status", "cancel"):
            state = client.post(
                f"/v1/runs/{body['run_id']}/{op}", json=access, headers=auth_headers
            ).json()
            assert state["status"] == "succeeded" and not state["events"] and "metrics" not in state


def test_scrub_immutable_and_parallel_context():
    trace = RunTrace({"run_id": "synthetic"}, None)

    async def check():
        async def task(name):
            with span("tool", name) as call:
                capture("tool.begin", name=name)
                await asyncio.sleep(0)
                capture("tool.validated", name=name, executed=True)
                return call.id

        with trace.bind():
            protect("private-echo")
            data = {
                "a": 1,
                "nested": json.dumps({"identity_context_token": "private-nested"}),
                "url": "https://demo.example/report?token=private-signature",
                "s": "Bearer private-bearer",
                "think": "<think>private-thought</think>",
                "echo": "private-echo",
                "name": "manage_patient_preference",
                "args": {"text": "private-health"},
            }
            capture("model.output", public_content=data)
            protect("咳嗽", {"point": 87})
            capture("model.output", public_content="曾提及咳嗽，指标 87。")
            data["a"] = 100
            ids = await asyncio.gather(task("first"), task("second"))
            assert ids[0] != ids[1]
            for i, name in enumerate(["first", "second"]):
                assert [e["span_id"] for e in trace.records if e["data"].get("name") == name] == [
                    ids[i]
                ] * 3

    asyncio.run(check())
    assert trace.records[0]["data"]["public_content"]["a"] == 1
    assert "private-" not in str(trace.records)
    assert "咳嗽" not in trace.records[1]["data"]["public_content"]
    assert "87" not in trace.records[1]["data"]["public_content"]
    assert trace.summary["logical_tool_count"] == 2


def test_backpressure_and_storage_outage_do_not_reexecute():
    async def exercise():
        async with runtime(chat_archive_enabled=True) as (c, backend):
            w = c.application.archive
            w.limit = 20
            first = await c.application.execute(request("解读最近训练"))
            await w.drain()
            row = await w.store.get(first.record.run_id)
            assert row["archive_state"] == "incomplete"
            assert row["missing_reason"] == "queue_full"
            assert row["run_outcome"] == first.record.status == "succeeded"
            w.limit = 1024**2
            original = w.store.open

            async def fail(*args):
                raise OSError("synthetic")

            w.store.open = fail
            second = await c.application.execute(request("解读最近训练", "r2"))
            await w.drain()
            assert second.record.status == "succeeded"
            calls = len(backend.calls)
            w.store.open = original
            await w.reconcile()
            recovered = await w.store.get(second.record.run_id)
            assert recovered["archive_state"] == "incomplete"
            assert recovered["run_outcome"] == "succeeded"
            assert recovered["history_state"] == "committed"
            assert (await c.application.execute(request("解读最近训练", "r2"))).reused
            assert len(backend.calls) == calls

    asyncio.run(exercise())


def test_asgi_failure_never_claims_client_receipt():
    from types import SimpleNamespace

    from meta_agent.archive.transport import TransportMiddleware

    trace = RunTrace({"run_id": "R", "response_mode": "streaming", "ingress_id": "I"}, None)

    async def app(scope, receive, send):
        obs = scope["state"]["archive_observer"]
        obs.bind(trace, SimpleNamespace(events=[]))
        trace.capture(
            "report.stage", report_id="P", stage="artifact", result="ok", artifact_ref="A"
        )
        trace.terminal_id = "already_confirmed"
        trace.close_run()
        payload = {"event": "message", "metadata": {"artifacts": [{"artifact_ref": "A"}]}}
        await send(
            {
                "type": "http.response.body",
                "body": b"data: " + json.dumps(payload).encode() + b"\n\n",
            }
        )

    async def disconnected(message):
        raise OSError("disconnected")

    with pytest.raises(OSError):
        asyncio.run(
            TransportMiddleware(app)({"type": "http", "method": "POST"}, None, disconnected)
        )
    assert trace.summary["transport_state"] == "send_failed" and trace.sealed
    assert "first_frame_ms" not in trace.summary
    stages = {
        e["data"]["stage"]: e["data"]["result"]
        for e in trace.records
        if e["type"] == "report.stage"
    }
    assert stages == {
        "artifact": "ok",
        "projection": "ok",
        "server_send": "failed",
        "client_ack": "unknown",
    }


def test_archive_observer_failure_keeps_original_business_result(monkeypatch):
    async def check():
        async with runtime(chat_archive_enabled=True) as (c, backend):
            writer = c.application.archive

            def fail(*_):
                raise RuntimeError("synthetic observer fault")

            monkeypatch.setattr(writer, "accept", fail)
            req = request("解读最近训练")
            run = await c.application.execute(req)
            assert run.record.confirmed_status == "succeeded"
            calls = len(backend.calls)
            await writer.reconcile()
            row = await writer.store.get(run.record.run_id)
            assert row["archive_state"] == "incomplete" and row["run_outcome"] == "succeeded"
            assert (await c.application.execute(req)).reused and len(backend.calls) == calls

    asyncio.run(check())


@pytest.mark.parametrize("mode", ["streaming", "blocking"])
def test_action_is_linked_to_actual_frame_and_never_replayed(settings, auth_headers, mode):
    settings.chat_archive_enabled = True
    settings.scene_actions_enabled = True
    with TestClient(create_app(settings)) as client:
        app = client.app.state.container.application
        backend = Backend()
        backend.overrides["navigate_scene"] = scene_response
        app.backend = backend
        data = payload(
            "打开面板",
            conversation_id="",
            inputs={"spaceId": "space", "sceneVersion": 7},
            response_mode=mode,
        )
        response = client.post("/v1/chat", headers=auth_headers, json=data)
        assert response.status_code == 200
        sent = (
            [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: ")
            ]
            if mode == "streaming"
            else response.json()["events"]
        )
        (action,) = [e for e in sent if e["type"] == "action_ready"]
        key = action["run_id"]
        action_id = action["payload"]["action_id"]
        writer = app.archive
        row, events = client.portal.call(read, writer, key)
        deliveries = client.portal.call(writer.store.deliveries, key)
        assert [e["kind"] for e in deliveries] == (
            ["registered", "dispatched", "transport_closed"]
            if mode == "streaming"
            else ["registered", "transport_closed"]
        )
        assert len({e["action_id"] for e in deliveries}) == 1
        frames = [e["data"] for e in events if e["type"] == "transport.frame"]
        (frame,) = [f for f in frames if action_id in f["action_ids"]]
        assert deliveries[-1]["frame_seq"] == frame["frame_seq"]
        assert action["payload"]["command_code"] not in str(events)
        assert row["archive_state"] == "complete"
        assert client.post("/v1/chat", headers=auth_headers, json=data).json()["reused"]
        assert len(backend.calls) == 1
        assert client.portal.call(writer.store.deliveries, key) == deliveries
