"""
创建日期：2026-12-17
文件功能：验证 PostgreSQL 只读迁出、离线包范围、未完整正文和迟到投递。
"""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4
from zipfile import ZipFile

import pytest

from meta_agent.archive import export
from meta_agent.archive.review import inspect_package
from meta_agent.archive.store import (
    ArchiveConflict,
    ArchiveGap,
    MemoryArchiveStore,
    PostgresArchiveStore,
    archive_pool,
)

DSN = os.getenv("META_AGENT_TEST_POSTGRES_DSN", "")


async def incomplete(store, body):
    scope = dict(run_id=uuid4().hex, tenant_id="T", owner_key="O", space_id=None, thread_id="TH")
    key = scope["run_id"]
    old = datetime.now(UTC) - timedelta(days=2)
    await store.open({**scope, "created_at": old})
    await store.close_body(key, 0, 1, 0, body)
    await store.seal(
        key,
        dict(
            trace_complete=False,
            missing_reason="terminal_unknown",
            missing_steps=["run.terminal"],
            transport_state="unknown",
            first_frame_ms=0.007,
        ),
    )
    return scope


def approved(*runs):
    return export.Manifest(
        batch_id="batch",
        operator="operator",
        purpose="test",
        cutoff=datetime.now(UTC),
        allow_full=True,
        runs=runs,
    )


def test_incomplete_body_and_late_delivery(tmp_path):
    async def check():
        store = MemoryArchiveStore()
        empty = await incomplete(store, b"")
        truncated = "未完整".encode()[:-1]
        partial = await incomplete(store, truncated)
        batch = approved(empty, partial)
        target = tmp_path / "first"
        checksum = await export.export_runs(store, batch, target, full=True)
        assert export.verify(target, checksum) == 2
        with ZipFile(target / export._name(partial["run_id"])) as package:
            assert package.read("trace.jsonl") == truncated
        with pytest.raises(ValueError):
            inspect_package(target, checksum, empty["run_id"])
        await store.delivery(
            partial["run_id"],
            dict(
                action_id="A",
                source_seq=1,
                kind="registered",
                status="ready",
                transport="streaming",
                recorded_at=batch.cutoff + timedelta(seconds=1),
            ),
        )
        with pytest.raises(ArchiveGap):
            await export.export_runs(store, batch, target, full=True)
        assert export.verify(target, checksum) == 2
        (target / "batch.json").write_bytes(b"{}")
        with pytest.raises(ArchiveConflict):
            export.verify(target, checksum)

    asyncio.run(check())


def test_delivery_change_during_export_does_not_publish(tmp_path, monkeypatch):
    async def check():
        store = MemoryArchiveStore()
        scope = await incomplete(store, b"")
        read = store.parts

        async def changed(key):
            async for block in read(key):
                yield block
            await store.delivery(
                key,
                dict(
                    action_id="A",
                    source_seq=1,
                    kind="registered",
                    status="ready",
                    transport="streaming",
                ),
            )

        monkeypatch.setattr(store, "parts", changed)
        with pytest.raises(ArchiveGap, match="changed during export"):
            await export.export_runs(store, approved(scope), tmp_path, full=True)
        assert not list(tmp_path.iterdir())

    asyncio.run(check())


@pytest.mark.skipif(not DSN, reason="requires dedicated PostgreSQL test database")
def test_create_uses_read_only_postgres_and_verify_is_offline(tmp_path, monkeypatch):
    assert urlsplit(DSN).path in {"/metaagent_test", "/m2export_test"}

    @asynccontextmanager
    async def checked_pool(dsn, *, read_only):
        assert read_only
        async with archive_pool(dsn, read_only=read_only) as pool:
            async with pool.connection() as conn:
                cursor = await conn.execute("SHOW transaction_read_only")
                assert (await cursor.fetchone())[0] == "on"
            yield pool

    async def check():
        async with archive_pool(DSN) as pool:
            store = PostgresArchiveStore(pool)
            await store.migrate()
            scope = await incomplete(store, b"\xf0\x9f")
            original = await store.get(scope["run_id"])
            args = SimpleNamespace(
                dsn_env="ARCHIVE_READ_DSN",
                manifest=tmp_path / "approved.json",
                output=tmp_path / "export",
                full=True,
            )
            args.manifest.write_text(approved(scope).model_dump_json(), encoding="utf-8")
            monkeypatch.setenv(args.dsn_env, DSN)
            monkeypatch.setattr(export, "archive_pool", checked_pool)
            checksum = await export._create(args)
            assert await store.get(scope["run_id"]) == original
        monkeypatch.delenv(args.dsn_env)
        monkeypatch.setattr(export, "archive_pool", None)
        assert export.verify(args.output, checksum) == 1
        with ZipFile(next(args.output.glob("*.zip"))) as package:
            row = json.loads(package.read("summary.json"))
            assert row["trace_complete"] is False and row["missing_steps"] == ["run.terminal"]
            assert row["raw_bytes"] == 2 and row["first_frame_ms"] == 0.007
            assert row["created_at"].endswith("+00:00")
            assert package.read("trace.jsonl") == b"\xf0\x9f"

    loop = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(check(), loop_factory=loop)
