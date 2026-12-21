"""
创建日期：2026-12-18
文件功能：验证长期偏好（language 含方言、emotion 17 档）驱动音色，且本轮指令优先。
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from meta_agent.agent import role_context as rc
from meta_agent.agent.role_context import (
    _emotion_from_preferences,
    _lang_from_preferences,
    _tone_from_preferences,
    resolve_voice_lang,
)
from meta_agent.contracts import RunRecord
from meta_agent.events.dify import _pack_voice, pack_structured_answer
from meta_agent.memory.schemas import ALLOWED_VALUES, EMOTION_VALUES, Preference


class _Content:
    def __init__(self, key, value):
        self.key = key
        self.value = value


class _Item:
    def __init__(self, key, value):
        self.content = _Content(key, value)


class _Snapshot:
    def __init__(self, pairs):
        self.items = [_Item(k, v) for k, v in pairs]


def test_language_preferences_allow_dialects():
    assert _lang_from_preferences(_Snapshot([("language", "粤语")])) == "粤语"
    assert _lang_from_preferences(_Snapshot([("language", "四川话")])) == "四川话"
    assert _lang_from_preferences(_Snapshot([("language", "en")])) == "en"
    # zh-CN 是默认，回落为空（None/""）由 _pack_voice 走默认普通话。
    assert not _lang_from_preferences(_Snapshot([("language", "zh-CN")]))


def test_emotion_preferences_read_all_17():
    for value in EMOTION_VALUES:
        assert _emotion_from_preferences(_Snapshot([("emotion", value)])) == value
    # 只认合法枚举，非法值不读取。
    assert _emotion_from_preferences(_Snapshot([("emotion", "not_real")])) == ""
    assert _emotion_from_preferences(_Snapshot([("tone", "warm")])) == ""


def test_tone_preferences_still_neutral_warm():
    assert _tone_from_preferences(_Snapshot([("tone", "warm")])) == "warm"
    assert _tone_from_preferences(_Snapshot([("tone", "neutral")])) == "neutral"


def test_snapshot_none_returns_empty():
    assert _lang_from_preferences(None) == ""
    assert _tone_from_preferences(None) == ""
    assert _emotion_from_preferences(None) == ""


def test_preference_schema_accepts_dialects_and_emotions():
    # Pydantic 校验层：方言 language 与 17 档 emotion 均为合法偏好。
    for value in ["zh-CN", "en", "粤语", "四川话"]:
        assert Preference(key="language", value=value).value == value
    for value in EMOTION_VALUES:
        assert Preference(key="emotion", value=value).value == value
    # 非法组合仍被拒绝。
    with pytest.raises(ValueError):
        Preference(key="language", value="happy")
    with pytest.raises(ValueError):
        Preference(key="emotion", value="粤语")
    assert ALLOWED_VALUES["emotion"] == set(EMOTION_VALUES)
    assert len(EMOTION_VALUES) == 17


def test_pack_voice_preference_dialect_drops_emotion():
    # 方言音色不下发情感（语言优先规则不变）。
    assert _pack_voice([], "粤语", "", "happy") == {"VoiceType": 101019}
    assert _pack_voice([], "四川话", "", "sad") == {"VoiceType": 404004}


def test_pack_voice_preference_emotion_on_mandarin():
    # 偏好 emotion 在普通话音色上正常展开。
    assert _pack_voice([], "", "", "happy") == {
        "VoiceType": 101001,
        "EmotionCategory": "happy",
        "EmotionIntensity": 120,
    }


def test_end_to_end_preference_drives_five_keys():
    packed = json.loads(pack_structured_answer("好的", {}, "1.5", "粤语", "", ""))
    assert set(packed) == {"text", "voice", "actions", "artifacts", "timestamp"}
    assert packed["voice"] == {"VoiceType": 101019}  # 方言偏好驱动音色

    packed2 = json.loads(pack_structured_answer("好的", {}, "1.5", "", "", "exciting"))
    assert packed2["voice"] == {
        "VoiceType": 101001,
        "EmotionCategory": "exciting",
        "EmotionIntensity": 120,
    }


def _ctx(query, lang="", tone="", emotion=""):
    record = RunRecord(
        run_id="r",
        request_id="q",
        request_hash="h",
        scope_key="s",
        conversation_id="conv",
        status="succeeded",
    )
    record.metrics["voice_lang"] = lang
    record.metrics["voice_tone"] = tone
    record.metrics["voice_emotion"] = emotion
    return SimpleNamespace(
        query=query, record=record, scope=object(), settings=object(), client=None
    )


def _memory_with(pairs):
    snap = _Snapshot(pairs)
    return SimpleNamespace(
        repository=SimpleNamespace(snapshot=lambda _owner: asyncio.sleep(0, result=snap))
    )


def _resolve(monkeypatch, query, pairs, messages=None):
    monkeypatch.setattr(rc, "memory_enabled", lambda *a, **k: True)
    monkeypatch.setattr(rc, "owner_key", lambda _scope: "owner")
    ctx = _ctx(query)
    asyncio.run(resolve_voice_lang(ctx, _memory_with(pairs), messages))
    m = ctx.record.metrics
    return m["voice_lang"], m["voice_tone"], m["voice_emotion"]


def test_preference_fills_lang_and_emotion_when_no_turn_signal(monkeypatch):
    # 本轮无明确信号：语言/emotion 由长期偏好兜底。
    lang, tone, emotion = _resolve(
        monkeypatch,
        "你好",
        [("language", "粤语"), ("emotion", "happy")],
    )
    assert lang == "粤语"
    assert emotion == "happy"
    assert _pack_voice([], lang, tone, emotion) == {"VoiceType": 101019}  # 方言音色


def test_preference_emotion_on_mandarin_when_no_lang(monkeypatch):
    lang, tone, emotion = _resolve(monkeypatch, "你好", [("emotion", "sad")])
    assert lang == ""
    assert emotion == "sad"
    assert _pack_voice([], lang, tone, emotion)["EmotionCategory"] == "sad"


def test_current_turn_overrides_preference(monkeypatch):
    # 本轮明确语言与情感，覆盖偏好（本轮优先）。
    lang, tone, emotion = _resolve(
        monkeypatch,
        "用英文开心地说",
        [("language", "粤语"), ("emotion", "sad")],
    )
    assert lang == "en"
    assert emotion == "happy"
    assert _pack_voice([], lang, tone, emotion) == {"VoiceType": 101050}  # 英文音色


def test_current_turn_emotion_overrides_preference_emotion(monkeypatch):
    # 本轮只有情感指令：emotion 用本轮，语言仍可来自偏好。
    lang, tone, emotion = _resolve(
        monkeypatch,
        "开心地说",
        [("language", "四川话"), ("emotion", "angry")],
    )
    assert lang == "四川话"
    assert emotion == "happy"  # 本轮覆盖偏好 angry


def test_alias_is_input_only_and_mandarin_cancels_dialect(monkeypatch):
    from langchain_core.messages import HumanMessage

    assert Preference(key="language", value="川话").value == "四川话"
    assert "川话" not in ALLOWED_VALUES["language"]
    assert rc.detect_language("用川话回答") == "四川话"
    assert rc.detect_language("不要用四川话回答") == "zh-CN"
    assert rc.detect_emotion("我恶心又害怕，请用温柔的语气回答") == "peaceful"
    assert rc.detect_language("粤语和四川话有什么区别？") == ""
    history = [HumanMessage("请用粤语回答"), HumanMessage("这次用四川话说")]
    assert _resolve(monkeypatch, "你好", [], history)[0] == "粤语"
    assert _resolve(monkeypatch, "换回普通话", [("language", "粤语")], history)[0] == "zh-CN"
    history.append(HumanMessage("以后用普通话回答"))
    assert _resolve(monkeypatch, "你好", [("language", "粤语")], history)[0] == "zh-CN"
    assert _resolve(monkeypatch, "别用四川话了，用粤语吧", [], history)[0] == "粤语"


@pytest.mark.parametrize(
    "query",
    [
        "我最近恶心",
        "我有点害怕，晚上很紧张",
        "今天很开心",
        "我很生气",
        "发抖是怎么回事",
        "有什么新闻？",
    ],
)
def test_symptoms_and_emotions_are_not_style_requests(query):
    assert rc.detect_emotion(query) == ""
    assert rc.detect_tone(query) == ""


def test_runtime_temporary_voice_override_does_not_persist_and_snapshot_read_once(monkeypatch):
    from unittest.mock import AsyncMock

    from langchain_core.messages import AIMessage

    from meta_agent.memory.schemas import TOOL_NAME
    from tests.helpers.runtime import request, runtime
    from tests.test_patient_memory import SCOPE, activate, memory_results
    from tests.test_single_agent import tool_call

    async def check():
        async with runtime(patient_memory_enabled=True) as (c, _):
            repo = c.patient_memory.repository
            read = AsyncMock(wraps=repo.snapshot)
            monkeypatch.setattr(repo, "snapshot", read)

            def language(value):
                return tool_call(TOOL_NAME, {"content": {"key": "language", "value": value}})

            model = activate(c, [language("粤语"), AIMessage("已记住。")])
            first = await c.application.execute(request("以后用粤语回答", "voice1", scope=SCOPE))
            assert first.record.metrics["voice_lang"] == "粤语"
            assert read.await_count == len(model.seen)
            model = activate(c, [language("四川话"), AIMessage("仅这一轮。")])
            second = await c.application.execute(request("这次用四川话说", "voice2", scope=SCOPE))
            assert second.record.metrics["voice_lang"] == "四川话"
            assert memory_results(model.seen[-1])[0]["status"] == "error"
            model = activate(c, [AIMessage("你好。")])
            third = await c.application.execute(request("你好", "voice3", scope=SCOPE))
            assert third.record.metrics["voice_lang"] == "粤语"
            assert (
                "四川话"
                not in model.seen[0][0]
                .content.split("当前有效偏好：")[-1]
                .split("</patient_response_preferences>")[0]
            )

    asyncio.run(check())
