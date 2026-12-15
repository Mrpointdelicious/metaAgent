"""
创建日期：2026-12-14
文件功能：用专用 PostgreSQL 和临时 MySQL 验证历史提交后中断、重启及归档核对。
"""

import asyncio
import os
import sys
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from meta_agent.contracts import DomainError
from meta_agent.infrastructure.chat_history import chat_history_pool
from meta_agent.infrastructure.container import create_container
from meta_agent.infrastructure.migrate import migrate
from tests.helpers.runtime import Backend, request
from tests.helpers.settings import AppTestSettings
from tests.infrastructure.test_chat_history_mysql import disposable_chat_mysql, install_chat_schema

__all__ = ["disposable_chat_mysql"]
DSN = os.environ.get("META_AGENT_TEST_POSTGRES_DSN", "")


@pytest.mark.skipif(not DSN, reason="needs isolated metaagent_test Postgres")
def test_recover_from_history_without_completion(disposable_chat_mysql, monkeypatch):
    assert urlsplit(DSN).path == "/metaagent_test"

    async def check():
        settings = AppTestSettings(
            app_env="test",
            persistence_backend="postgres",
            postgres_dsn=DSN,
            chat_history_mysql_dsn=disposable_chat_mysql,
            chat_archive_enabled=True,
            patient_history_restricted=True,
            dry_run=True,
            planner_mode="deterministic",
        )
        async with chat_history_pool(disposable_chat_mysql) as pool:
            await install_chat_schema(pool)
        await migrate(settings)
        cid = "archive_" + uuid4().hex
        req = request("解读最近训练", rid=uuid4().hex, conversation=cid)
        c = await create_container(settings)
        backend = Backend()
        c.application.backend = backend
        try:

            async def fail(*args, **kwargs):
                raise DomainError("run_save_unconfirmed", "模拟最终提交未确认")

            with monkeypatch.context() as patch:
                patch.setattr(c.repository, "commit_completion", fail)
                run = await c.application.start(req)
                await run.task
            key = run.record.run_id
            calls = len(backend.calls)
            assert calls and not run.record.completed
            writer = c.application.archive
            await writer.drain()
            row = await writer.store.get(key)
            assert row["archive_state"] == "open" and not row["run_outcome"]
            snapshot = await c.repository.get_raw("runs", row["scope_key"], key)
            assert snapshot["value"]["archive_meta"]["thread_id"] == row["thread_id"]
        finally:
            await c.close()
        c = await create_container(settings)
        c.application.backend = backend
        try:
            w = c.application.archive
            retry = await c.application.execute(req)
            assert retry.reused and retry.record.run_id == key
            assert (
                retry.record.interruption
                and "历史" not in retry.record.interruption.payload["text"]
            )
            assert len(backend.calls) == calls
            row = await w.store.get(key)
            assert row["run_outcome"] == retry.record.confirmed_status == "cancelled"
            assert row["archive_source"] == "recovery"
            assert row["archive_state"] == "incomplete"
            assert row["history_state"] == "committed"
            assert len(await c.chat_history.turns(row["thread_id"])) == 1
            after = await c.repository.get_raw("runs", row["scope_key"], key)
            assert after["expires_at"] == snapshot["expires_at"]
            await w.reconcile()
            assert row == await w.store.get(key)
        finally:
            await c.close()

    kwargs = {"loop_factory": asyncio.SelectorEventLoop} if sys.platform == "win32" else {}
    asyncio.run(check(), **kwargs)
