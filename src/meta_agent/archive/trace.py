# 创建日期：2026-12-14
# 文件功能：隔离每次运行的 Trace 采集、计时与交付状态。
"""Per-run local capture. Never put a live business object into the archive queue."""

import asyncio
import json
import logging
import re
import time
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from uuid import uuid4

from meta_agent.archive.scrub import Scrubber
from meta_agent.contracts import fingerprint, utcnow
from meta_agent.prompts.registry import PromptBundle

logger = logging.getLogger(__name__)
_clock = uuid4().hex
_trace = ContextVar("archive_trace", default=None)
_parent = ContextVar("archive_parent", default=None)


def active():
    return _trace.get() is not None


def current_span():
    op = _parent.get()
    return op.id if op else None


def protect(*values):
    if trace := _trace.get():
        trace.scrub.protect(*values)


def capture(event_type, **data):
    if trace := _trace.get():
        return trace.capture(event_type, **data)
    return None


@dataclass(slots=True)
class Operation:
    id: str | None = None
    parent: str | None = None
    status: str = "ok"
    links: list = field(default_factory=list)
    children: bool = False

    def link(self, rel, target_id):
        if target_id and self.id:
            self.links.append({"rel": rel, "target_id": target_id})


@contextmanager
def span(kind, name, **data):
    trace = _trace.get()
    if not trace:
        yield Operation()
        return
    parent = _parent.get()
    if parent:
        parent.children = True
    op = Operation(uuid4().hex, current_span())
    token = _parent.set(op)
    started = trace.now()
    error = None
    trace.open_spans.add(op.id)
    trace.capture("span.start", kind=kind, name=name, **data)
    try:
        yield op
    except BaseException as exc:
        op.status = (
            "cancelled"
            if isinstance(exc, asyncio.CancelledError)
            else "timeout"
            if op.status == "timeout" or isinstance(exc, TimeoutError)
            else "error"
        )
        error = type(exc).__name__
        raise
    finally:
        duration = trace.now() - started
        leaf = not op.children and kind != "scheduler_wait"
        trace.capture(
            "span.end", status=op.status, duration_us=duration, error_code=error, leaf=leaf
        )
        if kind in {"model", "tool"}:
            trace._offer("flush", None)
        if leaf:
            trace.leaf(op.id, duration)
        trace.open_spans.discard(op.id)
        _parent.reset(token)


@asynccontextmanager
async def admission(lease, name, **data):
    """Measure only the acquisition, without changing lock order or exception handling."""
    started = time.monotonic_ns()
    acquired = False

    def record():
        if trace := _trace.get():
            now = time.monotonic_ns()
            duration = (now - started) // 1000
            timing_id = uuid4().hex
            if parent := _parent.get():
                parent.children = True
            trace.capture(
                "timing",
                name=name,
                timing_id=timing_id,
                acquired=acquired,
                start_us=(started - trace.origin) // 1000,
                end_us=(now - trace.origin) // 1000,
                duration_us=duration,
                **data,
            )
            trace.leaf(timing_id, duration)

    try:
        async with lease as value:
            acquired = True
            record()
            yield value
    finally:
        if not acquired:
            record()


def terminal_values(record, source):
    event = record.completed
    payload = event.payload
    claims = dict(
        run_id=record.run_id,
        event_id=event.event_id,
        seq=event.seq,
        outcome=payload["outcome"],
        goal_statuses=payload.get("goal_statuses", {}),
        task_statuses=payload.get("task_statuses", {}),
    )
    error = next(
        (e.payload.get("code") for e in reversed(record.events) if e.type == "task_failed"), None
    )
    if error and not re.fullmatch(r"[a-z][a-z0-9_]{0,95}", error):
        error = "unclassified_error"
    return dict(
        completed_event_id=event.event_id,
        terminal_digest=fingerprint(claims),
        run_outcome=claims["outcome"],
        goal_statuses=claims["goal_statuses"],
        task_statuses=claims["task_statuses"],
        error_code=error,
        completed_at=event.created_at,
        archive_source=source,
    )


class RunTrace:
    def __init__(self, meta, writer, *, start_ns=None):
        self.meta = meta
        self.run_id = meta["run_id"]
        self.writer = writer
        self.records = []
        self.origin = start_ns or time.monotonic_ns()
        self.scrub = Scrubber()
        self.seq = 0
        self.open_spans = set()
        self.gaps = {}
        self.tool_calls = set()
        self.reports = set()
        self.projected_reports = set()
        self.artifacts = {}
        self.actions = {}
        self.action_frames = {}
        self.terminal_id = None
        self.run_closed = False
        self.transport_closed = False
        self.sealed = False
        self.summary = dict(
            model_call_count=0,
            logical_tool_count=0,
            http_attempt_count=0,
            cache_hit_count=0,
            report_count=0,
            tool_names=[],
            history_state="not_applicable",
        )

    @contextmanager
    def bind(self):
        t = _trace.set(self)
        p = _parent.set(None)
        try:
            yield self
        finally:
            _parent.reset(p)
            _trace.reset(t)

    def now(self):
        return (time.monotonic_ns() - self.origin) // 1000

    def gap(self, reason):
        if reason not in self.gaps:
            logger.warning("archive gap run_id=%s reason=%s", self.run_id, reason)
            self.gaps[reason] = {"first_seq": self.seq, "last_seq": self.seq, "count": 0}
        self.gaps[reason].update(last_seq=self.seq, count=self.gaps[reason]["count"] + 1)

    def leaf(self, op_id, duration):
        if duration / 1000 > self.summary.get("slowest_leaf_ms", -1):
            self.summary.update(slowest_leaf_ms=duration / 1000, slowest_leaf_span_id=op_id)

    def _offer(self, kind, value):
        if self.writer is None:
            if kind == "record":
                self.records.append(json.loads(value))
            return True
        try:
            return self.writer.offer(self, kind, value)
        except Exception as exc:
            self.gap(type(exc).__name__)
            return False

    def capture(
        self,
        event_type,
        *,
        _state="full",
        _reason=None,
        _prompt_bundle=None,
        _prompt_preferences=False,
        **data,
    ):
        if self.sealed:
            return None
        self.seq += 1
        # 需要采集的内容投影失败时保留占位事件，不能把本轮封存为完整。
        if _state == "unavailable":
            self.gap(_reason or "projection_unavailable")
        try:
            op = _parent.get() if _trace.get() is self else None
            scrub = self.scrub
            scrub.omitted = []
            safe = scrub.clean(data)
            if event_type == "context.built" and isinstance(_prompt_bundle, PromptBundle):
                # 只在脱敏后计算封闭的静态标识，避免登录名片段误遮版本或散列。
                safe.update(_prompt_bundle.metadata(preferences=_prompt_preferences))
            if event_type == "model.input":
                safe["prompt_hash"] = fingerprint([safe.get("system_prompt"), safe.get("messages")])
                safe["tool_schema_hash"] = fingerprint(safe.get("tools", []))
            descriptor = {"state": _state, "policy_version": "p1"}
            if scrub.omitted:
                descriptor.update(omitted_paths=scrub.omitted)
                if _state == "full":
                    descriptor["state"] = "redacted"
                _reason = _reason or "field_policy"
            if _reason:
                descriptor["reason"] = _reason
            record = dict(
                v=1,
                seq=self.seq,
                run_id=self.run_id,
                clock_id=_clock,
                offset_us=self.now(),
                type=event_type,
                span_id=op.id if op else self.run_id,
                parent_span_id=(op.parent or self.run_id) if op else None,
                links=op.links if op else [],
                data=safe,
                capture=descriptor,
            )
            line = (
                json.dumps(
                    record,
                    ensure_ascii=False,
                    allow_nan=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
                + b"\n"
            )
            self._observe(event_type, safe, record["span_id"])
            if self._offer("record", line):
                return self.seq
            self.gap("queue_full")
        except Exception as exc:
            self.gap(type(exc).__name__)
        return None

    def _observe(self, kind, data, sid):
        s = self.summary
        if kind == "model.input":
            s["model_call_count"] += 1
        elif kind == "tool.validated" and data.get("executed"):
            self.tool_calls.add(data.get("logical_call_id") or sid)
            s["logical_tool_count"] = len(self.tool_calls)
            if data.get("name") and data["name"] not in s["tool_names"]:
                s["tool_names"].append(data["name"])
        elif kind == "http.request" and not data.get("auth") and not data.get("simulated"):
            s["http_attempt_count"] += 1
        elif kind == "cache.lookup" and data.get("hit"):
            s["cache_hit_count"] += 1
        elif kind == "report.stage" and data.get("report_id"):
            self.reports.add(data["report_id"])
            if data.get("stage") == "projection":
                self.projected_reports.add(data["report_id"])
            s["report_count"] = len(self.reports)
            if data.get("artifact_ref"):
                self.artifacts[data["artifact_ref"]] = data["report_id"]
        elif kind == "history.commit" and s["history_state"] != "committed":
            s["history_state"] = data["history_state"]

    def terminal(self, record):
        if self.terminal_id or not record.completed:
            return
        try:
            values = terminal_values(record, "live")
            self.terminal_id = values["completed_event_id"]
            self.summary["run_elapsed_ms"] = self.now() / 1000
            self.capture("run.terminal", outcome=values["run_outcome"], **values)
            self._offer("terminal", values)
        except Exception as exc:
            self.gap(type(exc).__name__)

    def delivery(self, action_id, kind, status, event_id=None):
        if not action_id:
            return
        try:
            seq, old, old_event = self.actions.get(action_id, (0, None, None))
            if old == status and kind != "transport_closed":
                return
            self.actions[action_id] = (seq + 1, status, event_id or old_event)
            self._offer(
                "delivery",
                dict(
                    action_id=action_id,
                    source_seq=seq + 1,
                    kind=kind,
                    status=status,
                    event_id=event_id or old_event,
                    frame_seq=self.action_frames.get(action_id),
                    transport=self.meta.get("response_mode", "none"),
                    ingress_id=self.meta.get("ingress_id"),
                    recorded_at=utcnow(),
                ),
            )
        except Exception as exc:
            self.gap(type(exc).__name__)

    def close_transport(self, reason):
        if self.transport_closed:
            return
        self.transport_closed = True
        elapsed = self.now() / 1000 if reason != "not_applicable" else None
        self.summary.update(
            transport_state=reason, transport_elapsed_ms=elapsed, transport_closed_at=utcnow()
        )
        self.capture(
            "transport.closed", ingress_id=self.meta.get("ingress_id"), closed_reason=reason
        )
        self._finish()

    def close_run(self):
        self.run_closed = True
        if self.meta.get("response_mode", "none") == "none":
            self.close_transport("not_applicable")
        self._finish()

    def _finish(self):
        if self.sealed or not (self.run_closed and self.transport_closed):
            return
        for aid, (_, status, _) in list(self.actions.items()):
            self.delivery(aid, "transport_closed", status)
        for report in sorted(self.reports - self.projected_reports):
            for stage in ("projection", "server_send", "client_ack"):
                self.capture(
                    "report.stage",
                    report_id=report,
                    stage=stage,
                    result="unknown" if stage == "client_ack" else "skipped",
                    reason="no_observed_frame",
                )
        if self.open_spans:
            self.gap("unclosed_spans")
        if not self.terminal_id:
            self.gap("terminal_unconfirmed")
        if self.gaps:
            self.capture("trace.gap", missing_seq_ranges=self.gaps, observed_at_utc=utcnow())
        self.capture(
            "trace.summary",
            summary=self.summary,
            gaps=self.gaps,
            delivery_heads={k: a[0] for k, a in self.actions.items()},
        )
        self.sealed = True
        self.scrub.secrets.clear()
        self.scrub.private_numbers.clear()
        self._offer("finish", self.seq)
