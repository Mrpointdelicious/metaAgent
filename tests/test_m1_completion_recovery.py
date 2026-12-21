"""
创建日期：2026-12-17
文件功能：验证 M1 唯一终态和中断后的幂等恢复。
"""

import asyncio

import pytest

from meta_agent.api.routes import snapshot
from meta_agent.contracts import DomainError
from meta_agent.events.dify import DifyEventAdapter
from tests.helpers.runtime import request, runtime, scene_response


def test_active_retry_cannot_see_completion_until_turn_commit(monkeypatch):
    async def check():
        async with runtime(scene_actions_enabled=True) as (c, backend):
            backend.overrides["navigate_scene"] = scene_response
            req = request("打开面板")
            history = c.repository.chat_history
            append = history.append
            entered, release = asyncio.Event(), asyncio.Event()

            async def pending(*args, **kwargs):
                entered.set()
                await release.wait()
                return await append(*args, **kwargs)

            monkeypatch.setattr(history, "append", pending)
            run = await c.application.start(req)
            try:
                async with asyncio.timeout(5):
                    await entered.wait()
                    retry = await c.application.execute(req)
                    assert retry.reused and retry.record.run_id == run.record.run_id
                    assert retry.record.status == "running"
                    assert retry.record.completed is None
            finally:
                release.set()
                await run.task
            assert run.record.confirmed_status == "succeeded"
            assert len(backend.calls) == 1

    asyncio.run(check())


@pytest.mark.parametrize("on_startup", [True, False])
def test_interruption_after_turn_commit_keeps_history_and_never_replays(on_startup):
    async def check():
        async with runtime(scene_actions_enabled=True, patient_history_restricted=True) as pair:
            c, backend = pair
            repo, app = c.repository, c.application
            backend.overrides["navigate_scene"] = scene_response
            req = request("打开面板")
            first = await app.execute(req)
            record = first.record
            assert record.action_delivery and record.confirmed_status == "succeeded"
            thread = first.context.scope.thread_id(record.conversation_id)
            (turn,) = await repo.chat_history.turns(thread)
            assert turn.turn_id == record.run_id

            # Crash between successful history commit and final event persistence.
            key = repo.namespace("runs", record.scope_key)
            item = await repo.store.aget(key, record.run_id)
            value = item.value["value"]
            assert value["events"][-1]["type"] == "completed"
            interrupted = {**value, "events": value["events"][:-1]}
            await repo.store.aput(key, record.run_id, {**item.value, "value": interrupted})
            if on_startup:
                await app.recover_interrupted_runs()
            retries = await asyncio.gather(*(app.execute(req) for _ in range(3)))
            event_ids = set()
            for retry in retries:
                assert retry.reused and retry.record.run_id == record.run_id
                assert retry.record.status == "cancelled"
                assert retry.record.interruption.payload["code"] == "process_interrupted"
                assert "聊天历史" not in retry.record.interruption.payload["text"]
                assert set(retry.record.action_delivery.values()) == {"delivery_unknown"}
                assert retry.emitter.queue.empty()
                (event,) = (e for e in retry.record.events if e.type == "completed")
                assert event.payload["outcome"] == "cancelled"
                event_ids.add(event.event_id)
            assert len(event_ids) == 1
            assert len(backend.calls) == 1
            assert await repo.chat_history.turns(thread) == [turn]
            saved = await repo.store.aget(key, record.run_id)
            assert saved.value["expires_at"] == item.value["expires_at"]

    asyncio.run(check())


@pytest.mark.parametrize("lost_ack", [False, True])
def test_completion_write_failure_and_lost_ack(monkeypatch, lost_ack):
    async def check():
        async with runtime(scene_actions_enabled=True) as (c, backend):
            backend.overrides["navigate_scene"] = scene_response
            req = request("打开面板")
            app, repo = c.application, c.repository
            original = type(repo.store).aput
            fail = True
            attempts = []

            async def write(store, namespace, key, data, **kwargs):
                if store is repo.store and namespace[1] == "runs" and fail:
                    events = data["value"]["events"]
                    if events and events[-1]["type"] == "completed":
                        attempts.append(events[-1]["event_id"])
                        if lost_ack:
                            await original(store, namespace, key, data, **kwargs)
                        raise OSError("injected storage outage")
                await original(store, namespace, key, data, **kwargs)

            monkeypatch.setattr(type(repo.store), "aput", write)
            if lost_ack:
                first = await app.execute(req)
                assert first.record.completed.event_id == attempts[0]
                assert len(attempts) == 1
            else:
                with pytest.raises(DomainError) as err:
                    await app.execute(req)
                assert err.value.code == "run_save_unconfirmed"
                assert len(attempts) == 2 and len(set(attempts)) == 1
            fail = False
            retry = await app.execute(req)
            assert retry.reused and len(backend.calls) == 1
            assert retry.record.status == ("succeeded" if lost_ack else "cancelled")
            assert sum(e.type == "completed" for e in retry.record.events) == 1

    asyncio.run(check())


def test_late_delivery_and_stale_progress_cannot_replace_terminal(monkeypatch):
    async def check():
        async with runtime(scene_actions_enabled=True) as (c, backend):
            backend.overrides["navigate_scene"] = scene_response

            async def unavailable(_ctx):
                raise TimeoutError

            monkeypatch.setattr(c.application, "_save_audit", unavailable)
            run = await c.application.execute(request("打开面板"))
            record = run.record
            assert record.confirmed_status == "succeeded"
            repo = c.repository
            before = await repo.get_raw("runs", record.scope_key, record.run_id)
            stale = record.model_copy(deep=True)
            stale.events.pop()
            stale.status = "running"
            await repo.save_run(stale)
            event = next(e for e in record.events if e.type == "action_ready")
            await run.emitter.mark_dispatched(event)
            after = await repo.get_raw("runs", record.scope_key, record.run_id)
            assert after["expires_at"] == before["expires_at"]
            saved = await repo.run(record.scope_key, record.run_id)
            assert saved.completed == record.completed
            assert saved.action_delivery[event.payload["action_id"]] == "dispatched"

    asyncio.run(check())


def test_expired_sessions_and_evidence_are_cleaned_without_touching_m1():
    async def check():
        async with runtime() as (c, _):
            repo = c.repository
            run = await c.application.execute(request("你好", "expire"))
            thread = run.context.scope.thread_id(run.record.conversation_id)
            await repo.put("conversations", thread, "state", {"turns": []}, -1)
            await repo.put("evidence", "scope", "key", {}, -1)
            assert await repo.context_snapshot(thread) is None
            assert await repo.cleanup() == 2
            assert await repo.get_raw("evidence", "scope", "key") is None
            assert await repo.get_raw("conversations", thread, "state") is None
            assert (await repo.chat_history.progress(thread)).last_turn_id == run.record.run_id

    asyncio.run(check())


def test_context_save_failure_preserves_turn_but_rejects_old_snapshot(monkeypatch):
    async def check():
        async with runtime(scene_actions_enabled=True) as (c, backend):
            backend.overrides["navigate_scene"] = scene_response
            app, repo = c.application, c.repository
            first = await app.execute(request("你好", "first"))
            scope, cid = first.context.scope, first.record.conversation_id
            thread = scope.thread_id(cid)
            assert (await repo.context_snapshot(thread))[1] == first.record.run_id

            async def fail_context(*args, **kwargs):
                raise TimeoutError

            monkeypatch.setattr(repo, "save_conversation", fail_context)
            req = request("打开面板", "second")
            second = await app.execute(req)
            assert second.record.confirmed_status == "failed"
            error = next(e for e in second.record.events if e.type == "task_failed")
            assert error.payload["code"] == "chat_history_save_failed"
            assert DifyEventAdapter().message(second.record)["answer"] == error.payload["text"]
            assert [event["type"] for event in snapshot(second.record)["events"]] == [
                "task_failed",
                "completed",
            ]
            retry = await app.execute(req)
            assert retry.reused and len(backend.calls) == 1
            turns = await repo.chat_history.turns(thread)
            assert [t.turn_id for t in turns] == [second.record.run_id, first.record.run_id]
            memory, expected = await app.conversations.load_context(scope, cid)
            assert expected == second.record.run_id and not memory.turns

    asyncio.run(check())


def test_only_last_revision_is_recorded_without_credentials_or_commands(monkeypatch):
    async def check():
        async with runtime() as (c, _):

            async def answer(ctx):
                draft = await ctx.emitter.emit("answer_part", {"text": "废弃草稿"})
                await ctx.emitter.emit(
                    "answer_part",
                    {
                        "text": "[timestamp=123][ScenePoint:]3[Answer:]最终回答 "
                        "webyuntoken=secret-1 https://example.test/a?signature=secret-2",
                        "revision": 2,
                        "replaces": draft.event_id,
                    },
                )
                ctx.record.status = "succeeded"

            monkeypatch.setattr(c.application, "_dispatch", answer)
            run = await c.application.execute(request("提问 access_token=secret-3"))
            thread = run.context.scope.thread_id(run.record.conversation_id)
            (turn,) = await c.chat_history.turns(thread)
            assert turn.display.input_timestamp == "123"
            assert "最终回答" in turn.assistant and "提问" in turn.user
            for fragment in ("secret-", "[ScenePoint:]", "废弃草稿"):
                assert fragment not in turn.model_dump_json()
                assert fragment not in DifyEventAdapter().message(run.record, reused=True)["answer"]

    asyncio.run(check())
