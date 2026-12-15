"""
创建日期：2026-12-13
文件功能：核对同一运行的终态写入、回执丢失、迟到回写与启动恢复语义。
"""

import asyncio

import pytest
from langgraph.store.memory import InMemoryStore

from meta_agent.application.service import ApplicationService
from meta_agent.contracts import DomainError, RunRecord
from meta_agent.events.stream import EventEmitter
from meta_agent.infrastructure.repository import Repository
from tests.helpers.runtime import runtime
from tests.helpers.settings import AppTestSettings


def new_run(key="run"):
    return RunRecord(
        run_id=key,
        scope_key="scope",
        request_id="request-" + key,
        request_hash="digest",
        conversation_id="cid",
        metrics={"profile_version": "test"},
        action_delivery={"action": "delivery_unknown"},
    )


def test_completion_survives_disconnect_duplicate_finish_and_late_progress():
    async def check():
        repo = Repository(InMemoryStore(), AppTestSettings())
        record = new_run()
        record.status = "partial"
        await repo.save_run(record)
        stale = await repo.run("scope", "run")
        assert stale.status == "running"
        emitter = EventEmitter(record, repo)
        await emitter.disconnect()
        payload = ApplicationService.completion(record)
        first, second = await asyncio.gather(
            emitter.finalize_once(payload), emitter.finalize_once(payload)
        )
        assert first.event_id == second.event_id
        assert emitter.queue.empty()
        await repo.save_run(stale)
        stale.action_delivery["action"] = "dispatched"
        await repo.save_delivery(stale)
        saved = await repo.run("scope", "run")
        assert saved.status == "partial" and saved.events == [first]
        assert saved.action_delivery == {"action": "dispatched"}
        other = EventEmitter(stale, repo)
        await other.finalize_once({**payload, "outcome": "cancelled"})
        assert stale.status == "partial" and other.queue.empty()
        assert (await repo.run("scope", "run")).completed == first

    asyncio.run(check())


@pytest.mark.parametrize("failure", ["before", "after", "persistent"])
def test_unconfirmed_commit_is_read_back_before_retry(monkeypatch, failure):
    async def check():
        repo = Repository(InMemoryStore(), AppTestSettings())
        record = new_run()
        await repo.save_run(record)
        emitter = EventEmitter(record, repo)
        record.status = "succeeded"
        payload = ApplicationService.completion(record)
        real_put = repo.store.aput
        writes = []

        async def lose_ack(_store, namespace, key, value):
            writes.append(value["value"]["events"][-1]["event_id"])
            if failure == "persistent" or (failure == "before" and len(writes) == 1):
                raise TimeoutError
            await real_put(namespace, key, value)
            if failure == "after":
                raise TimeoutError

        monkeypatch.setattr(InMemoryStore, "aput", lose_ack)
        if failure == "persistent":
            with pytest.raises(DomainError) as error:
                await emitter.finalize_once(payload)
            assert error.value.code == "run_save_unconfirmed"
            assert not record.completed and emitter.queue.empty()
            assert (await repo.run("scope", "run")).status == "running"
        else:
            event = await emitter.finalize_once(payload)
            assert (await repo.run("scope", "run")).completed == event
            assert emitter.queue.get_nowait() == event and emitter.queue.empty()
        assert len(writes) == (1 if failure == "after" else 2)
        assert len(set(writes)) == 1

    asyncio.run(check())


def test_startup_recovery_pages_once_skips_expired_and_preserves_known_goals():
    async def check():
        async with runtime() as (container, backend):
            repo = container.repository
            for i in range(101):
                record = new_run(f"r{i}")
                record.goal_statuses["completed_goal"] = "succeeded"
                await repo.save_run(record)
            expired = new_run("expired")
            await repo.put("runs", "scope", "expired", expired.model_dump(mode="json"), -1)
            await container.application.recover_interrupted_runs()
            await container.application.recover_interrupted_runs()
            assert not await repo.unfinished_runs()
            for i in range(101):
                saved = await repo.run("scope", f"r{i}")
                assert [e.type for e in saved.events] == ["task_failed", "completed"]
                assert saved.interruption and saved.status == "cancelled"
                assert saved.completed.payload["goal_statuses"] == {"completed_goal": "succeeded"}
            assert await repo.run("scope", "expired") is None
            assert not backend.calls

    asyncio.run(check())


def test_recovery_does_not_recreate_an_expired_snapshot():
    async def check():
        repo = Repository(InMemoryStore(), AppTestSettings())
        record = new_run()
        record.status = "cancelled"
        await repo.put("runs", "scope", "run", record.model_dump(mode="json"), -1)
        before = await repo.get_raw("runs", "scope", "run")
        with pytest.raises(DomainError) as caught:
            await EventEmitter(record, repo).finalize_once(
                ApplicationService.completion(record), interruption="本轮处理中断。"
            )
        assert caught.value.code == "conversation_not_found"
        assert await repo.get_raw("runs", "scope", "run") == before

    asyncio.run(check())
