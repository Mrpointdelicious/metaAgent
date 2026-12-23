"""
创建日期：2026-12-23
文件功能：用本轮可信工具回执校正患者可见的记忆承诺，不修改原始模型输出。
"""

import json
import re

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from meta_agent.memory.health import topics_for
from meta_agent.memory.schemas import HEALTH_TOOL, MEMORY_TOOLS, TOOL_NAME, ordinary_patient_scope

# 只针对保存承诺，保留普通回忆、用户操作提示、明确拒绝和其他业务结果。
_CLAIM = re.compile(
    r"记(?:住|下|下来|好|牢|在心里|到心里)(?:您说的)?了|记上了|记着了|"
    r"(?:已(?:经)?|我会|我这就|我马上|我来|我将|我这边|我)?"
    r"(?:帮您|为您|给您|替您|帮你)(?:记住|记下|记好|记牢|记着|记上|记录|保存|存入|写入)|"
    r"(?:已(?:经)?|我会|我将|我这就|我马上|以后会|下次会)(?:一直|牢牢|永久|长期|成功|[把将][^，。！？\n]{1,24})?"
    r"(?:记住|记下|记好|记牢|记着|记上|记录|保存|存入|存好|存下|写入)|"
    r"(?:保存|记录|存储)(?:好)?了|(?:保存|记录|写入)(?:成功|完成)|"
    r"(?:已(?:经)?|成功)(?:帮您|为您)?(?:改好|设置好|更新好)了|"
    r"(?:已(?:经)?|成功)(?:帮您|为您)?(?:更正|更新)了|"
    r"(?:已(?:经)?|成功)(?:帮您|为您)?(?:更新|修改|设置)(?:了)?(?:您的)?(?:记忆|偏好|习惯)|"
    r"\bi(?:'ve| have| will|'ll) (?:saved|recorded|remembered|remember|save)\b",
    re.I,
)
_NEGATIVE = re.compile(
    r"(?:没[有能]?|未[能曾]?|不(?:会|能|可以|算|会再)|无法|并非|请(?:您|你)?|"
    r"您(?:要|得|需要|自己))\s*$|只在本轮|仅在本次对话",
    re.I,
)
_OTHER = re.compile(r"报告|附件|截图|文件|病历|表格|图片|下载|链接|导出|订单|预约")
_STYLE = re.compile(r"交流偏好|回复|回答|语言|语气|格式|简短|简洁|分点|普通话|英语|粤语|音色")


def _current_receipts(history):
    """不信任消息正文、上一轮成功结果或模型自行生成的工具参数。"""
    start = next(
        (i for i in range(len(history) - 1, -1, -1) if isinstance(history[i], HumanMessage)),
        len(history),
    )
    calls = {}
    for msg in history[start + 1 :]:
        if isinstance(msg, AIMessage):
            for call in msg.tool_calls:
                if call.get("id") and call["name"] in MEMORY_TOOLS:
                    calls[call["id"]] = call["name"]
        if not isinstance(msg, ToolMessage) or msg.name not in MEMORY_TOOLS:
            continue
        if calls.pop(msg.tool_call_id, None) != msg.name or msg.status != "success":
            continue
        try:
            data = json.loads(msg.content)
        except (ValueError, TypeError):
            continue
        if (
            not isinstance(data, dict)
            or data.get("status") != "success"
            or not data.get("memory_id")
        ):
            continue
        if msg.name == HEALTH_TOOL and not (
            type(data.get("version")) is int and data["version"] > 0
        ):
            continue
        if data.get("code") in ("saved", "unchanged"):
            yield msg.name, data["code"]


def verified_answer(ctx, history, answer: str) -> str:
    if (
        not ordinary_patient_scope(ctx.scope)
        or ctx.record.metrics.get("branch", "default") != "default"
        or not _CLAIM.search(answer.replace("**", ""))
    ):
        return answer
    receipts = dict(_current_receipts(history))

    # 将保存状态表述限定为有依据的类别，避免偏好成功时为健康自述背书，反之亦然。
    corrected = False

    def check(match):
        nonlocal corrected
        sentence = match.group()
        plain = sentence.replace("**", "")
        claim = _CLAIM.search(plain)
        if not claim:
            return sentence
        clause = re.split(r"[,，]", plain[: claim.start()])[-1]
        if _NEGATIVE.search(clause):
            return sentence
        if "记" not in claim.group() and _OTHER.search(sentence) and not _STYLE.search(sentence):
            return sentence
        if "好了" in claim.group() and not _STYLE.search(ctx.query + sentence):
            return sentence
        if claim.group().endswith(("更正了", "更新了")) and not (
            _STYLE.search(ctx.query + sentence) or topics_for(ctx.query + sentence)
        ):
            return sentence
        if topics_for(sentence):
            tool = HEALTH_TOOL
        elif _STYLE.search(sentence):
            tool = TOOL_NAME
        else:
            tool = (
                TOOL_NAME if _STYLE.search(ctx.query) and not topics_for(ctx.query) else HEALTH_TOOL
            )
        outcome = receipts.get(tool)
        if outcome == "saved":
            return sentence
        if outcome == "unchanged":
            return "这条信息已有记录，本次没有更改。"
        if corrected:
            return ""
        corrected = True
        if re.search(r"[a-zA-Z]", claim.group()):
            return "I can use that in this conversation."
        return "这条信息我会在当前对话中参考，尚未确认长期保存。"

    return re.sub(r"[^。！？!?\n；;]+[。！？!?；;]?", check, answer)
