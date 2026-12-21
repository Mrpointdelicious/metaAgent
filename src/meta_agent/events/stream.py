"""
创建日期：2026-09-08
文件功能：单一事件发送器分配序号，先登记后交付，保留动作交付不确定状态。
"""

import asyncio
import json
import logging
from typing import Any, Protocol

from meta_agent.adapters.chat_content import open_history_url
from meta_agent.archive.trace import RunTrace, span
from meta_agent.contracts import (
    AnswerView,
    EventType,
    OutboundEvent,
    RunRecord,
    fingerprint,
    utcnow,
)
from meta_agent.infrastructure.repository import Repository

logger = logging.getLogger(__name__)


class EventAdapter(Protocol):
    """第三方适配层只消费事件，不参与任务或命令生成。"""

    def encode(self, event: OutboundEvent) -> str: ...


class NativeEventAdapter:
    def encode(self, event: OutboundEvent) -> str:
        data = json.dumps(event.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        return f"id: {event.event_id}\nevent: {event.type}\ndata: {data}\n\n"


class EventEmitter:
    def __init__(self, record: RunRecord, repository: Repository) -> None:
        self.trace: RunTrace | None = None
        self.record, self.repository = record, repository
        self.queue: asyncio.Queue[OutboundEvent | None] = asyncio.Queue(maxsize=128)
        self.lock = asyncio.Lock()
        self.closed = False
        self.terminal_error: OutboundEvent | None = None
        self.answer_views: dict[str, AnswerView] = {}

    def _event(self, kind, payload, seq, *, task_id=None, goal_id=None):
        return OutboundEvent(
            request_id=self.record.request_id,
            run_id=self.record.run_id,
            conversation_id=self.record.conversation_id,
            seq=seq,
            type=kind,
            payload=payload,
            task_id=task_id,
            goal_id=goal_id,
        )

    async def finalize_once(
        self, payload: dict[str, Any], *, interruption: str | None = None
    ) -> OutboundEvent:
        """先确认同一运行快照，再按连接状态交付。恢复不会重放任何业务事件。"""
        async with self.lock:
            if existing := self.record.completed:
                return existing
            candidate = self.record.model_copy(deep=True)
            if interruption is not None:
                candidate.events.append(
                    self._event(
                        "task_failed",
                        {"text": interruption, "code": "process_interrupted", "retryable": False},
                        len(candidate.events) + 1,
                    )
                )
            seq = len(candidate.events) + 1
            event = self._event(
                "completed", {**payload, "event_range": {"first_seq": 1, "last_seq": seq}}, seq
            )
            candidate.status = payload["outcome"]
            candidate.events.append(event)
            candidate.metrics.setdefault("event_ready_ms", {})["completed"] = (
                event.created_at - candidate.created_at
            ).total_seconds() * 1000
            with span("persistence", "terminal_commit"):
                saved, created = await self.repository.commit_completion(
                    candidate, recovery=interruption is not None
                )
            self.record.status = saved.status
            self.record.events = saved.events
            self.record.metrics = saved.metrics
            self.record.action_delivery = saved.action_delivery
            self.record.goal_statuses = saved.goal_statuses
            self.record.results = saved.results
        if self.trace:
            self.trace.capture("event.emitted", event=saved.completed)
            self.trace.terminal(saved)
        if created and interruption is None and not self.closed:
            await self.queue.put(event)
        return saved.completed

    async def unconfirmed(self, message: str) -> None:
        """仅通知本次传输，不把未经确认的运行写成成功或生成第二份完成事件。"""
        if self.trace:
            self.trace.gap("terminal_unconfirmed")
        self.record.status = "running"
        self.terminal_error = self._event(
            "task_failed",
            {"code": "run_save_unconfirmed", "text": message, "retryable": False},
            len(self.record.events) + 1,
        )
        if not self.closed:
            await self.queue.put(self.terminal_error)

    async def emit(
        self,
        kind: EventType,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
        goal_id: str | None = None,
        answer_view: AnswerView | None = None,
    ) -> OutboundEvent:
        if kind == "completed":
            return await self.finalize_once(payload)
        async with self.lock:
            if self.closed or self.record.completed:
                raise asyncio.CancelledError
            event = self._event(
                kind, payload, len(self.record.events) + 1, task_id=task_id, goal_id=goal_id
            )
            if kind == "action_ready":
                self.record.action_delivery[payload["action_id"]] = "delivery_unknown"
            if answer_view is not None:
                # 仅接受由本轮已完成任务产生的跳转，不能从模型文字推导操作。
                view = answer_view.model_copy(deep=True)
                tid = view.open_history_task_id
                view.open_history_action_id = view.open_history_command_order = None
                if tid and open_history_url(self.record, tid):
                    digest = fingerprint([self.record.run_id, tid, "open_page"])
                    view.open_history_action_id = "action_open_" + digest[:24]
                    view.open_history_command_order = 1 + max(
                        (
                            e.payload["command_order"]
                            for e in self.record.events
                            if e.type == "action_ready"
                        ),
                        default=0,
                    )
                    self.record.action_delivery.setdefault(
                        view.open_history_action_id, "delivery_unknown"
                    )
                else:
                    view.open_history_task_id = None
                self.answer_views[event.event_id] = view
                await self.repository.save_run_views(
                    self.record.scope_key, self.record.run_id, self.answer_views
                )
            self.record.events.append(event)
            timing = self.record.metrics.setdefault("event_ready_ms", {})
            timing.setdefault(
                kind, (event.created_at - self.record.created_at).total_seconds() * 1000
            )
            await self.repository.save_run(self.record)
        if self.trace:
            self.trace.capture("event.emitted", event=event)
            if kind in {"answer_part", "clarification"}:
                self.trace.capture(
                    "answer.version",
                    stage="internal",
                    projection_kind="observed",
                    event_ids=[event.event_id],
                    text=payload.get("text"),
                    revision=payload.get("revision"),
                    replaces=payload.get("replaces"),
                    goal_id=goal_id,
                )
            if kind == "action_ready":
                self.trace.delivery(
                    payload["action_id"], "registered", "delivery_unknown", event.event_id
                )
        if not self.closed:
            await self.queue.put(event)
        return event

    async def mark_dispatched(
        self,
        event: OutboundEvent | None = None,
        *,
        dispatched_action_ids: list[str] | None = None,
    ) -> None:
        # Native 仍按原事件确认，Dify 按实际发送的 message 内容确认。
        if dispatched_action_ids is None:
            if event is None or event.type != "action_ready":
                return
            dispatched_action_ids = [event.payload["action_id"]]
        if not dispatched_action_ids:
            return
        async with self.lock:
            if self.closed:
                return
            changed = False
            for action_id in dispatched_action_ids:
                if self.record.action_delivery.get(action_id) != "delivery_unknown":
                    continue
                self.record.action_delivery[action_id] = "dispatched"
                changed = True
                if self.trace:
                    self.trace.delivery(
                        action_id,
                        "dispatched",
                        "dispatched",
                        event.event_id if event and event.type == "action_ready" else None,
                    )
                if (
                    event
                    and event.type == "action_ready"
                    and event.payload["action_id"] == action_id
                ):
                    self.record.metrics.setdefault("action_transport_ms", {})[action_id] = (
                        utcnow() - self.record.created_at
                    ).total_seconds() * 1000
            if changed:
                await self._save_delivery()

    async def _save_delivery(self) -> None:
        """迟到的传输回执只更新动作字段，不覆盖完成事件或刷新 TTL。"""
        try:
            await self.repository.save_delivery(self.record)
        except Exception as exc:
            logger.error(
                "action delivery unconfirmed run_id=%s error_type=%s",
                self.record.run_id,
                type(exc).__name__,
            )

    async def finish(self) -> None:
        if not self.closed:
            await self.queue.put(None)

    def stop_delivery(self) -> None:
        """消费者已离开，释放可能阻塞在满队列上的生产者。"""
        self.closed = True
        while not self.queue.empty():
            self.queue.get_nowait()

    async def disconnect(self) -> None:
        self.stop_delivery()
        async with self.lock:
            for action in self.record.action_delivery:
                self.record.action_delivery[action] = "delivery_unknown"
                if self.trace:
                    self.trace.delivery(action, "disconnect", "delivery_unknown")
            if self.record.action_delivery:
                await self._save_delivery()
