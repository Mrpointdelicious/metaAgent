"""
创建日期：2026-09-12
文件功能：将原生终态事件适配为交互聊天文本、报表与 SSE，不重放场景动作。
"""

import json
from typing import Any

from meta_agent.adapters.chat_content import (
    filter_legacy_action_delivery,
    history_save_failure,
    project_settled,
    sanitize_display_text,
    sanitize_history_text,
    select_settled_events,
    strip_executable_web_prefix,
)
from meta_agent.contracts import RunRecord


def history_text(event):
    text = event.payload.get("text", "")
    if (event.goal_id or "").startswith("consultation_room:") and text.lstrip().startswith("{"):
        return sanitize_history_text(text, is_consultation=True)
    return strip_executable_web_prefix(text)


def dispatched_action_ids(frame: dict) -> list[str]:
    if frame["event"] != "message":
        return []
    return [action["action_id"] for action in frame.get("metadata", {}).get("actions", [])]


def _legacy_answer(record, reused):
    events = select_settled_events(record)
    texts = [history_text(e) if reused else e.payload["text"] for e in events]
    answer = "\n\n".join(dict.fromkeys(text for text in texts if text.strip()))
    artifacts = {
        event.payload["artifact_ref"]: event.model_dump(mode="json")["payload"]
        for event in record.events
        if event.type == "artifact_ready"
    }
    for artifact in artifacts.values():
        if artifact["url"] not in answer:
            answer += ("\n\n" if answer else "") + f"![报告图片]({artifact['url']})"
    if not answer and record.status != "running" and not (reused and events):
        answer = "本次请求未形成可展示的回答，请查看运行状态或重新提问。"
    return answer, {"artifacts": list(artifacts.values())}


class DifyEventAdapter:
    def __init__(self, *, structured=False, views=None, settings=None):
        self.structured = structured
        self.views = {} if views is None else views
        self.settings = settings

    def _delivery(self, record):
        if self.structured:
            return dict(record.action_delivery)
        return filter_legacy_action_delivery(record)

    def message(
        self, record: RunRecord, *, reused: bool = False, include_scene_actions: bool = True
    ) -> dict[str, Any]:
        if failure := record.interruption or history_save_failure(record):
            answer = sanitize_display_text(failure.payload["text"])
            fields = {"artifacts": []}
        elif reused and record.status == "running":
            answer, fields = "", {"artifacts": []}
        elif self.structured:
            answer, fields = project_settled(
                record,
                self.views,
                readonly=reused,
                settings=self.settings,
                include_scene_actions=include_scene_actions,
            )
        else:
            answer, fields = _legacy_answer(record, reused)
        message_id = "message_" + record.run_id.removeprefix("run_")
        return {
            "event": "message",
            "task_id": record.run_id,
            "id": message_id,
            "message_id": message_id,
            "conversation_id": record.conversation_id,
            "mode": "chat",
            "answer": answer,
            "metadata": {
                "status": record.status,
                "request_id": record.request_id,
                "reused": reused,
                "tool_calls": record.metrics.get("tool_calls", 0),
                "llm_calls": record.metrics.get("llm_calls", 0),
                "knowledge_retrieval": record.metrics.get("knowledge_retrieval", []),
                "action_delivery": self._delivery(record),
                **fields,
            },
            "created_at": int(record.created_at.timestamp()),
        }

    def frames(self, record: RunRecord) -> list[dict[str, Any]]:
        return list(self.iter_frames(record))

    def iter_frames(self, record: RunRecord):
        message = self.message(record, include_scene_actions=False)
        if record.status in {"failed", "cancelled"}:
            failure = history_save_failure(record) or next(
                (e for e in reversed(record.events) if e.type == "task_failed"), None
            )
            text = message["answer"]
            if self.structured and failure:
                text = sanitize_display_text(failure.payload["text"])
            yield {
                "event": "error",
                "task_id": record.run_id,
                "message_id": message["message_id"],
                "conversation_id": record.conversation_id,
                "status": 500,
                "code": failure.payload["code"] if failure else "request_" + record.status,
                "message": text,
            }
        else:
            yield message
        # 业务 message 交给传输层后，路由才会更新交付状态。
        end_metadata = {
            k: message["metadata"][k]
            for k in (
                "status",
                "request_id",
                "reused",
                "tool_calls",
                "llm_calls",
                "knowledge_retrieval",
                "artifacts",
            )
        }
        end_metadata["action_delivery"] = self._delivery(record)
        yield {
            **{k: message[k] for k in ("task_id", "message_id", "conversation_id", "created_at")},
            "event": "message_end",
            "metadata": end_metadata,
        }

    def encode(self, frame: dict[str, Any]) -> str:
        return "data: " + json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n\n"
