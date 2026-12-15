# 创建日期：2026-12-14
# 文件功能：验证管理 MySQL 三张归档表的幂等读写与完整性。
"""M2 仓储同一契约覆盖内存和可选的一次性 MySQL 容器。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import aiomysql
import pytest

from meta_agent.archive.export import Manifest, export_runs, verify
from meta_agent.archive.store import (
    ArchiveConflict,
    ArchiveGap,
    MemoryArchiveStore,
    MySQLArchiveStore,
    archive_pool,
)
from tests.helpers.runtime import request, runtime
from tests.infrastructure.test_chat_history_mysql import await_mysql, install_chat_schema
from tests.infrastructure.test_patient_memory_mysql import disposable_project
from tests.test_archive_recovery import check_reconstruction

__all__ = ["disposable_project"]
ROOT = Path(__file__).resolve().parents[1]
SCOPE = dict(run_id="R1", tenant_id="Tenant", space_id="S", owner_key="Owner", thread_id="T")
META = {**SCOPE, "request_id": "same", "created_at": datetime.now(UTC) - timedelta(days=2)}
BODY = (
    json.dumps(
        dict(v=1, run_id="R1", seq=1, type="answer.version", data={"text": "训练报告💡"}),
        ensure_ascii=False,
    )
    + "\n"
).encode()
SPLIT = BODY.index("💡".encode()) + 1
EVENT = dict(
    action_id="A", source_seq=1, kind="registered", status="delivery_unknown", transport="streaming"
)
TERMINAL = dict(
    terminal_digest="ab" * 32,
    completed_event_id="E",
    run_outcome="succeeded",
    goal_statuses={"g1": "succeeded"},
    completed_at=META["created_at"],
)
SUMMARY = dict(
    content_hash=sha256(BODY).hexdigest(),
    trace_complete=True,
    transport_state="closed",
    transport_closed_at=META["created_at"],
    first_frame_ms=1.001,
    tool_names=["test"],
)


async def populate(store):
    await store.open(META)
    await store.open(META)
    assert [r["run_id"] for r in await store.pending()] == ["R1"]
    with pytest.raises(ArchiveGap):
        await store.append("R1", 2, 0, BODY)
    with pytest.raises(ArchiveGap):
        await store.seal("R1", SUMMARY)
    await store.terminal("R1", TERMINAL)
    await store.terminal("R1", TERMINAL)
    await store.delivery("R1", EVENT)
    await store.delivery("R1", EVENT)
    for _ in range(2):
        await store.append("R1", 1, 0, BODY[:SPLIT])
        await store.close_body("R1", 1, 2, SPLIT, BODY[SPLIT:])
        await store.seal("R1", SUMMARY)
    assert not await store.pending()
    await store.delivery("R1", dict(EVENT, source_seq=2, kind="transport_closed"))
    head = await store.get("R1")
    assert head["archive_state"] == "complete"
    assert head["raw_bytes"] == len(BODY)
    assert head["part_count"] == 2
    assert head["last_seq"] == 1
    assert head["tool_names"] == ["test"]
    assert head["first_frame_ms"] == 1.001
    assert head["goal_statuses"] == {"g1": "succeeded"}
    assert head["completed_at"] == META["created_at"]
    assert b"".join([part async for part in store.parts("R1")]) == BODY
    assert [e["source_seq"] for e in await store.deliveries("R1")] == [1, 2]


async def check_export(store, tmp_path):
    data = dict(
        batch_id="X", operator="user", purpose="eval", cutoff=datetime.now(UTC), runs=[SCOPE]
    )
    target = tmp_path / "full"
    with pytest.raises(PermissionError):
        await export_runs(store, Manifest(**data), target, full=True)
    for field in ("owner_key", "space_id", "tenant_id", "thread_id", "run_id"):
        wrong = Manifest(**dict(data, runs=[dict(SCOPE, **{field: "other"})]))
        with pytest.raises(PermissionError):
            await export_runs(store, wrong, target)
    shifted = Manifest(**dict(data, cutoff=META["created_at"]))
    with pytest.raises(ArchiveGap):
        await export_runs(store, shifted, target)
    assert not target.exists()
    scoped = Manifest(**data, allow_full=True)
    metadata = tmp_path / "summary"
    checksum = await export_runs(store, scoped, metadata)
    assert verify(metadata, checksum) == 1
    with ZipFile(next(metadata.glob("*.zip"))) as packet:
        assert "trace.jsonl" not in packet.namelist()
    checksum = await export_runs(store, scoped, target, full=True)
    assert checksum == await export_runs(store, scoped, target, full=True)
    assert verify(target, checksum) == 1
    path = next(target.glob("*.zip"))
    with ZipFile(path) as packet:
        assert packet.read("trace.jsonl") == BODY
    path.write_bytes(b"tampered")
    with pytest.raises(ArchiveConflict):
        verify(target, checksum)
    with pytest.raises(ArchiveConflict):
        await export_runs(store, scoped, target, full=True)


async def conflicts(store, tmp_path):
    await populate(store)
    await check_export(store, tmp_path)
    with pytest.raises(ArchiveConflict):
        await store.append("R1", 1, 0, b"different")
    assert (await store.get("R1"))["archive_state"] == "conflict"
    assert b"".join([part async for part in store.parts("R1")]) == BODY
    await store.open(dict(META, run_id="R2"))
    await store.terminal("R2", TERMINAL)
    with pytest.raises(ArchiveConflict):
        await store.terminal("R2", dict(TERMINAL, terminal_digest="cd" * 32))
    assert (await store.get("R2"))["terminal_digest"] == TERMINAL["terminal_digest"]
    await store.open(dict(META, run_id="R3"))
    await store.delivery("R3", EVENT)
    with pytest.raises(ArchiveConflict):
        await store.delivery("R3", dict(EVENT, status="dispatched"))
    assert (await store.get("R3"))["archive_state"] == "conflict"
    assert (await store.deliveries("R3"))[0]["status"] == "delivery_unknown"
    await store.open(dict(META, run_id="R4"))
    await store.close_body("R4", 0, 1, 0, b"")
    await store.seal("R4", dict(trace_complete=False, missing_steps=["unknown"]))
    assert (await store.get("R4"))["archive_state"] == "incomplete"
    await store.open(dict(META, run_id="R5"))
    with pytest.raises(ArchiveConflict):
        await store.open(dict(META, run_id="R5", space_id="OTHER"))
    assert (await store.get("R5"))["space_id"] == "S"


def test_schema_matches_deployment():
    copy = ROOT / "docs/chat-v2/minimal/archive.sql"
    actual = ROOT / "src/meta_agent/archive/schema.sql"
    assert copy.read_text(encoding="utf-8") == actual.read_text(encoding="utf-8")
    assert actual.read_text(encoding="utf-8").count("CREATE TABLE") == 3


def test_memory_archive(tmp_path):
    asyncio.run(conflicts(MemoryArchiveStore(), tmp_path))


async def check_chat_mysql(dsn):
    async with runtime(chat_history_mysql_dsn=dsn, chat_archive_enabled=True) as (c, backend):
        writer = c.application.archive
        assert isinstance(writer.store, MySQLArchiveStore)
        assert writer.store.pool is not c.chat_history.pool
        req = request("解读最近训练")
        result = await c.application.execute(req)
        await writer.drain()
        row = await writer.store.get(result.record.run_id)
        assert row["archive_state"] == "complete"
        assert row["history_state"] == "committed"
        assert row["run_outcome"] == result.record.confirmed_status == "succeeded"
        turn = await c.chat_history.get_for_turn(
            row["owner_key"], row["conversation_id"], result.record.run_id
        )
        assert turn["thread_id"] == row["thread_id"]
        count = len(backend.calls)
        assert (await c.application.execute(req)).reused
        assert len(backend.calls) == count
        assert await writer.store.get(result.record.run_id) == row


def test_mysql_archive(disposable_project, monkeypatch, tmp_path):
    async def run():
        async with archive_pool(disposable_project) as pool:
            assert pool.maxsize == 4 and pool.minsize == 0
            await await_mysql(pool)
            store = MySQLArchiveStore(pool)
            await store.migrate()
            await install_chat_schema(pool)
            await check_chat_mysql(disposable_project)
            await conflicts(store, tmp_path)
            await check_reconstruction(store, tmp_path, monkeypatch)
            await store.open(dict(META, run_id="R6"))
            commit = aiomysql.Connection.commit

            async def lose(conn):
                await commit(conn)
                raise aiomysql.OperationalError(2013, "simulated lost commit ack")

            with monkeypatch.context() as patch:
                patch.setattr(aiomysql.Connection, "commit", lose)
                with pytest.raises(aiomysql.OperationalError):
                    await store.close_body("R6", 1, 1, 0, BODY)
            await store.close_body("R6", 1, 1, 0, BODY)
            assert (await store.get("R6"))["part_count"] == 1

    asyncio.run(run())
