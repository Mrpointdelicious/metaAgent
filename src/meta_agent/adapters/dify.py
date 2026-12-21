"""
创建日期：2026-08-29
文件功能：生成 Dify chat-messages 风格的 SSE 事件与阻塞响应，作为 drop-in 兼容层。

流式返回对齐 Dify chatflow 的生命周期事件：workflow_started →（每工具）node_started /
node_finished → message → workflow_finished → message_end。阻塞返回仍只给最终 message。
"""

import json
import re
import time
from typing import Any

from meta_agent.adapters.chat_content import (
    filter_legacy_action_delivery,
    history_save_failure,
    normalize_artifact_item,
    project_event,
    sanitize_display_text,
)
from meta_agent.contracts import OutboundEvent, RunRecord, identifier


def _now() -> int:
    return int(time.time())


def _dify_status(outcome: str | None) -> str:
    """内部 OutcomeStatus -> Dify node/workflow 状态。"""
    return "succeeded" if outcome in {"succeeded", "partial"} else "failed"


class DifyEventFactory:
    """生成 Dify chat-messages 兼容事件。"""

    def __init__(self, task_id: str, conversation_id: str) -> None:
        self.task_id = task_id
        self.conversation_id = conversation_id
        # Dify 中 message_id（消息）与 task_id（工作流运行）是两个不同标识。
        self.message_id = identifier("msg")

    def _envelope(self, event: str) -> dict[str, Any]:
        return {
            "event": event,
            "task_id": self.task_id,
            "id": self.message_id,
            "message_id": self.message_id,
            "conversation_id": self.conversation_id,
            "created_at": _now(),
        }

    def message(self, answer: str, metadata: dict | None = None) -> dict[str, Any]:
        body = self._envelope("message")
        body["mode"] = "chat"
        body["answer"] = answer
        if metadata:
            body["metadata"] = metadata
        return body

    def message_end(self, metadata: dict[str, Any]) -> dict[str, Any]:
        body = self._envelope("message_end")
        body["metadata"] = metadata
        return body

    def workflow_started(self, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        inputs = inputs or {}
        workflow_id = str(inputs.get("sys.workflow_id") or inputs.get("workflow_id") or "metaagent")
        body = self._envelope("workflow_started")
        # Dify 中 workflow_run_id 与 task_id 同值，指向本次工作流运行；前端据此回显入参。
        body["workflow_run_id"] = self.task_id
        body["data"] = {
            "id": self.task_id,
            "workflow_id": workflow_id,
            "sequence_number": 1,
            "inputs": inputs,
            "created_at": _now(),
        }
        return body

    def node_started(
        self, node_id: str, title: str, index: int, node_type: str = "tool"
    ) -> dict[str, Any]:
        body = self._envelope("node_started")
        body["data"] = {
            "id": f"{self.task_id}:{node_id}",
            "node_id": node_id,
            "node_type": node_type,
            "title": title,
            "index": index,
            "predecessor_node_id": None,
            "inputs": None,
            "created_at": _now(),
        }
        return body

    def node_finished(
        self,
        node_id: str,
        title: str,
        index: int,
        status: str,
        node_type: str = "tool",
        outputs: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        body = self._envelope("node_finished")
        body["data"] = {
            "id": f"{self.task_id}:{node_id}",
            "node_id": node_id,
            "node_type": node_type,
            "title": title,
            "index": index,
            "predecessor_node_id": None,
            "inputs": None,
            "process_data": None,
            "outputs": outputs,
            "status": status,
            "error": error,
            "elapsed_time": 0.0,
            "execution_metadata": {},
            "created_at": _now(),
            "finished_at": _now(),
        }
        return body

    def workflow_finished(
        self,
        status: str,
        outputs: dict[str, Any] | None = None,
        error: str = "",
    ) -> dict[str, Any]:
        body = self._envelope("workflow_finished")
        body["data"] = {
            "id": self.task_id,
            "workflow_id": "metaagent",
            "status": status,
            "outputs": outputs,
            "error": error,
            "elapsed_time": 0.0,
            "total_tokens": 0,
            "total_steps": 0,
            "created_at": _now(),
            "finished_at": _now(),
        }
        return body

    def error(
        self, message: str, code: str = "agent_execution_failed", status: int = 500
    ) -> dict[str, Any]:
        return {
            "event": "error",
            "task_id": self.task_id,
            "message_id": self.message_id,
            "conversation_id": self.conversation_id,
            "status": status,
            "code": code,
            "message": message,
        }


def empty_metadata() -> dict[str, Any]:
    """Dify message_end 的最小 metadata。"""
    return {"usage": {}, "retriever_resources": []}


def encode_sse(event: dict[str, Any]) -> str:
    """将事件编码成 SSE data 帧。"""
    payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"data: {payload}\n\n"


def encode_ping() -> str:
    """生成与 Dify 流式接口兼容的保活帧。"""
    return "event: ping\n\n"


_SEGMENT_RE = re.compile(r"\[[^\]]*\][^\[]*")


def split_answer_segments(text: str) -> list[str]:
    """把「[标记]值」串联的答复拆成多个片段，每个片段对应一个 message。

    "[timestamp=150.26][ScenePoint:]5[ClickPoint:]1[Answer:]好的。" ->
        ["[timestamp=150.26]", "[ScenePoint:]5", "[ClickPoint:]1", "[Answer:]好的。"]
    结构化 JSON 或不含 '[' 的纯文本保持单条，避免拆坏结构化事件。
    """
    if not text or text.lstrip().startswith("{") or "[" not in text:
        return [text]
    segments = _SEGMENT_RE.findall(text)
    if not segments:
        return [text]
    # 只有片段能完整拼回原文时才拆分，否则（前导/夹缝裸文本）保留原文。
    if "".join(segments) != text:
        return [text]
    return segments


def split_json_frames(text: str) -> list[str]:
    """把一行 JSON 按顶层逗号切成多帧，各帧拼接严格等于原文。

    用于 streaming 的五键 answer：前端逐帧累加 answer 即还原完整 JSON。
    切点只取对象/数组第一层的逗号，跳过字符串内(含转义)与嵌套结构，
    因此 text 值里出现逗号、引号或 '{' 都不会被误切。非 JSON 文本原样单帧。
    """
    if not text or not text.lstrip().startswith("{"):
        return [text]
    frames: list[str] = []
    start, depth = 0, 0
    in_string, escape = False, False
    for i, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch == "," and depth == 1:
            frames.append(text[start : i + 1])
            start = i + 1
    frames.append(text[start:])
    if "".join(frames) != text:
        return [text]
    return frames


class DifyEventAdapter:
    """把内部 OutboundEvent 转成 Dify chat-messages 的 SSE 帧；无关事件返回空串。

    内部事件流只有 accepted / progress / answer_part / task_failed / completed 等，
    没有显式的 node 开始结束。这里把带 task_id 的 progress（agent 模式的工具调用）
    当作一个 node，串行工具由下一个 progress 或终态事件触发 node_finished。
    """

    def __init__(self, record: RunRecord, *, structured=False, views=None, settings=None) -> None:
        self.record = record
        self.structured = structured
        self.views = {} if views is None else views
        self.settings = settings
        self.dispatched_action_ids: list[str] = []
        self._sent_actions: set[str] = set()
        self._sent_reports: set[str] = set()
        self._pending_reports: dict[str, dict] = {}
        self._save_failure: OutboundEvent | None = None
        self.factory = DifyEventFactory(record.run_id, record.conversation_id)
        self._workflow_started = False
        self._workflow_finished = False
        self._nodes: dict[str, dict[str, Any]] = {}
        self._next_index = 0
        self._answer_texts: list[str] = []

    def _node_meta(self, task_id: str) -> tuple[str, str]:
        result = self.record.results.get(task_id)
        if result is not None:
            title = str(result.outputs.get("tool_name") or task_id)
            return title, "tool"
        if self.record.plan is not None:
            for task in self.record.plan.tasks:
                if task.task_id == task_id:
                    return task.capability, "tool"
        return task_id, "tool"

    def _finish_node(self, task_id: str) -> str:
        node = self._nodes.get(task_id)
        if node is None:
            return ""
        title, node_type = self._node_meta(task_id)
        result = self.record.results.get(task_id)
        outcome = result.status if result is not None else "failed"
        error = None
        if result is not None and result.status not in {"succeeded", "partial"}:
            error = result.code or "failed"
        self._nodes.pop(task_id, None)
        return encode_sse(
            self.factory.node_finished(
                task_id,
                title,
                node["index"],
                _dify_status(outcome),
                node_type=node_type,
                outputs=(
                    result.model_dump(mode="json")["outputs"]
                    if result is not None and self._save_failure is None
                    else None
                ),
                error=error,
            )
        )

    def _finish_open_nodes(self) -> str:
        return "".join(self._finish_node(tid) for tid in list(self._nodes.keys()))

    def _take_reports(self, links=None):
        """增量路径只消费已经到达的事件，剩余制品在 completed 时补发。"""
        reports = []
        for ref in list(self._pending_reports):
            if links is not None and ref not in links:
                continue
            payload = self._pending_reports.pop(ref)
            self._sent_reports.add(ref)
            reports.append(
                normalize_artifact_item(payload, links.get(ref) if links else None, self.settings)
            )
        return reports

    def _structured_message(self, event):
        """结构化流式：只收集文本，不在此发任何 message 帧。

        五键 answer（text/voice/actions/artifacts/timestamp）在 completed 时
        由 SettledDifyAdapter 一次性打包，再切成多帧下发；前端逐帧累加 answer
        即还原与 blocking 完全一致的完整五键 JSON。
        """
        text, _ = project_event(
            self.record, event, self.views, readonly=False, settings=self.settings
        )
        if text:
            self._answer_texts.append(text)
        return ""

    def encode(self, event: OutboundEvent) -> str:
        self.dispatched_action_ids = []
        # 模型可以在发送端消费队列之前完成。失败已知时不再交付队列中尚未发送的操作。
        if event.type == "task_failed" and event.payload.get("code") == "chat_history_save_failed":
            self._save_failure = event
        elif self.record.status == "failed" and self._save_failure is None:
            self._save_failure = history_save_failure(self.record)
        if self._save_failure is not None:
            self._pending_reports.clear()
            if event.type in {"action_ready", "answer_part", "clarification", "artifact_ready"}:
                return ""
        if event.type == "accepted":
            if self._workflow_started:
                return ""
            self._workflow_started = True
            return encode_sse(self.factory.workflow_started(self.record.raw_inputs))
        if event.type == "progress" and event.task_id:
            task_id = event.task_id
            if task_id in self._nodes:
                return ""
            prefix = self._finish_open_nodes()
            title, node_type = self._node_meta(task_id)
            index = self._next_index
            self._next_index += 1
            self._nodes[task_id] = {"index": index}
            return prefix + encode_sse(self.factory.node_started(task_id, title, index, node_type))
        if event.type == "artifact_ready" and self.structured:
            # 报表已在五键 answer 的 artifacts 里统一承载，不再单独发制品帧。
            return ""
        if event.type in {"answer_part", "clarification"}:
            prefix = self._finish_open_nodes()
            if self.structured:
                return prefix + self._structured_message(event)
            self._answer_texts.append(event.payload.get("text", ""))
            segments = split_answer_segments(event.payload["text"])
            return prefix + "".join(
                encode_sse(self.factory.message(segment)) for segment in segments
            )
        if event.type == "task_failed":
            prefix = self._finish_open_nodes()
            text = event.payload.get("text", "")
            return prefix + encode_sse(
                self.factory.error(
                    sanitize_display_text(text) if self.structured else text,
                    code=event.payload.get("code", "agent_execution_failed"),
                )
            )
        if event.type == "action_ready":
            action_id = event.payload["action_id"]
            if action_id in self._sent_actions:
                return ""
            self._sent_actions.add(action_id)
            if self.structured:
                # 场景动作已进五键 answer 的 actions，不再单独发 metadata.actions 帧。
                # 仅在 completed 的五键帧上标记交付，避免前端重复执行。
                return ""
            frame = self.factory.message(event.payload["command_code"])
            self.dispatched_action_ids = [action_id]
            frame["action_id"] = action_id
            frame["command_order"] = event.payload["command_order"]
            return encode_sse(frame)
        if event.type == "completed":
            from meta_agent.events.dify import DifyEventAdapter as SettledDifyAdapter
            from meta_agent.events.dify import dispatched_action_ids

            prefix = self._finish_open_nodes()
            if not self._workflow_finished:
                self._workflow_finished = True
                outcome = event.payload.get("outcome", "succeeded")
                if self.structured:
                    # 与 blocking 共用同一个打包器，保证 streaming 拼接出的 answer
                    # 与 blocking 的 answer 完全一致（同五键、同 voice/timestamp/web）。
                    settled = SettledDifyAdapter(
                        structured=True, views=self.views, settings=self.settings
                    )
                    full_answer = settled.message(self.record)["answer"]
                    # 按顶层键切成多帧，前端逐帧累加 answer 即还原完整五键 JSON。
                    for segment in split_json_frames(full_answer):
                        prefix += encode_sse(self.factory.message(segment))
                    # 动作已随五键帧交付，标记 dispatched。
                    # A failed history commit may suppress actions registered earlier.
                    self.dispatched_action_ids = dispatched_action_ids(
                        {"event": "message", "answer": full_answer}
                    )
                    answer = full_answer
                else:
                    answer = "\n".join(self._answer_texts)
                    if self._save_failure:
                        answer = sanitize_display_text(self._save_failure.payload["text"])
                prefix += encode_sse(
                    self.factory.workflow_finished(
                        _dify_status(outcome), outputs={"answer": answer}
                    )
                )
            return prefix + encode_sse(
                self.factory.message_end(
                    {
                        **empty_metadata(),
                        "status": self.record.status,
                        "action_delivery": (
                            dict(self.record.action_delivery)
                            if self.structured
                            else filter_legacy_action_delivery(self.record)
                        ),
                    }
                )
            )
        return ""
