"""
创建日期：2026-09-08
文件功能：单一事件发送器分配序号，先登记后交付，保留动作交付不确定状态。
"""

import asyncio
import json
from typing import Any, Protocol

from meta_agent.adapters.chat_content import open_history_url
from meta_agent.contracts import (
    AnswerView,
    EventType,
    OutboundEvent,
    RunRecord,
    fingerprint,
    utcnow,
)
from meta_agent.infrastructure.repository import Repository


class EventAdapter(Protocol):
    """第三方适配层只消费事件，不参与任务或命令生成。"""

    def encode(self, event: OutboundEvent) -> str: ...


class NativeEventAdapter:
    def encode(self, event: OutboundEvent) -> str:
        data = json.dumps(event.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        return f"id: {event.event_id}\nevent: {event.type}\ndata: {data}\n\n"


class EventEmitter:
    def __init__(self, record: RunRecord, repository: Repository) -> None:
        self.record, self.repository = record, repository
        self.queue: asyncio.Queue[OutboundEvent | None] = asyncio.Queue(maxsize=128)
        self.lock = asyncio.Lock()
        self.closed = False
        self.answer_views: dict[str, AnswerView] = {}

    async def emit(
        self,
        kind: EventType,
        payload: dict[str, Any],
        *,
        task_id: str | None = None,
        goal_id: str | None = None,
        answer_view: AnswerView | None = None,
    ) -> OutboundEvent:
        async with self.lock:
            if self.closed:
                raise asyncio.CancelledError
            seq = len(self.record.events) + 1
            if kind == "completed":
                payload = {**payload, "event_range": {"first_seq": 1, "last_seq": seq}}
            event = OutboundEvent(
                request_id=self.record.request_id,
                run_id=self.record.run_id,
                conversation_id=self.record.conversation_id,
                seq=seq,
                type=kind,
                payload=payload,
                task_id=task_id,
                goal_id=goal_id,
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
                if (
                    event
                    and event.type == "action_ready"
                    and event.payload["action_id"] == action_id
                ):
                    self.record.metrics.setdefault("action_transport_ms", {})[action_id] = (
                        utcnow() - self.record.created_at
                    ).total_seconds() * 1000
            if changed:
                await self.repository.save_run(self.record)

    async def finish(self) -> None:
        await self.queue.put(None)

    async def disconnect(self) -> None:
        async with self.lock:
            self.closed = True
            for action in self.record.action_delivery:
                self.record.action_delivery[action] = "delivery_unknown"
            await self.repository.save_run(self.record)
