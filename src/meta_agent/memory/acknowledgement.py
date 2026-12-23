"""
创建日期：2026-12-23
文件功能：核验本轮记忆写入凭证，给出一次简短回执，不复述患者原话。
"""

import json
from uuid import UUID

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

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
_PUNCTUATION = " \r\n\t。！？!?；;."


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
            patient_statement(ctx, parsed)
        return data["code"]
    except (ValueError, TypeError, PreferenceError):
        return None


def _confirmed_save(ctx, history) -> bool:
    """简短回执不能区分多项结果。所有调用都须核验通过，且至少有一项实际写入。"""
    proofs = getattr(ctx, "memory_receipts", {})
    if not proofs or getattr(ctx, "memory_rejections", None):
        return False
    start = next(
        (i for i in range(len(history) - 1, -1, -1) if isinstance(history[i], HumanMessage)),
        None,
    )
    if start is None or history[start].content != ctx.query:
        return False
    calls, verified = {}, set()
    saved = False
    for msg in history[start + 1 :]:
        if isinstance(msg, AIMessage):
            if any(call.get("name") in MEMORY_TOOLS for call in msg.invalid_tool_calls):
                return False
            for call in msg.tool_calls:
                if call["name"] not in MEMORY_TOOLS:
                    continue
                call_id = call.get("id")
                if not call_id or call_id in calls or call_id in verified:
                    return False
                calls[call_id] = call
        if not isinstance(msg, ToolMessage):
            continue
        call = calls.pop(msg.tool_call_id, None)
        if call is None:
            if msg.name in MEMORY_TOOLS:
                return False
            continue
        code = _receipt(ctx, call, msg)
        if code is None:
            return False
        verified.add(msg.tool_call_id)
        saved = saved or code == "saved"
    return saved and not calls and verified == proofs.keys()


_REMEMBER = ("记住", "记下", "记好", "记着", "记牢", "记上")
_PERSIST = ("记录", "保存", "存储", "存入", "写入", "改好", "设置好", "更新好", "更正", "更新")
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
        if after.startswith(("了", "来了", "成功", "完成", "好了", "下来了")) or before.endswith(
            _COMMIT
        ):
            return True
    return False


def _without_write_proof(ctx, *, english=False) -> str:
    """回问被拦下时只说明本轮所查偏好是否可见，不为新写入背书。"""
    read = getattr(ctx, "memory_read", None)
    if (
        read is not None
        and read.memory_only
        and read.category == "preferences"
        and not read.also
        and not ctx.memory_attempts
        and not ctx.memory_rejections
        and not ctx.memory_receipts
    ):
        if ctx.preference_read_hit:
            return "I can see your previous preferences." if english else "您的回复偏好还在。"
        return "I can't confirm that yet." if english else "我现在还无法确认这项偏好。"
    return "Understood." if english else "明白了。"


def verified_answer(ctx, history, answer: str) -> str:
    if (
        not ordinary_patient_scope(ctx.scope)
        or ctx.record.metrics.get("branch", "default") != "default"
    ):
        return answer

    # 单独的占位符可以请求回执。模型自己的保存承诺不能借另一项的成功作背书。
    if _MARKER in answer and not answer.replace(_MARKER, "").strip(_PUNCTUATION):
        return "我记下来了。" if _confirmed_save(ctx, history) else _without_write_proof(ctx)

    # 有其他业务答复时静默处理记忆，只保留正常答复。
    result = []
    start = 0
    for i, ch in enumerate(answer, 1):
        if (
            ch not in "。！？!?\n；;"
            and i != len(answer)
            and not (ch == "." and answer[i].isspace())
        ):
            continue
        sentence = answer[start:i]
        start = i
        if _MARKER in sentence:
            sentence = sentence.replace(_MARKER, "")
            if not sentence.strip(_PUNCTUATION):
                continue
        if not _unverified_promise(sentence):
            result.append(sentence)
    text = "".join(result)
    if text == answer:
        return answer
    return text.strip() or _without_write_proof(ctx, english=answer.isascii())
