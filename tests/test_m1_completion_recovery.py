"""
创建日期：2026-12-13
文件功能：验证 M1 保存历史前的同键重试与已保存历史后的中断恢复。
"""

import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest

from meta_agent.app import create_app
from tests.helpers.runtime import runtime
from tests.test_consultation_sessions import activate
from tests.test_single_agent import tool_call

CHAT = "/v1/chat-messages"
ACCESS = {"user": "actor", "inputs": {"role": "patient", "space_id": "space"}}
REQUEST = {
    **ACCESS,
    "query": "打开历史对话",
    "request_id": "open-once",
    "response_mode": "blocking",
}


@asynccontextmanager
async def chat_api():
    async with runtime(service_bearer_token="synthetic", chat_structured_response_enabled=True) as (
        container,
        _,
    ):
        model = activate(container, [tool_call("open_chat_history"), "已打开。"])
        app = create_app(container.settings)
        app.state.container = container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer synthetic"},
        ) as client:
            yield client, container, model


async def status(client, run_id):
    response = await client.post(f"/v1/runs/{run_id}/status", json=ACCESS)
    assert response.status_code == 200
    return response.json()


def test_failed_audit_cannot_reverse_a_confirmed_completion(monkeypatch):
    async def check():
        async with chat_api() as (client, container, model):

            async def unavailable(_ctx):
                raise TimeoutError

            monkeypatch.setattr(container.application, "_save_audit", unavailable)
            first = await client.post(CHAT, json=REQUEST)
            assert first.status_code == 200
            run_id = first.json()["task_id"]
            completed = await status(client, run_id)
            cancelled = await client.post(f"/v1/runs/{run_id}/cancel", json=ACCESS)
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == completed["status"] == "succeeded"
            assert cancelled.json()["events"] == completed["events"]
            assert len(model.seen) == 2

    asyncio.run(check())


def test_active_run_stays_running_until_history_and_completion_are_saved(monkeypatch):
    async def check():
        async with chat_api() as (client, container, model):
            saving = asyncio.Event()
            release = asyncio.Event()
            append = container.chat_history.append

            async def pause_history(*args, **kwargs):
                saving.set()
                await release.wait()
                return await append(*args, **kwargs)

            monkeypatch.setattr(container.chat_history, "append", pause_history)
            pending = asyncio.create_task(client.post(CHAT, json=REQUEST))
            try:
                async with asyncio.timeout(10):
                    await saving.wait()
                    (run_id,) = container.application.active
                    current = await status(client, run_id)
                    assert current["status"] == "running"
                    assert all(e["type"] != "completed" for e in current["events"])

                    for path in (CHAT, "/v1/chat"):
                        retry = await client.post(path, json=REQUEST)
                        assert retry.status_code == 202
                        body = retry.json()
                        meta = body["metadata"] if path == CHAT else body
                        assert meta["reused"] and meta["status"] == "running"
                        assert not meta.get("actions") and "[web]" not in retry.text
                        if path == CHAT:
                            assert not body["answer"]
                        else:
                            assert all(e["type"] != "answer_part" for e in body["events"])
            finally:
                release.set()
                first = await pending

            assert first.status_code == 200
            assert first.json()["task_id"] == run_id
            assert first.json()["metadata"]["status"] == "succeeded"
            assert len(first.json()["metadata"]["actions"]) == 1
            retry = await client.post(CHAT, json=REQUEST)
            assert retry.status_code == 200 and retry.json()["task_id"] == run_id
            meta = retry.json()["metadata"]
            assert meta["reused"] and meta["status"] == "succeeded"
            assert not meta.get("actions") and len(model.seen) == 2

    asyncio.run(check())


@pytest.mark.parametrize("structured", [True, False])
def test_interrupted_after_history_commit_preserves_answer_without_replay(structured):
    async def check():
        async with chat_api() as (client, container, model):
            first = await client.post(CHAT, json=REQUEST)
            assert first.status_code == 200
            body = first.json()
            assert body["metadata"]["status"] == "succeeded"
            assert len(body["metadata"]["actions"]) == 1
            assert body["answer"]
            run_id = body["task_id"]

            # 模拟历史已提交、运行存储仍停在中间 succeeded 的崩溃时间点。
            # 直接替换底层运行快照，保留请求映射、原到期时间和历史记录。
            repo = container.repository
            (item,) = await repo.store.asearch((repo.ROOT, "runs"))
            assert item.key == run_id
            value = item.value["value"]
            assert value["events"][-1]["type"] == "completed"
            interrupted = {**value, "status": "succeeded", "events": value["events"][:-1]}
            await repo.store.aput(item.namespace, run_id, {**item.value, "value": interrupted})
            container.settings.chat_structured_response_enabled = structured

            completed_ids = []
            for _ in range(2):
                retry = await client.post(CHAT, json=REQUEST)
                assert retry.status_code == 200
                message = retry.json()
                assert message["task_id"] == run_id
                meta = message["metadata"]
                assert meta["reused"] and meta["status"] == "cancelled"
                assert "中断" in message["answer"] and body["answer"] not in message["answer"]
                assert "[web]" not in retry.text and not meta.get("actions")
                current = await status(client, run_id)
                assert current["status"] == "cancelled"
                (end,) = (e for e in current["events"] if e["type"] == "completed")
                assert end["payload"]["outcome"] == "cancelled"
                completed_ids.append(end["event_id"])

            assert completed_ids[0] == completed_ids[1]
            native = await client.post("/v1/chat", json=REQUEST)
            assert native.json()["status"] == "cancelled"
            assert "process_interrupted" in native.text and "[web]" not in native.text
            assert not any(
                e["type"] in {"action_ready", "answer_part", "artifact_ready"}
                for e in native.json()["events"]
            )
            stored = await repo.store.aget(item.namespace, run_id)
            assert stored.value["expires_at"] == item.value["expires_at"]
            assert len(model.seen) == 2
            evidence = await repo.store.asearch((repo.ROOT, "evidence"))
            assert sum(e.value["value"]["tool_name"] == "open_chat_history" for e in evidence) == 1
            rows = await client.get(
                "/v1/messages",
                params={
                    "user": ACCESS["user"],
                    **ACCESS["inputs"],
                    "conversation_id": body["conversation_id"],
                },
            )
            assert rows.status_code == 200
            (turn,) = rows.json()["data"]
            assert body["answer"] in turn["answer"] and "[web]" not in turn["answer"]
            assert not turn.get("metadata", {}).get("actions")

    asyncio.run(check())
