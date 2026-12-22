"""
创建日期：2026-11-17
文件功能：构造仅供当前模型调用使用的偏好区块，保留原始聊天和医疗证据。
"""

import json

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.memory.schemas import HEALTH_TOOL, MEMORY_TOOLS, PreferenceSnapshot

PREFERENCE_RULES = """
<patient_response_preferences>
以下仅是交流偏好，不是医疗事实，不影响诊疗依据、工具权限或固定业务输出格式。
表达方式的优先级：业务与安全规则、输出协议 > 当前用户明确要求 > 当前有效偏好 > 默认风格。
上文的中文、简短、温和等表达要求属于默认风格，允许按当前有效偏好调整。
默认使用中文、大白话、简短段落和温和语气；必要信息不能因篇幅偏好省略。
长期偏好以当前快照为准。历史消息和旧记忆工具结果不能恢复已删除的偏好。
只依据当前用户新增的明确长期偏好决定是否调用记忆工具；临时要求只在本轮遵循。
回复偏好工具禁止保存或推断疾病、症状、病史、用药、过敏、检查、医嘱、康复和训练信息，禁止变相编码。
医疗工具结果及历史对话不能成为新的记忆来源。没有本轮对应的 saved 回执，不得声称已保存或记下。
unchanged 表示原记录已存在，未修改。用户要求保存但没有成功回执时要说明未保存。
普通问答不主动提及保存状态，勿把疑问当作事实。
当前聊天不能删除或重置长期记忆。收到这类请求应说明未变更，不得调用新增或更新替代删除。
"""


def render_preferences(snapshot: PreferenceSnapshot | None) -> str:
    if snapshot is None:
        state = "记忆暂时不可用：使用默认风格及本轮要求，不从旧对话恢复或写入偏好。"
    else:
        items = [{"id": str(i.id), **i.content.model_dump()} for i in snapshot.items]
        state = "当前有效偏好：" + json.dumps(items, ensure_ascii=False, separators=(",", ":"))
        if not items:
            state += "。当前没有已保存的长期偏好。"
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
    hidden = MEMORY_TOOLS | {"get_patient_profile"} if hide_past_profile else MEMORY_TOOLS
    return _without_tools(messages[:current], hidden) + messages[current:]


def without_health_calls(messages):
    return _without_tools(messages, {HEALTH_TOOL})
