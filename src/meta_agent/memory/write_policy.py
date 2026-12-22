"""
创建日期：2026-12-22
文件功能：本轮长期记忆写入意图。只使用用户原话，不改变读取、鉴权或会话保留策略。
"""

import re
from typing import Literal, NamedTuple

from meta_agent.memory.health import (
    declined_memory,
    health_write_rejection,
    normalize_for_check,
    unsafe_source,
)
from meta_agent.memory.schemas import HEALTH_TOOL, Preference, temporary_preference


class WriteDecision(NamedTuple):
    mode: Literal["allow", "read_only", "temporary", "deny"]
    code: str

    @property
    def allowed(self) -> bool:
        return self.mode == "allow"


_ALLOW = WriteDecision("allow", "memory_write_allowed")
_READ = WriteDecision("read_only", "memory_read_only")
_TEMP = WriteDecision("temporary", "memory_temporary")
_DELETE = WriteDecision("deny", "memory_delete_unsupported")

# 先判定删除，再看长期要求，防止“清空后改用英语”被部分执行。
_DELETE_VERB = r"(?:删除|删掉|清空|清除|移除|抹掉|忘掉|忘记|忘了|重置|取消|撤销)"
_MEMORY = (
    r"(?:偏好|设置|记忆|记录|习惯|排版|格式|语气|语言|音色|要求|保存的|记住的|之前的|先前的|原来的)"
)
_DELETE_REQUEST = re.compile(
    rf"{_DELETE_VERB}[^。!?;\n]{{0,32}}{_MEMORY}|{_MEMORY}[^。!?;\n]{{0,32}}{_DELETE_VERB}"
    r"|(?:恢复|还原|重置)(?:成|为|到)?默认|清空全部|全部清空|忘掉一切|清空所有|清空之前"
    r"|\b(?:delete|remove|erase|forget|reset|clear)\b.{0,48}\b"
    r"(?:preferences?|settings?|memories|memory|everything|habits?)\b"
)
_UNCERTAIN = re.compile(
    r"不确定|不太确定|猜测|也许|好像|可能|似乎|不清楚|怀疑|\b(?:maybe|unsure)\b"
)
_QUESTION = re.compile(
    r"\?|(?:吗|呢)[。! ]*$|是不是|有没有|什么|哪些|多长时间|多久|多少|记得我|查询|查看|怎么|如何"
    r"|\b(?:what|which|when|how|do you remember)\b"
)
_LONG_TERM = re.compile(
    r"以后|今后|往后|从(?:现在|今天|这次|本次|这轮|本轮)(?:开始|起)|长期|一直|每次|默认|"
    r"记住|记下|保存|偏好|我喜欢|我希望|我习惯|都(?:请|用|按|说|讲)|"
    r"\b(?:always|from now on|remember|prefer|by default|in future)\b"
)
# 校验偏好对应的字段和目标，防止一次语言要求被转成合法的排版更新。
# 音色和语气沿用已有枚举及语音解析，额外要求用户在本轮明确指示说话风格。
_VOICE = re.compile(
    r"语气|语调|音色|口吻|播报|朗诵|广播腔|解说|讲个?故事|地(?:讲|说|回答|回复)|"
    r"(?:开心|高兴|温柔|温和|平静|激动|轻柔|严肃|撒娇|兴奋|亲切|中性|傲娇)"
    r"(?:一?[点些]|啲|讲|说|回答|回复|的声音)|\b(?:voice|tone)\b"
)
_NEGATED = re.compile(
    r"(?:不要|不用|别|不再|不想|不喜欢)(?:再)?(?:使用|用|说|讲|按|写|采用)?(?:这么|那么|太)?\s*$"
    r"|\b(?:not|never|don't|do not)(?: use| speak| in)?\s*$"
)
_TARGETS = {
    "language": {
        "en": r"英文|英语|\benglish\b",
        "zh-CN": r"中文|普通话|国语|\b(?:chinese|mandarin)\b",
        "粤语": r"粤语|广东话|广粤|港粤|\bcantonese\b",
        "四川话": r"四川话|川渝话|川方言|四川方言|\bsichuanese\b",
    },
    "answer_length": {
        "short": (
            r"简短|简洁|简明|精简|简略|简要|简单|少说|短[一点些]|长话短说"
            r"|\b(?:short|brief|concise)\b"
        ),
        "standard": r"标准|适中|正常|中等|\bstandard\b",
        "detailed": r"详细|具体|详尽|展开|多说|\b(?:detailed|detail)\b",
    },
    "answer_format": {
        "bullets": r"分点|列点|要点|列表|条目|逐条|分条|\bbullets?\b",
        "paragraphs": r"分段|段落|整段|一段|自然段|\bparagraphs?\b",
        "steps": r"步骤|分步|一步一步|按顺序|\bsteps?\b",
    },
}


def _style_requested(text: str, target: Preference | None) -> bool:
    if target is None or target.key in ("tone", "emotion"):
        if _VOICE.search(text):
            return True
        if target is not None:
            return False
    for key, values in _TARGETS.items():
        if target and target.key != key:
            continue
        for value, pattern in values.items():
            if target and target.value != value:
                continue
            for match in re.finditer(pattern, text):
                if not _NEGATED.search(text[max(0, match.start() - 24) : match.start()]):
                    return True
    return False


def write_decision(query: str, tool: str, target: Preference | None = None) -> WriteDecision:
    text = normalize_for_check(query).strip()
    # “不要忘记以后用粤语”是肯定要求，不能吞掉同一轮其他明确拒存条件。
    if tool != HEALTH_TOOL:
        text = re.sub(r"(?:不要|别)忘(?:记|了)", "记住", text)
    if _DELETE_REQUEST.search(text):
        return _DELETE
    if (
        tool != HEALTH_TOOL
        and temporary_preference(text)
        and not re.search(r"不要(?:保存|记住)|不(?:用|必)记住", text)
    ):
        return _TEMP
    if declined_memory(text):
        return WriteDecision("deny", "patient_declined_memory")
    if _UNCERTAIN.search(text):
        return WriteDecision("deny", "memory_uncertain")
    if tool == HEALTH_TOOL:
        reason = health_write_rejection(text)
        if reason:
            return _READ if reason == _READ.code else WriteDecision("deny", reason)
        return _ALLOW
    if unsafe_source(text):
        return WriteDecision("deny", "preference_statement_required")
    text = re.sub(r"(?<!四)川话", "四川话", text)
    for sentence in re.split(r"[。!;\n]", text):
        if not _LONG_TERM.search(sentence):
            continue
        # 允许“以后详细回答，再查询病史”，不从对原有设置的提问中提取新偏好。
        if question := _QUESTION.search(sentence):
            sentence = sentence[: question.start()].rpartition(",")[0]
            if not _LONG_TERM.search(sentence):
                continue
        if _style_requested(sentence, target):
            return _ALLOW
    return WriteDecision("deny", "preference_statement_required") if target else _READ
