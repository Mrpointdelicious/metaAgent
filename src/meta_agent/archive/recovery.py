# 创建日期：2026-12-14
# 文件功能：核验中断后末块和交付并重建可确认摘要。
"""Recover the small window after the atomic tail commit but before sealing the manifest."""

import asyncio
import json
from datetime import datetime
from hashlib import sha256

from meta_agent.archive.store import ArchiveConflict, ArchiveGap
from meta_agent.archive.trace import RunTrace


def _require(predicate):
    if not predicate:
        raise ValueError("incomplete trace")


class _Verifier:
    def __init__(self, row):
        self.row = row
        self.trace = RunTrace(row, None)
        self.seen = {row["run_id"]}
        self.started = set()
        self.transport = None
        self.frames = 0
        self.terminal = False
        self.footer = None
        self.actions = set()

    def read(self, event):
        trace = self.trace
        row = self.row
        trace.seq += 1
        _require(event["v"] == row["schema_version"] == 1)
        _require(event["run_id"] == row["run_id"] and event["seq"] == trace.seq)
        kind, data, sid = event["type"], event["data"], event["span_id"]
        _require(isinstance(data, dict) and kind != "trace.gap")
        _require((kind == "run.accepted") == (trace.seq == 1))
        _require((kind == "trace.summary") == (trace.seq == row["last_seq"]))
        if kind == "span.start":
            _require(sid not in self.seen and event["parent_span_id"] in self.seen)
            self.seen.add(sid)
            self.started.add(sid)
        if kind == "span.end":
            self.started.remove(sid)
        _require(sid in self.seen)
        for link in event["links"]:
            _require(link["target_id"] in self.seen)
        for ref in (data.get("proposed_ref"), data.get("context_ref"), *data.get("input_refs", [])):
            if ref:
                seq, sep, _ = ref.partition("#/")
                _require(sep and 0 < int(seq) < trace.seq)
        # Reuse the exact online counter logic on the already scrubbed event, with no writer.
        trace._observe(kind, data, sid)
        if kind == "run.accepted":
            for k in (
                "run_id",
                "thread_id",
                "owner_key",
                "scope_key",
                "tenant_id",
                "space_id",
                "ingress_id",
            ):
                _require(data.get(k) == row.get(k))
        elif kind == "run.terminal":
            _require(not self.terminal)
            for k in (
                "terminal_digest",
                "completed_event_id",
                "run_outcome",
                "goal_statuses",
                "task_statuses",
            ):
                _require(data.get(k) == row.get(k))
            _require(data["outcome"] == row["run_outcome"])
            self.terminal = True
        elif kind == "transport.frame":
            self.frames += 1
            _require(not self.transport and self.frames == data["frame_seq"])
            _require(data.get("ingress_id") == row.get("ingress_id"))
            self.actions.update(data["action_ids"])
        elif kind == "transport.closed":
            _require(not self.transport and data.get("ingress_id") == row.get("ingress_id"))
            self.transport = data["closed_reason"]
        elif kind == "trace.summary":
            _require(not data["gaps"])
            self.footer = data

    def finish(self, events, content_hash):
        _require(not self.started and self.terminal and self.footer and self.transport)
        _require(self.trace.seq == self.row["last_seq"])
        summary = self.footer["summary"]
        _require(summary["transport_state"] == self.transport)
        _require(datetime.fromisoformat(summary["transport_closed_at"]).tzinfo is not None)
        for k, v in self.trace.summary.items():
            _require(summary[k] == v)
        heads = {}
        closed = set()
        for event in events:
            aid = event["action_id"]
            _require(event["run_id"] == self.row["run_id"])
            _require(event["source_seq"] == heads.get(aid, 0) + 1 and aid not in closed)
            heads[aid] = event["source_seq"]
            if event["kind"] == "transport_closed":
                closed.add(aid)
        _require(
            self.actions <= closed
            and set(heads) == closed
            and heads == self.footer["delivery_heads"]
        )
        return {
            **summary,
            "trace_complete": True,
            "content_hash": content_hash,
            "missing_steps": {},
            "missing_reason": None,
        }


async def recover_summary(store, row, *, digest=None):
    """Read the exact bytes once. Semantic gaps are incomplete. DB errors still propagate."""
    try:
        return await _reassemble(store, row, digest)
    except (ArchiveGap, ArchiveConflict):
        # A manifest references immutable committed blocks. Missing or damaged bytes
        # cannot be replaced by reconstructing events from the online chat history.
        await store.quarantine(row["run_id"])
        raise


async def _reassemble(store, row, digest):
    if digest is None:
        digest = sha256()
    checker = _Verifier(row)
    valid = bool(row.get("last_seq") and row.get("terminal_digest"))
    tail = bytearray()
    invalid = (KeyError, TypeError, ValueError, AttributeError, RecursionError)
    async for raw in store.parts(row["run_id"]):
        digest.update(raw)
        if not valid:
            continue
        start = 0
        try:
            while (end := raw.find(b"\n", start)) != -1:
                tail.extend(raw[start:end])
                event = (
                    await asyncio.to_thread(json.loads, tail)
                    if len(tail) > 128 * 1024
                    else json.loads(tail)
                )
                checker.read(event)
                tail.clear()
                start = end + 1
            tail.extend(raw[start:])
        except invalid:
            valid = False
            tail.clear()
    if not valid or tail:
        return None
    deliveries = await store.deliveries(row["run_id"])
    try:
        return checker.finish(deliveries, digest.hexdigest())
    except invalid:
        return None
