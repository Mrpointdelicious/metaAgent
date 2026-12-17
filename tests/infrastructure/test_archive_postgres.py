# 创建日期：2026-12-17
# 文件功能：在隔离 PostgreSQL 上验证 M2 事务、受控导出及 M1 未确认完成的重启恢复。
"""仅使用专用测试数据库和本次创建的随机记录。"""

import asyncio
import os
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from meta_agent.archive.store import (
    ArchiveConflict,
    PostgresArchiveStore,
    archive_pool,
)
from meta_agent.contracts import DomainError
from meta_agent.infrastructure.container import create_container
from meta_agent.infrastructure.migrate import migrate
from tests.helpers.runtime import Backend, request
from tests.helpers.settings import AppTestSettings
from tests.test_archive_store import exercise_archive

DSN = os.getenv("META_AGENT_TEST_POSTGRES_DSN", "").strip()
pytestmark = pytest.mark.skipif(not DSN, reason="需要独立的 META_AGENT_TEST_POSTGRES_DSN")


def run_in_test_database(check):
    if urlsplit(DSN).path not in ("/metaagent_test", "/m2store_test"):
        pytest.fail("仅可在专用测试数据库执行")
    asyncio.run(check(), loop_factory=asyncio.SelectorEventLoop)


def test_archive_postgres_store(tmp_path):
    async def check():
        from psycopg import OperationalError
        from psycopg.errors import ReadOnlySqlTransaction

        prefix = "pg_archive_" + uuid4().hex
        keys = [prefix + str(i) for i in range(1, 7)]
        async with archive_pool(DSN) as pool, archive_pool(DSN, read_only=True) as read_pool:
            assert pool.max_size == 4 and pool.min_size == 0
            store = PostgresArchiveStore(pool)
            reader = PostgresArchiveStore(read_pool)
            await store.migrate()
            await store.migrate()
            assert await reader.ready()
            try:
                with pytest.raises(ReadOnlySqlTransaction):
                    await reader.open({"run_id": keys[0]})
                assert await store.get(keys[0]) is None
                await exercise_archive(store, reader, prefix, tmp_path)
                key = keys[-1]
                await store.open({"run_id": key})
                body = b"\x00\xff" + os.urandom(1024 * 1024)

                class LostAck:
                    @asynccontextmanager
                    async def connection(self):
                        async with pool.connection() as conn:
                            yield conn
                        raise OperationalError("simulated lost commit response")

                failing = PostgresArchiveStore(LostAck())
                with pytest.raises(OperationalError):
                    await failing.close_body(key, 1, 1, 0, body)
                await store.close_body(key, 1, 1, 0, body)
                row = await reader.get(key)
                assert row["part_count"] == row["last_seq"] == 1
                assert b"".join([chunk async for chunk in reader.parts(key)]) == body
                # 读端发现原始字节被篡改时拒绝输出，不能默默回读重建数据。
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE archive.agent_run_archive_part SET part_hash=repeat('0',64) "
                        "WHERE run_id=%s AND part_no=1",
                        (key,),
                    )
                with pytest.raises(ArchiveConflict):
                    await anext(reader.parts(key))
                # 主表进度落后于实际块时，重复提交不可覆盖原始块。
                async with pool.connection() as conn:
                    await conn.execute(
                        "UPDATE archive.agent_run_archive SET part_count=0,raw_bytes=0,"
                        "stored_bytes=0,last_seq=NULL WHERE run_id=%s",
                        (key,),
                    )
                with pytest.raises(ArchiveConflict, match="manifest"):
                    await store.append(key, 1, 0, body)
                assert (await reader.get(key))["archive_state"] == "conflict"
            finally:
                async with pool.connection() as conn, conn.transaction():
                    for table in (
                        "agent_run_delivery_event",
                        "agent_run_archive_part",
                        "agent_run_archive",
                    ):
                        await conn.execute(
                            f"DELETE FROM archive.{table} WHERE run_id=ANY(%s)", (keys,)
                        )

    run_in_test_database(check)


def test_recover_from_history_without_completion(monkeypatch):
    async def check():
        settings = AppTestSettings(
            app_env="test",
            persistence_backend="postgres",
            postgres_dsn=DSN,
            chat_archive_enabled=True,
            patient_history_restricted=True,
            dry_run=True,
            planner_mode="deterministic",
        )
        await migrate(settings)
        conversation = "pg_m2_" + uuid4().hex
        req = request("解读最近训练", rid=uuid4().hex, conversation=conversation)
        backend = Backend()
        first = await create_container(settings)
        first.application.backend = backend
        try:
            # 同一条真实 PG 链路中对照完整和中断两类运行。
            completed = await first.application.execute(
                request("解读最近训练", rid=uuid4().hex, conversation="pg_m2_" + uuid4().hex)
            )
            writer = first.application.archive
            await writer.drain()
            full = await writer.store.get(completed.record.run_id)
            assert full["archive_state"] == "complete" and full["trace_complete"]
            assert full["run_outcome"] == completed.record.confirmed_status == "succeeded"
            assert full["history_state"] == "committed"
            backend.calls.clear()

            async def unconfirmed(*args, **kwargs):
                raise DomainError("run_save_unconfirmed", "模拟最终提交未确认")

            with monkeypatch.context() as patch:
                patch.setattr(first.repository, "commit_completion", unconfirmed)
                run = await first.application.start(req)
                await run.task
            key = run.record.run_id
            calls = len(backend.calls)
            assert calls and not run.record.completed
            assert isinstance(writer.store, PostgresArchiveStore)
            assert writer.store.pool is not first.chat_history.pool
            await writer.drain()
            row = await writer.store.get(key)
            assert row["archive_state"] == "open" and not row["run_outcome"]
            snapshot = await first.repository.get_raw("runs", row["scope_key"], key)
            assert snapshot["value"]["archive_meta"]["thread_id"] == row["thread_id"]
            (turn,) = await first.chat_history.turns(row["thread_id"])
            assert turn.turn_id == key
        finally:
            await first.close()

        resumed = await create_container(settings)
        resumed.application.backend = backend
        try:
            writer = resumed.application.archive
            await writer.reconcile()
            retry = await resumed.application.execute(req)
            assert retry.reused and retry.record.run_id == key
            assert (
                retry.record.interruption
                and "历史" not in retry.record.interruption.payload["text"]
            )
            assert len(backend.calls) == calls
            row = await writer.store.get(key)
            assert row["run_outcome"] == retry.record.confirmed_status == "cancelled"
            assert row["archive_source"] == "recovery"
            assert row["archive_state"] == "incomplete"
            assert row["history_state"] == "committed"
            assert await resumed.chat_history.turns(row["thread_id"]) == [turn]
            after = await resumed.repository.get_raw("runs", row["scope_key"], key)
            assert after["expires_at"] == snapshot["expires_at"]
            await writer.reconcile()
            assert row == await writer.store.get(key)
        finally:
            await resumed.close()

    run_in_test_database(check)
