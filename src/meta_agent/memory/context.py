"""
创建日期：2026-11-17
文件功能：构造仅供当前模型调用使用的偏好区块，保留原始聊天和医疗证据。
"""

import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.memory.schemas import HEALTH_TOOL, MEMORY_TOOLS, PreferenceSnapshot
from meta_agent.prompts.registry import load_template

PREFERENCE_RULES = "\n" + load_template("memory_preference_context").text


def render_preferences(snapshot: PreferenceSnapshot | None) -> str:
    if snapshot is None:
        state = "记忆暂时不可用：使用默认风格及本轮要求，不从旧对话恢复或写入偏好。"
    else:
        items = [{"id": str(i.id), **i.content.model_dump()} for i in snapshot.items]
        state = "当前有效交流风格偏好：" + json.dumps(
            items, ensure_ascii=False, separators=(",", ":")
        )
        if not items:
            state += "。当前没有已保存的交流风格偏好。"
    return PREFERENCE_RULES + state + "\n</patient_response_preferences>"


def _without_tools(messages, names):
    """Remove memory requests and receipts from a copy, including provider-specific calls."""
    projected = []
    hidden = set()

    def keep(call):
        if not isinstance(call, dict):
            return True
        function = call.get("function")
        name = function.get("name") if isinstance(function, dict) else call.get("name")
        if name not in names:
            return True
        if call.get("id"):
            hidden.add(call["id"])
        return False

    for message in messages:
        if isinstance(message, ToolMessage) and (
            message.name in names or message.tool_call_id in hidden
        ):
            continue
        if isinstance(message, AIMessage):
            changes = {}
            for field in ("tool_calls", "invalid_tool_calls", "content"):
                items = getattr(message, field)
                if isinstance(items, list):
                    retained = [call for call in items if keep(call)]
                    if retained != items:
                        changes[field] = retained
            kwargs = message.additional_kwargs
            raw = kwargs.get("tool_calls")
            if isinstance(raw, list):
                filtered = [call for call in raw if keep(call)]
                if filtered != raw:
                    changes["additional_kwargs"] = {**kwargs, "tool_calls": filtered}
            if changes:
                message = message.model_copy(update=changes)
                if not (message.content or message.tool_calls or message.invalid_tool_calls):
                    continue
        projected.append(message)
    return projected


def project_preference_history(messages, *, hide_past_profile=False):
    """只过滤旧轮的调用与回执。当前循环仍需接收工具结果，原始历史保持不变。"""
    current = max(
        (i for i, message in enumerate(messages) if isinstance(message, HumanMessage)),
        default=0,
    )
    hidden = MEMORY_TOOLS | {"read_patient_habits", "read_patient_memory"}
    if hide_past_profile:
        hidden = hidden | {"get_patient_profile"}
    return _without_tools(messages[:current], hidden) + messages[current:]


def without_health_calls(messages):
    return _without_tools(messages, {HEALTH_TOOL, "read_patient_habits", "read_patient_memory"})
