"""
创建日期：2026-12-17
文件功能：M1 共享仓储合同，以及独立 PostgreSQL 的提交回执丢失场景。
"""

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from meta_agent.application.conversations import ConversationBinding
from meta_agent.contracts import DomainError, HistoryTurn, fingerprint
from meta_agent.domains.routing import CLINICAL_BRANCHES
from meta_agent.infrastructure.chat_history_pg import (
    InMemoryChatHistoryRepository,
    PostgresChatHistoryRepository,
)
from meta_agent.orchestration.identity import TrustedScope, owner_key

DSN = os.getenv("META_AGENT_TEST_POSTGRES_DSN", "")
NOW = 1800000000


def binding(scope, cid, **extra):
    return ConversationBinding(
        conversation_id=cid,
        owner=owner_key(scope),
        authorization_scope=scope.scope_hash,
        access_version=1,
        agent_kind=scope.agent_kind,
        consultation_context=scope.consultation_context,
        created_at=NOW - 1,
        **extra,
    )


def turn(n):
    return HistoryTurn(
        turn_id=f"run_{n}",
        seq=n,
        user="提问",
        assistant="回答",
        created_at=NOW,
        display={"text": "摘要", "report_artifacts": ["ref"]},
    )


def append(repo, b, thread, item, expected=None):
    return repo.append(
        b,
        thread,
        item,
        expected_last_turn_id=expected,
        inputs={"space_id": "space", "token": "secret"},
        name="首问 https://invalid.test/?access_grant=secret",
    )


async def contract(repo, scope):
    owner = owner_key(scope)
    other_owner = owner_key(replace(scope, end_user_id="other"))
    cid, alias = "Chat ", fingerprint("alias")
    b = binding(scope, cid, source_app="entry", caller_conversation_id="caller")
    thread = scope.thread_id(cid)
    await repo.setup()
    assert await repo.ready()
    a, c = await asyncio.gather(
        *(repo.create(b, thread, scope=scope, alias_key=alias) for _ in range(2))
    )
    assert a == c and a["status"] == "pending"
    assert await repo.list_conversations(owner, scope.scope_hash) == []
    assert await repo.alias(owner, alias) == cid
    assert await repo.alias(other_owner, alias) is None
    assert await repo.get(other_owner, cid) is None
    assert await repo.get(owner, "chat ") is None
    assert await repo.get(owner, "Chat") is None
    with pytest.raises(DomainError, match="归属"):
        await repo.create(b, thread, scope=replace(scope, role="clinician"))
    with pytest.raises(DomainError, match="归属"):
        await repo.create(b, thread, scope=replace(scope, space_id="different"))
    with pytest.raises(DomainError, match="凭据"):
        bad = binding(scope, "bad", position="https://invalid.test/?access_grant=secret")
        await repo.create(bad, scope.thread_id("bad"), scope=scope)

    # 别名冲突必须撤销刚插入的会话目录。
    with pytest.raises(DomainError, match="归属"):
        await repo.create(
            binding(scope, "another"), scope.thread_id("another"), scope=scope, alias_key=alias
        )
    assert await repo.get(owner, "another") is None
    assert await repo.alias(owner, alias) == cid

    assert (
        await asyncio.gather(*(append(repo, b, thread, turn(0)) for _ in range(4))) == [turn(0)] * 4
    )
    assert await append(repo, b, thread, turn(1), "run_0") == turn(1)
    assert await append(repo, b, thread, turn(0)) == turn(0)
    row = await repo.get_for_turn(owner, cid, "run_0")
    assert row["status"] == "normal" and row["next_seq"] == 2 and row["last_turn_id"] == "run_1"
    assert row["name"].startswith("首问") and "secret" not in str(row)
    assert row["inputs"]["space_id"] == "space"
    assert not await repo.get_for_turn(owner, cid, "missing")
    assert not await repo.get_for_turn(other_owner, cid, "run_0")
    with pytest.raises(DomainError, match="进度"):
        await append(repo, b, thread, turn(1).model_copy(update={"assistant": "冲突"}))
    with pytest.raises(DomainError, match="进度"):
        await append(repo, b, thread, turn(2), "run_0")
    with pytest.raises(DomainError, match="归属"):
        await append(repo, b.model_copy(update={"position": "错位"}), thread, turn(2), "run_1")
    assert await repo.turns(thread, limit=1) == [turn(1)]
    assert await repo.turns(thread, before=1) == [turn(0)]
    for bad_cursor in (-1, 0, 2, 10**80):
        assert await repo.turns(thread, before=bad_cursor) == []

    # 同一末轮并发提交两份不同回答，只允许一份推进会话。
    results = await asyncio.gather(
        append(repo, b, thread, turn(2), "run_1"),
        append(repo, b, thread, turn(3), "run_1"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, HistoryTurn) for r in results) == 1
    assert sum(isinstance(r, DomainError) for r in results) == 1
    assert (await repo.progress(thread)).next_seq == 3

    for kind in sorted(CLINICAL_BRANCHES):
        branch = replace(scope, agent_kind=kind, consultation_context=fingerprint([kind, cid]))
        room = binding(branch, kind, position="问诊房间")
        await repo.create(room, branch.thread_id(kind), scope=branch)
        await append(repo, room, branch.thread_id(kind), turn(0))
    other = replace(scope, policy_scope="different")
    foreign = binding(other, "private")
    await repo.create(foreign, other.thread_id("private"), scope=other)
    await append(repo, foreign, other.thread_id("private"), turn(0))
    rows = await repo.list_conversations(owner, scope.scope_hash)
    assert [r["conversation_id"] for r in rows] == [*sorted(CLINICAL_BRANCHES, reverse=True), cid]
    assert await repo.list_conversations(owner, scope.scope_hash, limit=2) == rows[:2]
    assert (
        await repo.list_conversations(owner, scope.scope_hash, cursor=rows[1]["conversation_id"])
        == rows[2:]
    )
    assert await repo.list_conversations(owner, scope.scope_hash, cursor="private") == []
    assert len(await repo.list_conversations(owner, None)) == len(rows) + 1
    assert await repo.list_conversations(other_owner, None) == []

    legacy = binding(scope, "legacy")
    with pytest.raises(DomainError, match="进度"):
        await repo.create(legacy, legacy.thread, scope=scope, initial_turns=[turn(0), turn(0)])
    assert await repo.get(owner, "legacy") is None
    for _ in range(2):
        row = await repo.create(
            legacy,
            legacy.thread,
            scope=scope,
            initial_turns=[turn(0), turn(1)],
            inputs={"token": "private", "space_id": "A"},
            name="旧对话",
        )
        assert row["last_turn_id"] == "run_1" and row["next_seq"] == 2
        assert row["name"] == "旧对话" and "token" not in row["inputs"]
        assert await repo.turns(legacy.thread) == [turn(1), turn(0)]


def test_memory_chat_history():
    asyncio.run(contract(InMemoryChatHistoryRepository(), TrustedScope("test", "user")))


@pytest.mark.skipif(not DSN, reason="需要独立的 META_AGENT_TEST_POSTGRES_DSN")
def test_postgres_chat_history():
    assert urlsplit(DSN).path == "/metaagent_test"

    async def check():
        from psycopg import OperationalError
        from psycopg_pool import AsyncConnectionPool

        scope = TrustedScope("test", uuid4().hex)
        owner = owner_key(scope)
        async with AsyncConnectionPool(DSN, min_size=1, max_size=4, open=False) as pool:
            repo = PostgresChatHistoryRepository(pool)
            await repo.setup()
            try:
                await contract(repo, scope)

                class InterruptedImport(PostgresChatHistoryRepository):
                    async def _insert_turn(self, cur, thread_id, saved):
                        if saved.seq == 1:
                            raise RuntimeError("interrupted migration")
                        await super()._insert_turn(cur, thread_id, saved)

                old = binding(scope, "interrupted")
                with pytest.raises(RuntimeError, match="interrupted migration"):
                    await InterruptedImport(pool).create(
                        old, old.thread, scope=scope, initial_turns=[turn(0), turn(1)]
                    )
                assert await repo.get(owner, old.conversation_id) is None
                assert await repo.turns(old.thread) == []
                await repo.create(old, old.thread, scope=scope, initial_turns=[turn(0), turn(1)])
                assert await repo.turns(old.thread) == [turn(1), turn(0)]
                b = binding(scope, "lost")
                thread = scope.thread_id("lost")
                await repo.create(b, thread, scope=scope)

                class LostAcknowledgement:
                    calls = 0

                    @asynccontextmanager
                    async def connection(self):
                        self.calls += 1
                        async with pool.connection() as conn:
                            yield conn
                        if self.calls == 1:
                            raise OperationalError("lost commit acknowledgement")

                simulated = LostAcknowledgement()
                retried = PostgresChatHistoryRepository(simulated)
                assert await append(retried, b, thread, turn(0)) == turn(0)
                assert simulated.calls == 2
                assert await repo.turns(thread) == [turn(0)]
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE chat.agent_conversation SET next_seq=5 WHERE thread_id=%s",
                        (thread,),
                    )
                with pytest.raises(DomainError, match="进度"):
                    await repo.progress(thread)
                with pytest.raises(DomainError, match="进度"):
                    await append(repo, b, thread, turn(1), "run_0")
            finally:
                async with pool.connection() as conn, conn.transaction():
                    await conn.execute(
                        "DELETE FROM chat.agent_conversation_alias WHERE owner_key=%s", (owner,)
                    )
                    await conn.execute(
                        "DELETE FROM chat.agent_conversation_turn t "
                        "USING chat.agent_conversation c "
                        "WHERE t.thread_id=c.thread_id AND c.owner_key=%s",
                        (owner,),
                    )
                    await conn.execute(
                        "DELETE FROM chat.agent_conversation WHERE owner_key=%s", (owner,)
                    )

    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)
