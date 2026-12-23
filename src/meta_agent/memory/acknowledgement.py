"""
创建日期：2026-12-23
文件功能：按本轮工具调用与服务端写入凭证逐项生成患者可见的记忆回执。
"""

import json
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.adapters.text import model_text
from meta_agent.contracts import fingerprint
from meta_agent.memory.health import HealthArgs, patient_statement
from meta_agent.memory.schemas import (
    HEALTH_TOOL,
    MEMORY_TOOLS,
    MemoryArgs,
    PreferenceError,
    ordinary_patient_scope,
)

_MARKER = "[[memory_result]]"
_STYLE = {
    "zh-CN": "中文",
    "en": "英语",
    "short": "简短回答",
    "standard": "标准篇幅",
    "detailed": "详细回答",
    "paragraphs": "分段回答",
    "bullets": "分点回答",
    "steps": "分步骤回答",
    "neutral": "中性语气",
    "warm": "温和语气",
}


def _receipt(ctx, call, message):
    """模型文本及历史中格式正确的工具消息均不能单独证明本轮写入。"""
    name, args = call["name"], call["args"]
    proof = getattr(ctx, "memory_receipts", {}).get(call["id"])
    if (
        name != message.name
        or message.status != "success"
        or proof != (name, fingerprint(args), message.content)
    ):
        return None
    try:
        data = json.loads(message.content)
        if (
            not isinstance(data, dict)
            or data.get("status") != "success"
            or data.get("code") not in ("saved", "unchanged")
        ):
            return None
        memory_id = UUID(str(data.get("memory_id")))
        parsed = (HealthArgs if name == HEALTH_TOOL else MemoryArgs).model_validate(args)
        if parsed.id is not None and parsed.id != memory_id:
            return None
        if name == HEALTH_TOOL:
            version = data.get("version")
            if type(version) is not int or version <= 0:
                return None
            # 只使用经过本轮来源校验的原话，不能采用模型在最终回答中归纳的内容。
            statement = model_text(patient_statement(ctx, parsed).statement)
            label = f"您的自述“{statement.rstrip('。！!；;.')}”"
        else:
            value = parsed.content.value
            label = f"回复偏好“{_STYLE.get(value, value)}”"
        return (name, memory_id), data["code"], label
    except (ValueError, TypeError, PreferenceError):
        return None


def _current_receipts(ctx, history):
    start = next(
        (i for i in range(len(history) - 1, -1, -1) if isinstance(history[i], HumanMessage)),
        None,
    )
    if start is None or history[start].content != ctx.query:
        return {}
    calls, items = {}, {}
    for msg in history[start + 1 :]:
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls:
                if call.get("id") and call["name"] in MEMORY_TOOLS:
                    calls[call["id"]] = call
        if not isinstance(msg, ToolMessage):
            continue
        call = calls.pop(msg.tool_call_id, None)
        if call and (receipt := _receipt(ctx, call, msg)):
            memory_id, code, label = receipt
            # 同一条记录随后更正时只展示最后一次写入，重复命中不掩盖本轮成功。
            if code == "saved" or memory_id not in items:
                items[memory_id] = (code, label)
    return items


def _render(ctx, history, sentence):
    items = _current_receipts(ctx, history)
    if not items:
        if _MARKER not in sentence and sentence.isascii():
            return "I can use that in this conversation."
        return "这条信息我会在当前对话中参考，尚未确认长期保存。"
    return "\n".join(
        f"{label}已有记录，本次没有更改。" if code == "unchanged" else f"已记录{label}。"
        for code, label in items.values()
    )


_REMEMBER = ("记住", "记下", "记好", "记着", "记牢", "记上")
_PERSIST = ("记录", "保存", "存入", "写入", "改好", "设置好", "更新好", "更正", "更新")
_NEGATED = ("没", "没有", "未", "未能", "没能", "不", "不会", "不能", "无法", "请", "请您")
_OTHER_OBJECTS = ("报告", "附件", "文件", "表格", "病历", "预约", "订单", "图片")
_COMMIT = ("已", "已经", "成功", "我会", "我将", "我来", "帮您", "帮你", "为您", "给您", "替您")


def _unverified_promise(sentence):
    """兼容模型未遵守占位符协议时的直接保存承诺。不参与记忆准入或主题判断。"""
    text = sentence.replace("**", "").casefold().strip()
    if text.startswith(("i've saved", "i have saved", "i'll remember", "i will remember")):
        return True
    for verb in _REMEMBER + _PERSIST:
        before, found, after = text.partition(verb)
        if not found or before.rstrip().endswith(_NEGATED):
            continue
        if verb in _PERSIST and any(word in text for word in _OTHER_OBJECTS):
            continue
        if verb in _REMEMBER and ("我会" in before or "已经" in before):
            return True
        if after.startswith(("了", "成功", "完成", "好了", "下来了")) or before.endswith(_COMMIT):
            return True
    return False


def verified_answer(ctx, history, answer: str) -> str:
    if (
        not ordinary_patient_scope(ctx.scope)
        or ctx.record.metrics.get("branch", "default") != "default"
    ):
        return answer

    # 回执和业务答复各占一句。模型重复给出占位符或承诺时只展开一次。
    result = []
    start = 0
    replaced = False
    for i, ch in enumerate(answer, 1):
        if (
            ch not in "。！？!?\n；;"
            and i != len(answer)
            and not (ch == "." and answer[i].isspace())
        ):
            continue
        sentence = answer[start:i]
        start = i
        if _MARKER not in sentence and not _unverified_promise(sentence):
            result.append(sentence)
            continue
        if not replaced:
            result.append(_render(ctx, history, sentence))
            if ch == "\n":
                result.append(ch)
            replaced = True
    return "".join(result)
