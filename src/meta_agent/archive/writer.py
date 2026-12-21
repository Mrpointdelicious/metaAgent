# 创建日期：2026-12-14
# 文件功能：后台按运行分块写入并按 M1 终态对账。
"""Bounded, ordered handoff. Persistence errors may degrade audit, never replay business."""

import asyncio
import logging
from dataclasses import dataclass, field
from hashlib import sha256
from uuid import uuid4

from meta_agent.archive.scrub import Scrubber
from meta_agent.archive.store import ArchiveConflict, ArchiveGap
from meta_agent.archive.trace import RunTrace, terminal_values

logger = logging.getLogger(__name__)
BLOCK = 1024 * 1024


@dataclass
class Body:
    buf: bytearray = field(default_factory=bytearray)
    digest: object = field(default_factory=sha256)
    offset: int = 0
    part: int = 1
    failed: bool = False


class ArchiveWriter:
    def __init__(self, store, settings, repository, history):
        self.store = store
        self.settings = settings
        self.repository = repository
        self.history = history
        self.queues = [asyncio.Queue(), asyncio.Queue()]
        self.workers = []
        self.limit = settings.chat_archive_queue_mb * 1024 * 1024
        self.pending_bytes = 0
        self.live = {}
        self.repair_task = None
        self.stopping = False
        self._repair_lock = asyncio.Lock()

    def start(self):
        self.workers = [
            asyncio.create_task(self._worker(q), name=f"archive:{i}")
            for i, q in enumerate(self.queues)
        ]
        self.repair_task = asyncio.create_task(self._periodic(), name="archive:reconcile")

    @staticmethod
    def _scrubber(request):
        scrub = Scrubber()
        scrub.protect(
            request.scope.identity_context_token,
            *[
                request.raw_inputs.get(k)
                for k in (
                    "resource_context_token",
                    "identity_context_token",
                    "webyuntoken",
                    "token",
                    "apikey",
                    "apitoken",
                    "maxkbauth",
                    "patientphone",
                    "patientPhone",
                    "patient_phone",
                    "phone",
                    "requesterphone",
                    "requesterPhone",
                    "requester_phone",
                )
            ],
        )
        if request.scope.resource_grant:
            scrub.protect(request.scope.resource_grant.lookup_inputs())
        if request.scope.patient_identity and request.scope.patient_identity.type == "login_name":
            scrub.protect(request.scope.patient_identity.value)
        return scrub

    def metadata(self, request, record, binding):
        scope = request.scope
        scrub = self._scrubber(request)
        return dict(
            run_id=record.run_id,
            request_id=scrub.clean(record.request_id, "/request_id")[:160],
            request_hash=record.request_hash,
            scope_key=record.scope_key,
            owner_key=binding.owner,
            thread_id=binding.thread,
            tenant_id=scope.tenant_id,
            space_id=scope.space_id,
            role=scope.role,
            client_id=scope.client_id,
            conversation_id=record.conversation_id,
            ingress_id=uuid4().hex,
            created_at=record.created_at.isoformat(),
            schema_version=1,
            policy_version="p1",
            code_revision=self.settings.chat_archive_code_revision or self.settings.service_version,
            agent_id=record.metrics["agent_id"],
            profile_version=record.metrics["profile_version"],
            branch=scope.agent_kind,
            orchestration_mode=self.settings.orchestration_mode,
            protocol="compat" if request.protocol == "dify" else request.protocol,
            response_mode=request.response_mode,
            response_format=request.response_format,
        )

    def accept(self, request, record, started, waits):
        # Bound control messages too if a prolonged outage leaves every worker blocked.
        # The small PG marker lets reconciliation account for an entirely missed run.
        if len(self.live) >= max(128, 8 * self.settings.max_concurrent_requests):
            logger.error("archive backlog at capacity run_id=%s", record.run_id)
            return None
        trace = RunTrace(record.archive_meta, self, start_ns=started)
        trace.scrub = self._scrubber(request)
        if request.observer:
            request.observer.bind(trace, record)
        self.live[record.run_id] = trace
        self.offer(trace, "open", trace.meta)
        trace.capture(
            "run.accepted",
            query=request.query,
            allowed_inputs=record.raw_inputs,
            clock_origin="http" if request.observer else "application",
            started_at_utc=request.observer.started_at if request.observer else record.created_at,
            **trace.meta,
        )
        for name, (begin, end) in waits.items():
            leaf = name != "auth" or not waits.keys() & {"identity", "resource_check"}
            trace.capture(
                "timing",
                name=name,
                timing_id=name,
                leaf=leaf,
                start_us=(begin - started) // 1000,
                end_us=(end - started) // 1000,
                duration_us=(end - begin) // 1000,
            )
            if leaf:
                trace.leaf(name, (end - begin) // 1000)
        return trace

    def offer(self, trace, kind, value):
        if self.stopping:
            return False
        if kind == "record":
            if self.pending_bytes + len(value) > self.limit:
                return False
            self.pending_bytes += len(value)
        # Control messages have their own admission budget (one per milestone, not per token).
        self.queues[hash(trace.run_id) % len(self.queues)].put_nowait((trace, kind, value))
        return True

    async def drain(self):
        await asyncio.gather(*(q.join() for q in self.queues))

    async def close(self):
        if self.repair_task:
            self.repair_task.cancel()
            await asyncio.gather(self.repair_task, return_exceptions=True)
        for trace in list(self.live.values()):
            if not trace.run_closed:
                trace.gap("shutdown")
                trace.close_run()
            if not trace.transport_closed:
                trace.close_transport("shutdown")
        try:
            async with asyncio.timeout(5):
                await self.drain()
        except TimeoutError:
            logger.error(
                "archive drain timeout open=%s bytes=%s", len(self.live), self.pending_bytes
            )
        finally:
            self.stopping = True
            for worker in self.workers:
                worker.cancel()
            await asyncio.gather(*self.workers, return_exceptions=True)

    async def _retry(self, method, *args):
        for attempt in range(3):
            try:
                async with asyncio.timeout(5):
                    return await method(*args)
            except ArchiveConflict:
                raise
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.05 * 2**attempt)

    async def _flush(self, trace, body, *, tail=None):
        while len(body.buf) >= BLOCK or tail is not None:
            raw = bytes(body.buf[:BLOCK])
            last = tail is not None and len(body.buf) <= BLOCK
            if last:
                await self._retry(
                    self.store.close_body, trace.run_id, tail, body.part, body.offset, raw
                )
            else:
                await self._retry(self.store.append, trace.run_id, body.part, body.offset, raw)
            body.digest.update(raw)
            body.offset += len(raw)
            body.part += 1
            del body.buf[: len(raw)]
            self.pending_bytes -= len(raw)
            if last:
                break

    async def _worker(self, q):
        bodies = {}
        while True:
            trace, kind, value = await q.get()
            key = trace.run_id
            # A delivery can arrive after the body was sealed. It needs no fresh buffer.
            if kind == "delivery" and key not in bodies:
                try:
                    await self._retry(self.store.delivery, key, value)
                except Exception as exc:
                    logger.warning(
                        "late delivery not archived run_id=%s type=%s", key, type(exc).__name__
                    )
                finally:
                    q.task_done()
                continue
            body = bodies.get(key)
            if body is None:
                body = bodies[key] = Body()
            try:
                if body.failed:
                    if kind == "record":
                        self.pending_bytes -= len(value)
                    continue
                if kind == "open":
                    await self._retry(self.store.open, value)
                elif kind == "record":
                    body.buf.extend(value)
                    await self._flush(trace, body)
                elif kind == "flush" and body.buf:
                    raw = bytes(body.buf)
                    await self._retry(self.store.append, key, body.part, body.offset, raw)
                    body.digest.update(raw)
                    body.offset += len(raw)
                    body.part += 1
                    body.buf.clear()
                    self.pending_bytes -= len(raw)
                elif kind == "terminal":
                    await self._retry(self.store.terminal, key, value)
                elif kind == "delivery":
                    await self._retry(self.store.delivery, key, value)
                elif kind == "finish":
                    await self._flush(trace, body, tail=value)
                    if trace.terminal_id:
                        summary = dict(
                            trace.summary,
                            trace_complete=not trace.gaps,
                            missing_steps=trace.gaps,
                            missing_reason=next(iter(trace.gaps), None),
                            content_hash=body.digest.hexdigest(),
                        )
                        if summary["history_state"] == "unknown":
                            summary["history_state"] = await self._history(trace.meta)
                        await self._retry(self.store.seal, key, summary)
                    # Unconfirmed M1 writes stay open for reconciliation.
            except Exception as exc:
                trace.gap(type(exc).__name__)
                body.failed = True
                self.pending_bytes -= len(body.buf)
                body.buf.clear()
            finally:
                if kind == "finish":
                    bodies.pop(key, None)
                    self.live.pop(key, None)
                q.task_done()

    async def _history(self, meta):
        try:
            async with asyncio.timeout(2):
                row = await self.history.get_for_turn(
                    meta["owner_key"], meta["conversation_id"], meta["run_id"]
                )
            if not row:
                return "not_committed"
            if row["thread_id"] == meta["thread_id"]:
                return "committed"
        except Exception as exc:
            logger.warning("archive history check failed type=%s", type(exc).__name__)
        return "unknown"

    async def _periodic(self):
        while True:
            await self.reconcile()
            await asyncio.sleep(min(60, self.settings.cleanup_interval_seconds))

    async def reconcile(self):
        # 启动扫描与手动/定时对账共用锁，归档故障不阻塞 M1 接受新请求。
        async with self._repair_lock:
            await self._reconcile()

    async def _reconcile(self):
        """Replay only verified M1 metadata, never a prompt, tool, authorization or action."""
        try:
            after = ""
            while rows := await self.store.pending(limit=50, after=after):
                after = rows[-1]["run_id"]
                for row in rows:
                    if row["run_id"] not in self.live:
                        record = await self.repository.archive_run(row["scope_key"], row["run_id"])
                        try:
                            await self._repair(row, record)
                        except (ArchiveConflict, ArchiveGap):
                            logger.error("archive integrity failure run_id=%s", row["run_id"])
                await asyncio.sleep(0)
            async for record in self.repository.archive_runs(existing=self.store.existing):
                if record.run_id in self.live or not record.completed:
                    continue
                row = await self.store.get(record.run_id)
                if not row:
                    await self.store.open(record.archive_meta)
                    row = await self.store.get(record.run_id)
                    await self._repair(row, record)
        except Exception as exc:
            logger.warning("archive reconcile unavailable type=%s", type(exc).__name__)

    async def _repair(self, row, record):
        key = row["run_id"]
        if key in self.live or (record and not record.completed):
            return
        if record and record.archive_meta:
            await self.store.open(record.archive_meta)
            await self.store.terminal(key, terminal_values(record, "recovery"))
        from meta_agent.archive.recovery import recover_summary

        digest = sha256()
        if verified := await recover_summary(self.store, await self.store.get(key), digest=digest):
            if verified["history_state"] == "unknown":
                verified["history_state"] = await self._history(row)
            await self.store.seal(key, verified)
            return
        # Never infer successful transport from PG status. Close only unresolved actions.
        last = {e["action_id"]: e for e in await self.store.deliveries(key)}
        actions = set(last) | set(record.action_delivery if record else ())
        for aid in actions:
            item = last.get(aid, {})
            if item.get("kind") == "transport_closed":
                continue
            seq = item.get("source_seq", 0)
            observed = item.get("status", "delivery_unknown")
            for kind, status in (("recovery", observed), ("transport_closed", observed)):
                if kind == "recovery" and item.get("status") == status:
                    continue
                seq += 1
                await self.store.delivery(
                    key,
                    dict(
                        action_id=aid,
                        source_seq=seq,
                        kind=kind,
                        status=status,
                        transport=row.get("response_mode") or "unknown",
                        ingress_id=row.get("ingress_id"),
                    ),
                )
        reason = (
            "process_interrupted" if record or row.get("terminal_digest") else "terminal_unknown"
        )
        await self.store.seal(
            key,
            dict(
                history_state=await self._history(row),
                trace_complete=False,
                missing_reason=reason,
                missing_steps=[reason],
                transport_state="unknown",
                content_hash=digest.hexdigest(),
            ),
        )
