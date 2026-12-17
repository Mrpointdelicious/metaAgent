# 创建日期：2026-12-17
# 文件功能：在内存和 PostgreSQL 上复用同一组 M2 写入、冲突及受控导出检查。
"""M2 仓储契约测试。"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zipfile import ZipFile

import pytest

from meta_agent.archive.export import Manifest, export_runs, verify
from meta_agent.archive.store import ArchiveConflict, ArchiveGap, MemoryArchiveStore

EVENT = dict(
    action_id="A", source_seq=1, kind="registered", status="delivery_unknown", transport="streaming"
)
TERMINAL = dict(
    terminal_digest="ab" * 32,
    completed_event_id="E",
    run_outcome="succeeded",
    goal_statuses={"g1": "succeeded"},
    task_statuses={"t1": "succeeded"},
)


async def check_export(store, target_dir, scope, created_at, body):
    args = dict(
        batch_id="X", operator="reviewer", purpose="eval", cutoff=datetime.now(UTC), runs=[scope]
    )
    full = target_dir / "full"
    with pytest.raises(PermissionError):
        await export_runs(store, Manifest(**args), full, full=True)
    for field in ("owner_key", "space_id", "tenant_id", "thread_id", "run_id"):
        wrong = Manifest(**dict(args, runs=[dict(scope, **{field: "other"})]))
        with pytest.raises(PermissionError):
            await export_runs(store, wrong, full)
    with pytest.raises(ArchiveGap):
        await export_runs(store, Manifest(**dict(args, cutoff=created_at)), full)
    assert not full.exists()
    manifest = Manifest(**args, allow_full=True)
    metadata = target_dir / "summary"
    checksum = await export_runs(store, manifest, metadata)
    assert verify(metadata, checksum) == 1
    with ZipFile(next(metadata.glob("*.zip"))) as packet:
        assert "trace.jsonl" not in packet.namelist()
    checksum = await export_runs(store, manifest, full, full=True)
    assert checksum == await export_runs(store, manifest, full, full=True)
    assert verify(full, checksum) == 1
    path = next(full.glob("*.zip"))
    with ZipFile(path) as packet:
        assert packet.read("trace.jsonl") == body
    path.write_bytes(b"tampered")
    with pytest.raises(ArchiveConflict):
        verify(full, checksum)
    with pytest.raises(ArchiveConflict):
        await export_runs(store, manifest, full, full=True)


async def exercise_archive(store, reader, prefix, tmp_path):
    run_id = prefix + "1"
    created_at = datetime.now(UTC) - timedelta(days=2)
    scope = dict(run_id=run_id, tenant_id="T", space_id="S", owner_key="O", thread_id="T")
    meta = {**scope, "request_id": "same", "created_at": created_at}
    event = dict(v=1, run_id=run_id, seq=1, type="answer.version", data={"text": "训练报告💡"})
    body = (json.dumps(event, ensure_ascii=False) + "\n").encode()
    split = body.index("💡".encode()) + 1
    summary = dict(
        content_hash=sha256(body).hexdigest(),
        trace_complete=True,
        transport_state="closed",
        transport_closed_at=created_at,
        first_frame_ms=1.001,
        tool_names=["test"],
    )
    await asyncio.gather(*(store.open(meta) for _ in range(3)))
    assert (await reader.pending(limit=1, after=prefix))[0]["run_id"] == run_id
    with pytest.raises(ArchiveGap):
        await store.append(run_id, 2, 0, body)
    with pytest.raises(ArchiveGap):
        await store.seal(run_id, summary)
    with pytest.raises(ArchiveGap):
        await store.delivery(run_id, dict(EVENT, source_seq=2))
    terminal = dict(TERMINAL, completed_at=created_at)
    await asyncio.gather(*(store.terminal(run_id, terminal) for _ in range(2)))
    await asyncio.gather(*(store.delivery(run_id, EVENT) for _ in range(2)))
    await asyncio.gather(*(store.append(run_id, 1, 0, body[:split]) for _ in range(3)))
    for _ in range(2):
        await store.close_body(run_id, 1, 2, split, body[split:])
        await store.seal(run_id, summary)
    before = await reader.get(run_id)
    late = dict(EVENT, source_seq=2, kind="transport_closed", frame_seq=2**63 + 99)
    await store.delivery(run_id, late)
    await store.delivery(run_id, late)
    row = await reader.get(run_id)
    assert row == before and row["archive_state"] == "complete"
    assert row["part_count"] == 2 and row["raw_bytes"] == len(body)
    assert row["last_seq"] == 1 and row["tool_names"] == ["test"]
    assert row["first_frame_ms"] == 1.001 and row["completed_at"] == created_at
    assert row["goal_statuses"] == terminal["goal_statuses"]
    assert row["task_statuses"] == terminal["task_statuses"]
    assert b"".join([part async for part in reader.parts(run_id)]) == body
    delivery = await reader.deliveries(run_id)
    assert [e["source_seq"] for e in delivery] == [1, 2]
    assert delivery[-1]["frame_seq"] == late["frame_seq"]
    await check_export(reader, tmp_path, scope, created_at, body)

    # 内容冲突时，隔离状态先于异常提交，原字节仍可受控核对。
    with pytest.raises(ArchiveConflict):
        await store.append(run_id, 1, 0, b"different")
    assert (await reader.get(run_id))["archive_state"] == "conflict"
    assert b"".join([part async for part in reader.parts(run_id)]) == body
    key = prefix + "2"
    await store.open(dict(meta, run_id=key))
    await store.terminal(key, terminal)
    with pytest.raises(ArchiveConflict):
        await store.terminal(key, dict(terminal, terminal_digest="cd" * 32))
    assert (await reader.get(key))["terminal_digest"] == terminal["terminal_digest"]
    key = prefix + "3"
    await store.open(dict(meta, run_id=key))
    await store.delivery(key, EVENT)
    with pytest.raises(ArchiveConflict):
        await store.delivery(key, dict(EVENT, status="dispatched"))
    assert (await reader.get(key))["archive_state"] == "conflict"
    assert (await reader.deliveries(key))[0]["status"] == "delivery_unknown"
    key = prefix + "4"
    await store.open(dict(meta, run_id=key))
    await store.close_body(key, 0, 1, 0, b"")
    await store.seal(key, dict(trace_complete=False, missing_steps=["unknown"]))
    row = await reader.get(key)
    assert row["archive_state"] == "incomplete" and row["missing_steps"] == ["unknown"]
    key = prefix + "5"
    await store.open(dict(meta, run_id=key))
    with pytest.raises(ArchiveConflict):
        await store.open(dict(meta, run_id=key, space_id="OTHER"))
    assert (await reader.get(key))["space_id"] == "S"


def test_memory_archive(tmp_path):
    store = MemoryArchiveStore()
    asyncio.run(exercise_archive(store, store, "memory-", tmp_path))


def test_archive_block_limits_and_integrity():
    async def check():
        store = MemoryArchiveStore()
        await store.open({"run_id": "s"})
        with pytest.raises(ValueError):
            await store.append("s", 1, 0, b"x" * (4 * 1024 * 1024 + 1))
        await store.append("s", 1, 0, b"original")
        block = store._blocks["s", 1]
        block["raw_bytes"] = 1
        with pytest.raises(ArchiveConflict):
            await anext(store.parts("s"))
        del store._blocks["s", 1]
        with pytest.raises(ArchiveConflict):
            await store.append("s", 1, 0, b"original")
        assert (await store.get("s"))["archive_state"] == "conflict"

    asyncio.run(check())
