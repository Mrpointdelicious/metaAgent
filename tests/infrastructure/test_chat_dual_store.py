"""
创建日期：2026-12-08
文件功能：在独立测试 PostgreSQL 和临时 MySQL 上验证迁移、重启、过期与中断恢复。
"""

import asyncio
import os
import sys
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from pydantic import SecretStr

from meta_agent.application.conversations import ConversationBinding
from meta_agent.application.service import ApplicationRequest
from meta_agent.contracts import ConversationState
from meta_agent.infrastructure.chat_history import chat_history_pool
from meta_agent.infrastructure.container import create_container
from meta_agent.infrastructure.migrate import migrate
from meta_agent.infrastructure.migrate_history import run as run_migration
from meta_agent.orchestration.capabilities import bind_access_scope
from meta_agent.orchestration.identity import TrustedScope, owner_key
from tests.helpers.settings import AppTestSettings
from tests.infrastructure.test_chat_history_mysql import (
    disposable_chat_mysql,  # noqa: F401
    install_chat_schema,
)
from tests.test_consultation_sessions import activate

DSN = os.environ.get("META_AGENT_TEST_POSTGRES_DSN", "")
pytestmark = pytest.mark.skipif(not DSN, reason="需要独立的 META_AGENT_TEST_POSTGRES_DSN")


def test_migrate_resume_restart_and_interrupted_context(disposable_chat_mysql, monkeypatch):  # noqa: F811
    assert urlsplit(DSN).path == "/metaagent_test"

    async def check():
        settings = AppTestSettings(
            app_env="test",
            persistence_backend="postgres",
            postgres_dsn=DSN,
            dry_run=True,
            chat_history_mysql_dsn=SecretStr(disposable_chat_mysql),
            patient_memory_enabled=False,
            planner_mode="deterministic",
            auto_setup_persistence=False,
        )
        await migrate(settings)
        async with chat_history_pool(disposable_chat_mysql) as pool:
            await install_chat_schema(pool)
        scope = bind_access_scope(TrustedScope("test", "u" + uuid4().hex), settings)
        cid = "conversation_v2_" + uuid4().hex
        binding = ConversationBinding(
            conversation_id=cid,
            owner=owner_key(scope),
            agent_kind="default",
            authorization_scope=scope.scope_hash,
            access_version=1,
        )
        thread = scope.thread_id(cid)
        c = await create_container(settings)
        try:
            with pytest.raises(RuntimeError, match="停写"):
                await run_migration(settings, "apply")
            repo = c.repository
            await repo.put(
                "conversation_bindings_v2",
                binding.owner,
                cid,
                binding.model_dump(mode="json"),
                3600,
            )
            await repo.save_conversation_index(binding.owner, cid, thread, {}, "升级前")
            await repo.save_conversation(
                thread,
                ConversationState(
                    turns=[{"user": "升级前", "assistant": "旧答复", "created_at": 100}]
                ),
            )
            original = await repo.get_raw("conversations", thread, "state")
        finally:
            await c.close()

        dry = await run_migration(settings, "dry-run")
        assert dry["eligible"] >= 1 and dry["imported"] == 0
        applied = await run_migration(settings, "apply")
        assert applied["imported"] >= 1
        resumed = await run_migration(settings, "resume")
        assert resumed["existing"] >= 1 and resumed["imported"] == 0
        settings.chat_history_legacy_read_enabled = False
        c = await create_container(settings)
        try:
            assert await c.ready()
            state = await c.repository.get_raw("conversations", thread, "state")
            assert state["expires_at"] == original["expires_at"]
            assert state["value"]["updated_at"] == original["value"]["updated_at"]
            old = (await c.chat_history.turns(thread))[0]
            assert old.turn_id == state["last_turn_id"] and old.assistant == "旧答复"
            first = await c.application.execute(ApplicationRequest("你好", scope, cid, "r1"))
            assert len(first.context.memory.turns) == 2
            assert first.record.run_id == (await c.chat_history.progress(thread)).last_turn_id

            async def fail(*args, **kwargs):
                raise ConnectionError("注入已提交历史之后的 Context 保存故障")

            with monkeypatch.context() as patch:
                patch.setattr(c.repository, "save_conversation", fail)
                second = await c.application.execute(ApplicationRequest("你好", scope, cid, "r2"))
            assert (await c.chat_history.progress(thread)).last_turn_id == second.record.run_id
            snapshot = await c.repository.get_raw("conversations", thread, "state")
            assert snapshot["last_turn_id"] == first.record.run_id
            assert len(await c.chat_history.turns(thread)) == 3
        finally:
            await c.close()

        settings.chat_structured_response_enabled = True
        c = await create_container(settings)
        try:
            repeated = await c.application.execute(ApplicationRequest("你好", scope, cid, "r2"))
            assert repeated.reused and repeated.record.run_id == second.record.run_id
            third = await c.application.execute(ApplicationRequest("你好", scope, cid, "r3"))
            assert len(third.context.memory.turns) == 1
            snap = await c.repository.get_raw("conversations", thread, "state")
            assert snap["last_turn_id"] == third.record.run_id
            assert (await c.chat_history.progress(thread)).next_seq == 4
            await c.repository.put("conversations", thread, "state", snap["value"], -1)
            await c.repository.cleanup()
            assert await c.repository.get_raw("conversations", thread, "state") is None
            _, page, more = await c.application.conversations.message_page(scope, cid, 2, "")
            assert more and [t.seq for t in page] == [3, 2]
            assert await c.repository.get_raw("conversations", thread, "state") is None
            # 原 PostgreSQL 目录保留旧时间，不再随着 M1 消息更新。
            assert (await c.repository.conversation_meta(binding.owner, cid))["name"] == "升级前"
            assert len(await c.chat_history.turns(thread)) == 4
            await check_new_session_retention(c, scope)
        finally:
            await c.close()

    kwargs = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    asyncio.run(check(), **kwargs)


async def check_new_session_retention(c, scope):
    """真实 PostgreSQL 只保留短期状态，清理时 MySQL 主表、轮次、桥接别名不受影响。"""
    activate(c, ["新会话的回答"])
    raw = {"pos": "大厅", "source_app": "example", "caller_conversation_id": "case:1"}
    request = ApplicationRequest("新会话", scope, "", "bridge", raw_inputs=raw, protocol="dify")
    run = await c.application.execute(request)
    record = run.record
    assert record.status == "succeeded"
    repo = c.repository
    binding = await c.application.conversations.get(scope, record.conversation_id)
    assert binding.alias_key
    assert await c.chat_history.alias(binding.owner, binding.alias_key) == binding.conversation_id
    for kind, key in (
        ("conversation_index", binding.conversation_id),
        ("conversation_bindings_v2", binding.conversation_id),
        ("conversation_aliases_v2", binding.alias_key),
        ("conversation_history", binding.conversation_id),
    ):
        assert await repo.get_raw(kind, binding.owner, key) is None
    views = await repo.run_views(record.scope_key, record.run_id)
    assert views and views == run.emitter.answer_views
    retry = await c.application.execute(request)
    assert retry.reused and retry.emitter.answer_views == views
    evidence = await repo.save_evidence(record.scope_key, "demo", "bridge", {"data": {}}, "v1")
    assert await repo.evidence(record.scope_key, evidence.evidence_id)
    await repo.put(
        "evidence", record.scope_key, evidence.evidence_id, evidence.model_dump(mode="json"), -1
    )
    await repo.put("runs", record.scope_key, record.run_id, record.model_dump(mode="json"), -1)
    assert await repo.cleanup() >= 2
    assert not await repo.run_views(record.scope_key, record.run_id)
    assert not await repo.evidence(record.scope_key, evidence.evidence_id)
    snapshot = await c.graph.aget_state({"configurable": {"thread_id": record.run_id}})
    assert snapshot.values == {}
    _, page, more = await c.application.conversations.message_page(
        scope, binding.conversation_id, 20, ""
    )
    assert not more and [turn.assistant for turn in page] == ["新会话的回答"]
    assert await c.chat_history.alias(binding.owner, binding.alias_key) == binding.conversation_id
