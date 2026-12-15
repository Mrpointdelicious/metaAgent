"""
创建日期：2026-12-08
文件功能：用相同用例核验内存与临时 MySQL 聊天仓储，模拟事务回滚及丢失的提交应答。
"""

import asyncio
import warnings
from dataclasses import replace
from pathlib import Path

import aiomysql
import pytest

from meta_agent.application.conversations import ConversationBinding
from meta_agent.contracts import DomainError, HistoryTurn, TurnDisplaySummary, fingerprint
from meta_agent.infrastructure.chat_history import (
    InMemoryChatHistoryRepository,
    MySQLChatHistoryRepository,
    chat_history_pool,
)
from meta_agent.orchestration.identity import TrustedScope, owner_key
from tests.infrastructure.test_patient_memory_mysql import (
    disposable_project as disposable_chat_mysql,
)

__all__ = ["disposable_chat_mysql", "install_chat_schema"]
ROOT = Path(__file__).resolve().parents[2]
DDL = ROOT / "src/meta_agent/infrastructure/chat_history.sql"
SCOPE = TrustedScope("tenant", "user", space_id="space")
STAMP = 1800000000


def test_m1_documented_ddl_matches_deployment_script():
    copy = ROOT / "docs/chat-v2/minimal/chat_history.sql"
    assert copy.read_text(encoding="utf-8") == DDL.read_text(encoding="utf-8")


async def await_mysql(pool):
    for attempt in range(50):
        try:
            async with pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute("SELECT DATABASE()")
                assert (await cur.fetchone())[0] == "project"
                return
        except aiomysql.OperationalError:
            if attempt == 49:
                raise
            await asyncio.sleep(1)


async def install_chat_schema(pool):
    await await_mysql(pool)
    async with pool.acquire() as conn, conn.cursor() as cur:
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message="Table .* already exists")
            for statement in DDL.read_text(encoding="utf-8").split(";"):
                if statement.strip():
                    await cur.execute(statement)


def binding(cid, scope=SCOPE, **kwargs):
    return ConversationBinding(
        conversation_id=cid,
        owner=owner_key(scope),
        authorization_scope=scope.scope_hash,
        access_version=1,
        agent_kind="default",
        created_at=STAMP - 1,
        **kwargs,
    )


def turn(number):
    return HistoryTurn(
        turn_id=f"run_{number}",
        seq=number,
        user="重复的问题",
        assistant="回答",
        created_at=STAMP,
        display=TurnDisplaySummary(text="回答", table_markdown="表格 📊"),
    )


async def append(repo, b, number, expected, *, title="首轮标题"):
    return await repo.append(
        b,
        b.thread,
        turn(number),
        expected_last_turn_id=expected,
        name=title,
        inputs={"space_id": "space", "identity_context_token": "secret"},
    )


async def check_history(repo):
    assert await repo.ready()
    cid = "A:" + "对" * 158
    b = binding(cid, source_app="bridge", caller_conversation_id="chat")
    row = await repo.create(b, b.thread, scope=SCOPE, alias_key=b.alias_key)
    assert row["status"] == "pending" and row["space_id"] == "space"
    assert row["end_user_id"] == SCOPE.end_user_id
    assert await repo.alias(b.owner, b.alias_key) == cid
    assert not await repo.list_conversations(b.owner, b.authorization_scope)
    assert (await repo.progress(b.thread)).last_turn_id is None
    overlong = binding(cid + "x")
    with pytest.raises(DomainError, match="长度"):
        await repo.create(overlong, overlong.thread, scope=SCOPE)
    # Identity fields cannot be sanitized in place without changing their ownership semantics.
    signed = "https://invalid.test/report?access_grant=private-proof"
    sensitive = replace(SCOPE, tenant_id="Bearer private-proof")
    for bad, scope in (
        (binding(signed), SCOPE),
        (binding("location", position=signed), SCOPE),
        (binding("bridge", source_app="app", caller_conversation_id=signed), SCOPE),
        (binding("identity", sensitive), sensitive),
    ):
        with pytest.raises(DomainError, match="凭据") as exc:
            await repo.create(bad, bad.thread, scope=scope, alias_key=bad.alias_key)
        assert "private-proof" not in str(exc.value)
        assert not await repo.get(bad.owner, bad.conversation_id)
    wrong_owner = replace(SCOPE, end_user_id="someone_else")
    assert await repo.alias(owner_key(wrong_owner), b.alias_key) is None
    assert await repo.get(owner_key(wrong_owner), cid) is None
    assert await repo.get(b.owner, cid.lower()) is None
    assert await repo.get(b.owner, cid[:-1]) is None
    first = await asyncio.gather(
        *(
            append(repo, b, 0, None, title="首问 https://invalid.test/?access_grant=secret")
            for _ in range(3)
        )
    )
    assert first == [turn(0)] * 3
    await append(repo, b, 1, "run_0")
    assert await append(repo, b, 0, None) == turn(0)
    current = await repo.get(b.owner, cid)
    assert current["status"] == "normal" and current["next_seq"] == 2
    assert current["name"].startswith("首问") and "secret" not in str(current)
    assert current["inputs"] == {"space_id": "space"}
    assert (await repo.progress(b.thread)).last_turn_id == "run_1"
    with pytest.raises(DomainError, match="进度"):
        await append(repo, b, 2, "run_0")
    with pytest.raises(DomainError, match="进度"):
        await repo.append(
            b,
            b.thread,
            turn(1).model_copy(update={"assistant": "不同的回答"}),
            expected_last_turn_id="run_1",
            inputs={},
            name="",
        )
    with pytest.raises(DomainError, match="归属"):
        await repo.append(
            b.model_copy(update={"authorization_scope": "0" * 64}),
            b.thread,
            turn(2),
            expected_last_turn_id="run_1",
            inputs={},
            name="",
        )
    assert await repo.turns(b.thread, limit=1) == [turn(1)]
    assert await repo.turns(b.thread, before=1) == [turn(0)]
    assert await repo.turns(b.thread, before=0) == []
    assert await repo.turns(b.thread, before=2) == []
    assert await repo.turns(b.thread, before=10**100) == []
    for other_cid, scope in [
        (cid.lower(), SCOPE),
        (cid, wrong_owner),
        ("private", replace(SCOPE, policy_scope="other")),
        ("space ", SCOPE),
        ("space", SCOPE),
    ]:
        other = binding(other_cid, scope)
        await repo.create(other, other.thread, scope=scope)
        await append(repo, other, 0, None)
    page = await repo.list_conversations(b.owner, b.authorization_scope, limit=2)
    assert [r["conversation_id"] for r in page] == ["space", "space "]
    page = await repo.list_conversations(b.owner, b.authorization_scope, cursor="space ")
    assert [r["conversation_id"] for r in page] == [cid.lower(), cid]
    assert not await repo.list_conversations(b.owner, b.authorization_scope, cursor="private")
    assert not await repo.list_conversations(b.owner, b.authorization_scope, cursor="bad")

    # A conflicting alias aborts the entire import, including any other alias and all turns.
    migrated = binding("migrated")
    alias = fingerprint("old")
    meta = {
        "name": "旧标题",
        "created_at": STAMP - 5,
        "updated_at": STAMP - 2,
        "inputs": {"space_id": "space", "access_grant": "secret"},
    }
    args = (migrated, migrated.thread, [turn(0), turn(1)])
    await repo.validate_import(*args, source="bound_v2", meta=meta, aliases=[alias])
    assert not await repo.get(b.owner, "migrated")
    assert not await repo.alias(b.owner, alias)
    for bad in (
        binding("bad-position", position="室" * 257),
        binding("bad-token", position=signed),
    ):
        for attempt in (repo.validate_import, repo.import_history):
            with pytest.raises(DomainError) as exc:
                await attempt(bad, bad.thread, [turn(0)], source="bound_v2")
            assert exc.value.code == "invalid_conversation_context"
            assert "private-proof" not in str(exc.value)
            assert not await repo.get(bad.owner, bad.conversation_id)
    # Dry runs check both a conflicting binding and an already-claimed thread.
    for conflict in (
        b.model_copy(update={"position": "different"}),
        b.model_copy(update={"owner": fingerprint("no-master-with-this-owner")}),
    ):
        with pytest.raises(DomainError, match="归属"):
            await repo.validate_import(conflict, conflict.thread, [], source="unavailable")
    with pytest.raises(DomainError, match="归属"):
        await repo.validate_import(
            *args, source="bound_v2", meta=meta, aliases=[alias, b.alias_key]
        )
    with pytest.raises(DomainError, match="归属"):
        await repo.import_history(*args, source="bound_v2", meta=meta, aliases=[alias, b.alias_key])
    assert not await repo.get(b.owner, "migrated")
    assert not await repo.turns(migrated.thread)
    assert not await repo.alias(b.owner, alias)
    assert await repo.import_history(*args, source="bound_v2", meta=meta)
    original = await repo.get(b.owner, "migrated")
    await repo.validate_import(*args, source="bound_v2", meta=meta, aliases=[alias])
    assert not await repo.alias(b.owner, alias)
    assert await repo.get(b.owner, "migrated") == original
    assert not await repo.import_history(*args, source="bound_v2", meta=meta, aliases=[alias])
    assert await repo.alias(b.owner, alias) == "migrated"
    old = await repo.get(b.owner, "migrated")
    assert old["tenant_id"] is None and old["space_id"] == "space"
    assert "secret" not in str(old)
    assert (await repo.progress(migrated.thread)).source_count == 2
    with pytest.raises(DomainError, match="归属"):
        await repo.complete_identity(migrated, migrated.thread, wrong_owner)
    await repo.complete_identity(migrated, migrated.thread, SCOPE)
    filled = await repo.get(b.owner, "migrated")
    assert filled["tenant_id"] == SCOPE.tenant_id and filled["updated_at"] == STAMP - 2
    assert await repo.turns(migrated.thread) == [turn(1), turn(0)]


def test_chat_history_memory_contract():
    asyncio.run(check_history(InMemoryChatHistoryRepository()))


async def check_transactions(repo, monkeypatch):
    b = binding("interrupt")
    await repo.create(b, b.thread, scope=SCOPE)
    execute = aiomysql.DictCursor.execute
    for point in ("INSERT INTO agent_conversation_turn", "UPDATE agent_conversation SET name"):

        async def interrupt(cur, sql, args=None, target=point):
            result = await execute(cur, sql, args)
            if sql.startswith(target):
                raise aiomysql.OperationalError(2013, "simulated write failure")
            return result

        with monkeypatch.context() as patch:
            patch.setattr(aiomysql.DictCursor, "execute", interrupt)
            with pytest.raises(DomainError) as exc:
                await append(repo, b, 0, None)
            assert exc.value.code == "chat_history_unavailable" and exc.value.retryable
        assert not await repo.turns(b.thread)
        assert (await repo.progress(b.thread)).next_seq == 0

    # Simulate an interrupted connection both immediately before and after COMMIT.
    commit = aiomysql.Connection.commit
    for number, confirmed in enumerate((False, True)):
        attempts = []

        async def lost_ack(conn, applied=confirmed, calls=attempts):
            calls.append(conn)
            if applied or len(calls) > 1:
                await commit(conn)
            if len(calls) == 1:
                raise aiomysql.OperationalError(2013, "simulated lost acknowledgement")

        with monkeypatch.context() as patch:
            patch.setattr(aiomysql.Connection, "commit", lost_ack)
            assert await append(repo, b, number, "run_0" if number else None) == turn(number)
        assert len(attempts) == 2 and attempts[0] is not attempts[1]
        assert (await repo.progress(b.thread)).next_seq == number + 1
    assert await repo.turns(b.thread) == [turn(1), turn(0)]
    async with repo.pool.acquire() as conn, conn.cursor() as cur:
        await cur.execute(
            "UPDATE agent_conversation SET last_turn_id='bad' WHERE thread_id=%s", (b.thread,)
        )
    with pytest.raises(DomainError, match="进度"):
        await repo.progress(b.thread)
    with pytest.raises(DomainError, match="进度"):
        await append(repo, b, 2, "bad")


def test_chat_history_mysql_contract(disposable_chat_mysql, monkeypatch):
    async def check():
        async with chat_history_pool(disposable_chat_mysql) as pool:
            await await_mysql(pool)
            repo = MySQLChatHistoryRepository(pool)
            with pytest.raises(DomainError) as exc:
                await repo.ready()
            assert exc.value.code == "chat_history_unavailable"
            await install_chat_schema(pool)
            await install_chat_schema(pool)
            async with pool.acquire() as conn, conn.cursor() as cur:
                await cur.execute(
                    "SELECT TABLE_NAME, COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA=DATABASE() GROUP BY TABLE_NAME"
                )
                assert dict(await cur.fetchall()) == {
                    "agent_conversation": 27,
                    "agent_conversation_turn": 8,
                    "agent_conversation_alias": 4,
                }
            await check_history(repo)
            await check_transactions(repo, monkeypatch)

    asyncio.run(check())
