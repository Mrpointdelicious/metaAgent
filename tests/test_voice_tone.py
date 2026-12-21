"""
创建日期：2026-12-18
文件功能：验证语气词 -> tone 档 -> 普通话多情感音色的 EmotionCategory/Intensity 展开。
"""

import json

from langchain_core.messages import AIMessage, HumanMessage

from meta_agent.agent.role_context import (
    _lang_from_history, detect_emotion, detect_language, detect_tone,
)
from meta_agent.contracts import OutboundEvent, RunRecord
from meta_agent.events.dify import DifyEventAdapter, _pack_voice, pack_structured_answer


def test_detect_tone_warm_keywords():
    for query in [
        "说话温柔点",
        "温柔啲同我讲",
        "请温和一些",
        "柔声读出来",
        "亲切一点介绍",
    ]:
        assert detect_tone(query) == "warm", query


def test_detect_tone_negative_keywords_win():
    # "别温柔" 含 "温柔"，显式中性/取消必须优先。
    for query in ["别温柔，直接点", "不要温柔", "严肃一点", "客观直接地说", "正式些"]:
        assert detect_tone(query) == "neutral", query
    assert detect_tone("别温柔，但语气亲切些") == "neutral"


def test_detect_tone_empty_when_no_signal():
    assert detect_tone("") == ""
    assert detect_tone("介绍一下上海康复中心") == ""


def test_pack_voice_warm_no_actions_uses_peaceful_120():
    assert _pack_voice([], "", "warm") == {
        "VoiceType": 101001,
        "EmotionCategory": "peaceful",
        "EmotionIntensity": 120,
    }


def test_pack_voice_warm_with_actions_still_call():
    assert _pack_voice([{"action_id": "a1"}], "", "warm") == {
        "VoiceType": 101001,
        "EmotionCategory": "call",
        "EmotionIntensity": 100,
    }


def test_pack_voice_neutral_and_default():
    assert _pack_voice([], "", "neutral") == {
        "VoiceType": 101001,
        "EmotionCategory": "neutral",
        "EmotionIntensity": 100,
    }
    assert _pack_voice([], "", "")["EmotionCategory"] == "neutral"


def test_pack_voice_dialect_and_en_never_emit_emotion():
    # warm 也不能让方言/英文音色下发情感参数。
    assert _pack_voice([], "粤语", "warm") == {"VoiceType": 101019}
    assert _pack_voice([], "川话", "warm") == {"VoiceType": 404004}
    assert _pack_voice([], "en", "warm") == {"VoiceType": 101050}


def test_language_detection_still_independent():
    assert detect_language("用粤语温柔地说") == "粤语"
    assert detect_language("温柔地说") == ""
    assert detect_tone("用粤语温柔地说") == "warm"


def test_pack_structured_answer_five_keys_with_warm_voice():
    packed = json.loads(
        pack_structured_answer("好的，温柔地回答", {}, "819.99", "", "warm")
    )
    assert set(packed) == {"text", "voice", "actions", "artifacts", "timestamp"}
    assert packed["voice"] == {
        "VoiceType": 101001,
        "EmotionCategory": "peaceful",
        "EmotionIntensity": 120,
    }
    assert packed["timestamp"] == "819.99"


def _run_record(*, lang="", tone="", emotion=""):
    record = RunRecord(
        run_id="run_voice",
        request_id="request",
        request_hash="hash",
        scope_key="scope",
        conversation_id="conversation",
        status="succeeded",
    )
    record.metrics["voice_lang"] = lang
    record.metrics["voice_tone"] = tone
    record.metrics["voice_emotion"] = emotion
    record.events.append(
        OutboundEvent(
            event_id="answer",
            request_id=record.request_id,
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            seq=1,
            type="answer_part",
            payload={"text": "好的，温柔地回答", "revision": 1, "replaces": None},
        )
    )
    return record


def test_adapter_message_warm_tone_end_to_end():
    # 普通问答走 structured=True 才打五键 JSON；诊室业务事件 structured=False 不动。
    message = DifyEventAdapter(structured=True).message(_run_record(tone="warm"))
    answer = json.loads(message["answer"])
    assert answer["voice"]["EmotionCategory"] == "peaceful"
    assert answer["voice"]["EmotionIntensity"] == 120
    assert answer["voice"]["VoiceType"] == 101001


def test_adapter_message_dialect_drops_emotion_even_when_warm():
    message = DifyEventAdapter(structured=True).message(_run_record(lang="粤语", tone="warm"))
    answer = json.loads(message["answer"])
    assert answer["voice"] == {"VoiceType": 101019}


def test_detect_emotion_covers_tts_categories():
    cases = {
        "开心地说": "happy",
        "难过地说": "sad",
        "生气地说": "angry",
        "害怕地说": "fear",
        "撒娇一点": "sajiao",
        "用嫌弃的语气": "disgusted",
        "震惊地说": "amaze",
        "兴奋地说": "exciting",
        "傲娇地说": "aojiao",
        "平静地说": "peaceful",
        "用新闻语气播报": "news",
        "讲个故事": "story",
        "用广播腔说": "radio",
        "朗诵一下": "poetry",
        "解说一下": "jieshuo",
        # 显式中性/取消情绪优先，即使句子里含“温柔”。
        "别温柔，直接点": "neutral",
        "严肃一点": "neutral",
    }
    for query, expected in cases.items():
        assert detect_emotion(query) == expected, (query, detect_emotion(query))
    assert detect_emotion("介绍一下康复中心") == ""
    assert detect_emotion("") == ""


def test_explicit_emotion_wins_over_scene_action():
    # 本轮明确语气词优先于场景动作 call。
    assert _pack_voice([{"action_id": "a1"}], "", "", "happy") == {
        "VoiceType": 101001,
        "EmotionCategory": "happy",
        "EmotionIntensity": 120,
    }
    assert _pack_voice([{"action_id": "a1"}], "", "warm", "news")["EmotionCategory"] == "news"


def test_illegal_emotion_is_ignored():
    # 非腾讯云合法枚举一律忽略，回退到默认中性，避免把非法值下发给 TTS。
    assert _pack_voice([], "", "", "not_a_tencent_emotion") == {
        "VoiceType": 101001,
        "EmotionCategory": "neutral",
        "EmotionIntensity": 100,
    }


def test_dialect_and_en_drop_any_emotion():
    for lang, voice_type in [("粤语", 101019), ("川话", 404004), ("en", 101050)]:
        assert _pack_voice([], lang, "", "happy") == {"VoiceType": voice_type}


def test_pack_structured_answer_with_emotion():
    packed = json.loads(
        pack_structured_answer("好呀", {}, "1.5", "", "", "exciting")
    )
    assert set(packed) == {"text", "voice", "actions", "artifacts", "timestamp"}
    assert packed["voice"] == {
        "VoiceType": 101001,
        "EmotionCategory": "exciting",
        "EmotionIntensity": 120,
    }


def test_adapter_message_emotion_end_to_end():
    message = DifyEventAdapter(structured=True).message(_run_record(emotion="angry"))
    answer = json.loads(message["answer"])
    assert answer["voice"]["EmotionCategory"] == "angry"
    assert answer["voice"]["EmotionIntensity"] == 120


def test_lang_from_history_picks_latest_user_language_only():
    history = [
        HumanMessage(content="用粤语跟我讲"),
        AIMessage(content="好呀，我同你讲……"),
        HumanMessage(content="再用四川话说一遍"),
    ]
    assert _lang_from_history(history) == "川话"
    assert _lang_from_history([AIMessage(content="我同您讲粤语啦")]) == ""
    assert _lang_from_history([]) == ""


def test_cross_turn_language_wins_over_emotion():
    # 上一轮“用粤语”，本轮“开心地说”：音色保持粤语 101019，不下发情感。
    history = [HumanMessage(content="用粤语跟我讲"), AIMessage(content="好呀")]
    query = "开心地说"
    lang = detect_language(query) or _lang_from_history(history)
    emotion = detect_emotion(query)
    assert lang == "粤语"
    assert emotion == "happy"
    assert _pack_voice([], lang, "", emotion) == {"VoiceType": 101019}


def test_current_turn_language_overrides_history():
    history = [HumanMessage(content="用粤语跟我讲")]
    lang = detect_language("用英文说") or _lang_from_history(history)
    assert lang == "en"
