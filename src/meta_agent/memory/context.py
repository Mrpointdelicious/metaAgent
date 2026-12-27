"""
创建日期：2026-11-17
文件功能：构造仅供当前模型调用使用的偏好区块，保留原始聊天和医疗证据。
"""

import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.memory.schemas import HEALTH_TOOL, MEMORY_TOOLS, Preference, PreferenceSnapshot
from meta_agent.prompts.registry import load_template

PREFERENCE_RULES = "\n" + load_template("memory_preference_context").text


# 日常只传达表达方式。音色情感交给 _set_voice，不把播报参数变成谈话内容。
_STYLE = {
    "language": {
        "zh-CN": "使用普通话",
        "en": "使用英文",
        "粤语": "使用粤语",
        "川话": "使用四川话",
        "四川话": "使用四川话",
    },
    "answer_length": {"short": "回答简短些", "standard": "篇幅适中", "detailed": "解释详细些"},
    "answer_format": {"paragraphs": "分段表达", "bullets": "分点表达", "steps": "分步骤表达"},
    "tone": {"neutral": "语气客观中性", "warm": "语气温和"},
}


def render_response_style(snapshot: PreferenceSnapshot) -> str:
    """只返回当前有效的文字表达偏好，供对话和报告解读共用。"""
    style = [
        _STYLE[item.content.key][item.content.value]
        for item in snapshot.items
        if item.content.key in _STYLE
    ]
    return f"<response_style>{'，'.join(style)}。</response_style>" if style else ""


def render_preferences(
    snapshot: PreferenceSnapshot | None, recalled: tuple[Preference, ...] = ()
) -> str:
    if snapshot is None:
        state = "记忆暂时不可用。按本轮要求和默认风格交流，不主动提及。"
    else:
        state = render_response_style(snapshot)
        if recalled:
            data = json.dumps(
                [pref.model_dump() for pref in recalled], ensure_ascii=False, separators=(",", ":")
            )
            state += f"\n<recalled_preferences>{data}</recalled_preferences>"
    return PREFERENCE_RULES + "\n" + state + "\n</patient_response_preferences>"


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


def project_preference_history(messages, *, hide_past_profile=False, completed=False):
    """只过滤旧轮的调用与回执。当前循环仍需接收工具结果，原始历史保持不变。"""
    current = max(
        (i for i, message in enumerate(messages) if isinstance(message, HumanMessage)),
        default=0,
    )
    hidden = MEMORY_TOOLS | {"read_patient_habits", "read_patient_memory"}
    if hide_past_profile:
        hidden = hidden | {"get_patient_profile"}
    if completed:
        return _without_tools(messages, hidden)
    return _without_tools(messages[:current], hidden) + messages[current:]


def project_read_summary(messages, summary):
    """模型看到本次实际装载结果。原始回执及持久化消息不存放私有正文。"""
    for i in range(len(messages) - 1, -1, -1):
        message = messages[i]
        if isinstance(message, HumanMessage):
            break
        if isinstance(message, ToolMessage) and message.name == "read_patient_memory":
            try:
                receipt = json.loads(message.content)
            except (ValueError, TypeError):
                break
            if not isinstance(receipt, dict) or receipt.get("status") != "succeeded":
                break
            content = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
            return [
                *messages[:i],
                message.model_copy(update={"content": content}),
                *messages[i + 1 :],
            ]
    return messages


def without_health_calls(messages):
    return _without_tools(messages, {HEALTH_TOOL, "read_patient_habits", "read_patient_memory"})
