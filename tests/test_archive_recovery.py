# 创建日期：2026-12-14
# 文件功能：验证核验中断后末块和交付并重建可确认摘要。
"""Tail committed, manifest not sealed. Only complete, verifiable runs may be recovered."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from meta_agent.archive.export import Manifest, export_runs, verify
from meta_agent.archive.recovery import recover_summary
from meta_agent.archive.store import ArchiveConflict, ArchiveGap, MemoryArchiveStore
from meta_agent.archive.trace import RunTrace, span
from meta_agent.archive.writer import ArchiveWriter
from meta_agent.contracts import OutboundEvent, RunRecord
from tests.helpers.runtime import request, runtime

SCOPE = dict(
    run_id="Rtail", tenant_id="Tenant", thread_id="Thread", owner_key="Owner", space_id=None
)
META = {
    **SCOPE,
    "response_mode": "streaming",
    "ingress_id": "call",
    "scope_key": "scope",
    "created_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
}
SETTINGS = SimpleNamespace(chat_archive_queue_mb=8, cleanup_interval_seconds=60)


def _record():
    key = dict(run_id="Rtail", request_id="q", conversation_id="c")
    event = OutboundEvent(
        **key,
        type="completed",
        seq=1,
        created_at=META["created_at"],
        payload=dict(
            event_range=dict(first_seq=1, last_seq=1),
            goal_statuses={},
            task_statuses={},
            outcome="succeeded",
        ),
    )
    return RunRecord(
        **key,
        request_hash="h",
        scope_key=META["scope_key"],
        events=[event],
        archive_meta=META,
        action_delivery={"A": "dispatched"},
    )


async def _run(store):
    writer = ArchiveWriter(store, SETTINGS, None, None)
    writer.start()
    record = _record()
    trace = RunTrace(META, writer)
    try:
        writer.offer(trace, "open", META)
        trace.capture("run.accepted", **META)
        with trace.bind(), span("model", "agent"):
            trace.capture("model.input", messages=["训练💡"])
            trace.capture("model.output", public_content="ok")
        trace.capture("history.commit", history_state="committed")
        trace.delivery("A", "registered", "delivery_unknown")
        trace.terminal(record)
        trace.close_run()
        trace.capture("transport.frame", ingress_id="call", frame_seq=1, action_ids=["A"])
        trace.delivery("A", "send", "dispatched")
        trace.close_transport("closed")
        await writer.drain()
    finally:
        await writer.close()
    return writer, record


async def check_reconstruction(store, tmp_path, monkeypatch):
    async def unavailable(*args):
        raise RuntimeError("simulated crash before seal")

    with monkeypatch.context() as patch:
        patch.setattr(store, "seal", unavailable)
        writer, record = await _run(store)
    row = await store.get("Rtail")
    assert row["archive_state"] == "open" and row["last_seq"]
    await writer._repair(row, record)
    row = await store.get("Rtail")
    assert row["archive_state"] == "complete"
    assert row["history_state"] == "committed"
    assert row["model_call_count"] == 1
    assert row["transport_closed_at"]
    assert row["run_elapsed_ms"] is not None
    manifest = Manifest(
        batch_id="B",
        operator="offline",
        purpose="review",
        cutoff=datetime.now(UTC),
        runs=[SCOPE],
        allow_full=True,
    )
    output = tmp_path / "recovered"
    receipt = await export_runs(store, manifest, output, full=True)
    assert verify(output, receipt) == 1


def test_reconstruct_tail_after_commit(tmp_path, monkeypatch):
    asyncio.run(check_reconstruction(MemoryArchiveStore(), tmp_path, monkeypatch))


def test_recompute_complete_runtime_trace():
    async def check():
        async with runtime(chat_archive_enabled=True) as (container, backend):
            writer = container.application.archive
            run = await container.application.execute(request("解读最近训练"))
            await writer.drain()
            before = len(backend.calls)
            row = await writer.store.get(run.record.run_id)
            summary = await recover_summary(writer.store, row)
            assert summary and summary["content_hash"] == row["content_hash"]
            assert summary["history_state"] == "committed"
            assert summary["logical_tool_count"] == row["logical_tool_count"] > 0
            assert before == len(backend.calls)

    asyncio.run(check())


@pytest.mark.parametrize("fault", ["missing", "altered"])
def test_quarantine_damaged_block(fault):
    async def check():
        store = MemoryArchiveStore()
        await _run(store)
        if fault == "missing":
            del store._blocks["Rtail", 1]
        else:
            store._blocks["Rtail", 1]["payload"] = b"tampered"
        with pytest.raises((ArchiveConflict, ArchiveGap)):
            await recover_summary(store, await store.get("Rtail"))
        assert (await store.get("Rtail"))["archive_state"] == "conflict"

    asyncio.run(check())


@pytest.mark.parametrize(
    "fault",
    [
        "seq",
        "terminal_digest",
        "count",
        "transport",
        "delivery",
        "unclosed",
        "cross_run",
        "partial",
        "no_tail",
        "explicit_gap",
    ],
)
def test_refuse_invalid_recovery(fault):
    async def check():
        source = MemoryArchiveStore()
        await _run(source)
        row = await source.get("Rtail")
        events = await source.deliveries("Rtail")
        raw = b"".join([b async for b in source.parts("Rtail")])
        records = [json.loads(line) for line in raw.splitlines()]
        if fault == "seq":
            records[1]["seq"] = 1
        elif fault == "terminal_digest":
            row["terminal_digest"] = "0" * 64
        elif fault == "count":
            records[-1]["data"]["summary"]["model_call_count"] = 3
        elif fault == "transport":
            records[-2]["type"] = "other"
        elif fault == "delivery":
            events.pop()
        elif fault == "unclosed":
            next(r for r in records if r["type"] == "span.end")["type"] = "missing"
        elif fault == "cross_run":
            records[1]["run_id"] = "Rother"
        elif fault == "no_tail":
            row["last_seq"] = None
        elif fault == "explicit_gap":
            records[-1]["data"]["gaps"] = {"lost": 1}
        encoded = b"".join(json.dumps(rec, ensure_ascii=False).encode() + b"\n" for rec in records)
        if fault == "partial":
            encoded = encoded[:-4]
        target = MemoryArchiveStore()
        await target.open(META)
        for e in events:
            await target.delivery("Rtail", e)
        split = encoded.index("💡".encode()) + 1
        await target.append("Rtail", 1, 0, encoded[:split])
        await target.append("Rtail", 2, split, encoded[split:])
        digest = sha256()
        assert await recover_summary(target, row, digest=digest) is None
        assert digest.digest() == sha256(encoded).digest()

    asyncio.run(check())
