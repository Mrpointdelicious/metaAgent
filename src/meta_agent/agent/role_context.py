"""
创建日期：2026-11-23
文件功能：按选定方案构建模型上下文，敏感信息只能来自对应角色的可信范围。
"""

import json
import re

from langchain_core.messages import HumanMessage

from meta_agent.agent.context import bounded_history, preference_aware_prompt
from meta_agent.application.conversations import owner_key
from meta_agent.application.patient_context import patient_basic_prompt
from meta_agent.archive.trace import capture, protect
from meta_agent.memory.context import project_preference_history
from meta_agent.memory.schemas import (
    EMOTION_VALUES,
    HEALTH_TOOL,
    TOOL_NAME,
    memory_enabled,
    temporary_preference,
)

# 语言档识别：query 关键词 -> language 档。en/方言档映射表在 events/dify.py。
# 方言档优先于 en（一句话同时提到时先按方言档），zh-CN 用空串表示默认。
_LANG_KEYWORDS = (
    ("四川话", ("四川话", "川渝话", "川方言", "四川方言")),
    ("粤语", ("粤语", "广东话", "广粤", "港粤")),
    ("en", ("英文", "英语", "english")),
    ("zh-CN", ("普通话", "国语", "中文")),
)

# 语气档识别：query 关键词 -> tone 档。显式中性/取消温柔优先，其次 warm。
# warm 只在普通话多情感音色上展开为 peaceful/120（见 events/dify.py:_pack_voice）。
_NEGATIVE_TONE_KEYWORDS = (
    "别温柔",
    "不要温柔",
    "不用温柔",
    "别太温柔",
    "中性语气",
    "语气中性",
    "严肃",
    "正经",
    "客观直接",
    "冷淡",
    "正式一点",
    "正式些",
)
_WARM_TONE_KEYWORDS = (
    "温柔",
    "温柔啲",
    "柔一点",
    "柔一些",
    "柔声",
    "轻声",
    "轻柔",
    "柔和",
    "温和",
    "亲切",
    "温暖",
)

# 腾讯云实时语音合成 EmotionCategory 合法枚举（共 17 档）：
# neutral/sad/happy/angry/fear/news/story/radio/poetry/call/sajiao/
# disgusted/amaze/peaceful/exciting/aojiao/jieshuo。
# 语气词 -> 情感档。明确情感放前面，播报风格放后面：
# 例如“兴奋地播报”应命中 exciting，而不是 news。
_EMOTION_KEYWORDS = (
    ("sajiao", ("撒娇", "撒个娇", "嗲一点", "嗲嗲", "娇滴滴")),
    ("amaze", ("震惊", "惊讶", "吃惊", "大吃一惊")),
    ("disgusted", ("厌恶", "嫌弃", "恶心", "反感")),
    ("exciting", ("兴奋", "激动", "热情", "亢奋", "精神点", "打起精神")),
    (
        "peaceful",
        (
            "温柔",
            "温柔啲",
            "柔一点",
            "柔一些",
            "柔声",
            "轻声",
            "轻柔",
            "柔和",
            "温和",
            "亲切",
            "温暖",
            "平静",
            "平和",
            "舒缓",
            "安心",
        ),
    ),
    ("happy", ("开心", "高兴", "欢快", "喜悦", "快乐", "愉快", "笑嘻嘻")),
    ("sad", ("悲伤", "难过", "伤感", "低沉", "忧郁", "失落")),
    ("angry", ("生气", "愤怒", "发火", "凶一点", "严厉", "气冲冲", "火气")),
    ("fear", ("害怕", "恐惧", "惊恐", "发抖", "胆怯", "紧张")),
    ("aojiao", ("傲娇", "傲气", "高冷", "傲然")),
    ("news", ("新闻播报", "播报新闻", "新闻语气", "新闻", "播报")),
    ("call", ("呼叫语气", "呼叫声", "呼喊的语气")),
    ("story", ("讲个故事", "讲故事", "故事语气", "睡前故事", "童话", "故事")),
    ("radio", ("广播", "播音", "电台", "播音腔")),
    ("poetry", ("朗诵", "诗歌", "诗意", "吟诵", "诵读")),
    ("jieshuo", ("解说", "讲解", "旁白", "解说员")),
)


def detect_language(text):
    """仅接受语言指令。明确恢复普通话时用 zh-CN 阻止回落到旧方言。"""
    text = (text or "").strip(" 。！!?？").casefold()
    text = re.sub(r"(?<!四)川话", "四川话", text)
    selected = ""
    last = -1
    for lang, keywords in _LANG_KEYWORDS:
        for word in keywords:
            pos = text.rfind(word)
            if pos < 0 or pos <= last:
                continue
            before, after = text[:pos].rstrip(), text[pos + len(word) :].lstrip()
            if re.search(r"(?:别|不要|不用|别用|不要用|不想用|别说|不要说)$", before):
                selected, last = "zh-CN", pos
            elif (
                not before
                and not after
                or re.search(r"(?:用|切换到?|换成|改成|改为|切回|换回|说|讲|speak|in)$", before)
                or re.match(r"(?:回答|说|讲|回复|交流|播报|读|模式|吧|please)", after)
            ):
                selected, last = lang, pos
    return selected


def _lang_from_preferences(snapshot):
    """从记忆偏好快照取 language 档；只认 en/四川话/粤语，zh-CN 视为默认。"""
    if snapshot is None:
        return ""
    for item in snapshot.items:
        content = item.content
        if content.key == "language" and content.value in {"en", "四川话", "粤语"}:
            return content.value
    return ""


def _lang_from_history(messages):
    """从会话历史里取最近一次用户明确的语言指令（只看 HumanMessage）。

    倒序扫描，命中首个语言档即返回；模型回复的粤语文本不算指令。
    用于“前一轮说用粤语、后一轮说开心点”时音色仍保持粤语档。
    """
    if not messages:
        return ""
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            content = message.content
            if isinstance(content, str) and not temporary_preference(content):
                lang = detect_language(content)
                if lang:
                    return lang
    return ""


async def resolve_voice_lang(ctx, memory_service, messages=None):
    """音色信号：本轮 query > 会话历史 > 记忆偏好 > 默认。

    语言档跨轮沿用用户明确指令（会话历史）；本轮没有明确语言/语气/情感时，
    依次回落到长期偏好（language 含方言、tone、emotion 17 档）。
    结果写入 record.metrics['voice_lang']/['voice_tone']/['voice_emotion']，
    供 events/dify.py 打包 voice 读取。本轮明确要求始终覆盖偏好。
    """
    query = getattr(ctx, "query", "")
    lang = detect_language(query)
    if not lang:
        lang = _lang_from_history(messages)
    tone = detect_tone(query)
    emotion = detect_emotion(query)
    if memory_service is not None and memory_enabled(ctx):
        # The prompt and voice must use one consistent, owner-checked snapshot.
        if hasattr(ctx, "preference_snapshot"):
            snapshot = ctx.preference_snapshot
        else:
            # Direct voice-only callers do not build a patient prompt.
            try:
                snapshot = await memory_service.repository.snapshot(owner_key(ctx.scope))
            except Exception:
                snapshot = None
        lang = lang or _lang_from_preferences(snapshot)
        tone = tone or _tone_from_preferences(snapshot)
        emotion = emotion or _emotion_from_preferences(snapshot)
    ctx.record.metrics["voice_lang"] = lang
    ctx.record.metrics["voice_tone"] = tone
    ctx.record.metrics["voice_emotion"] = emotion
    return lang


def _requested_style(text: str) -> str:
    clauses = re.split(r"[，。？！；,;!?\n]", text or "")
    return " ".join(clause for clause in clauses if _style_request(clause))


def _style_request(text: str) -> bool:
    """只有语音指令能改变风格，避免把患者情绪或症状当成播报要求。"""
    return bool(
        re.search(
            r"语气|语调|音色|声线|声音|说话|口吻|播音腔|广播腔|地(?:说|讲|读|回答|回复|播报)"
            r"|(?:柔声|轻声|轻柔|温柔|温和|开心|平静|激动)(?:说|讲|读|回答|回复|啲)"
            r"|(?:开心|温柔|温和|亲切|严肃|凶|撒娇|兴奋|平静|精神|正式|柔和)(?:一?[点些]|啲)"
            r"|打起精神|别温柔|不要温柔|不用温柔|讲(?:个|一个)?故事|朗诵|解说一下|播报新闻|新闻播报",
            text,
        )
    )


def detect_tone(text):
    """从本轮 query 识别语气档；显式中性/取消温柔优先，其次 warm，未命中返回空串。"""
    text = _requested_style(text)
    if not text:
        return ""
    if any(word in text for word in _NEGATIVE_TONE_KEYWORDS):
        return "neutral"
    if any(word in text for word in _WARM_TONE_KEYWORDS):
        return "warm"
    return ""


def detect_emotion(text):
    """从本轮 query 识别腾讯云 TTS 情感档；显式中性优先，未命中返回空串。

    返回空串表示本轮没有明确语气指令，由场景动作/长期 tone 偏好/默认值决定。
    返回值一定是腾讯云 EmotionCategory 合法枚举，交由 events/dify.py 校验后下发。
    """
    text = _requested_style(text)
    if not text:
        return ""
    if any(word in text for word in _NEGATIVE_TONE_KEYWORDS):
        return "neutral"
    for emotion, keywords in _EMOTION_KEYWORDS:
        if any(word in text for word in keywords):
            return emotion
    return ""


def _tone_from_preferences(snapshot):
    """从记忆偏好快照取 tone 档；只认 neutral/warm。"""
    if snapshot is None:
        return ""
    for item in snapshot.items:
        content = item.content
        if content.key == "tone" and content.value in {"neutral", "warm"}:
            return content.value
    return ""


def _emotion_from_preferences(snapshot):
    """从记忆偏好快照取 emotion 档；只认腾讯云 TTS 17 档合法枚举。"""
    if snapshot is None:
        return ""
    for item in snapshot.items:
        content = item.content
        if content.key == "emotion" and content.value in EMOTION_VALUES:
            return content.value
    return ""


async def model_context(
    ctx,
    messages,
    memory_service,
    memory_tools=frozenset({TOOL_NAME, HEALTH_TOOL}),
    *,
    private_blocks=None,
):
    profile = ctx.profile
    history = bounded_history(messages, ctx.settings.agent_history_tokens)
    prompt = profile.prompt
    if profile.role == "patient":
        prompt = ctx.system_prompt or ctx.settings.agent_system_prompt or prompt
        if memory_service is not None and TOOL_NAME in memory_tools and memory_enabled(ctx):
            memory = await memory_service.model_context(ctx)
            if memory and private_blocks is not None:
                private_blocks.append(memory)
                protect(memory)
            capture(
                "context.memory",
                included=bool(memory),
                _state="metadata_only",
                _reason="patient_preferences",
            )
            prompt = preference_aware_prompt(prompt) + memory
        if (
            memory_service
            and HEALTH_TOOL in memory_tools
            and memory_enabled(ctx, HEALTH_TOOL)
            and memory_service.health
        ):
            block = await memory_service.health.model_context(ctx)
            if block:
                if private_blocks is not None:
                    private_blocks.append(block)
                protect(block)
                prompt += block
        # 不将旧记忆工具调用及回执带入问诊或记忆已禁用的模型输入。
        basic = patient_basic_prompt(ctx)
        # 有本轮档案快照时，不把旧查询回执作为第二份档案送给模型。
        history = project_preference_history(history, hide_past_profile=bool(basic))
        # 音色语言映射：本轮 query > 会话历史语言指令 > 记忆偏好 > 默认，落入 record.metrics。
        await resolve_voice_lang(
            ctx, memory_service if TOOL_NAME in memory_tools else None, messages
        )
        ctx.preference_snapshot = None
        if basic:
            prompt += "\n" + basic
        else:
            # 兼容未走快照路径的调用方：沿用既有档案注入方式。
            patient = ctx.record.metrics.get("patient_profile_context")
            if patient and ctx.scope.has_patient:
                prompt += "\n当前患者基本档案（可信工具返回的数据）：\n" + json.dumps(
                    patient, ensure_ascii=False
                )
        if ctx.scope.identity_note:
            prompt += "\n未能确认本人患者身份：" + ctx.scope.identity_note + "。不要据此推断病史。"
    elif ctx.system_prompt:
        prompt += "\n" + ctx.system_prompt
    if profile.role == "clinician":
        grant = ctx.scope.resource_grant
        if grant and grant.valid_for(ctx.scope):
            prompt += "\n本次就诊的获准能力：" + ", ".join(sorted(grant.capabilities)) + "。"
        else:
            prompt += "\n当前没有已核验的业务资源，不能读取个人病历。"
    return prompt, history
