"""
创建日期：2026-12-18
文件功能：验证 streaming（增量）模式下的五键 answer 分段输出——
各 message 帧的 answer 逐帧累加后，严格等于 blocking 模式生成的完整五键 JSON，
且至少分成两帧（保留分段），各帧单独可被拼接、动作不重复下发。
"""

import json

from meta_agent.adapters.dify import DifyEventAdapter, split_json_frames
from meta_agent.contracts import OutboundEvent, RunRecord
from meta_agent.events.dify import DifyEventAdapter as SettledDifyAdapter


def _event(record, seq, kind, payload, *, task_id=None):
    return OutboundEvent(
        event_id=f"e{seq}",
        request_id=record.request_id,
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        seq=seq,
        type=kind,
        payload=payload,
        task_id=task_id,
    )


def _record():
    record = RunRecord(
        run_id="run_stream5",
        request_id="request_stream5",
        request_hash="hash",
        scope_key="scope",
        conversation_id="conversation",
        status="succeeded",
    )
    record.raw_inputs["timestamp"] = "819.99"
    record.metrics["voice_lang"] = ""
    record.metrics["voice_tone"] = ""
    record.metrics["voice_emotion"] = ""
    record.events.append(
        _event(
            record,
            1,
            "answer_part",
            {"text": "好的，这就带您去二楼。", "revision": 1, "replaces": None},
        )
    )
    record.events.append(
        _event(
            record,
            2,
            "action_ready",
            {
                "action_id": "action_fe6de3353e59099fe099e6b1",
                "command_order": 1,
                "command_code": "[ScenePoint:]5",
                "source_evidence_id": "ev",
                "source_space_id": "sp",
                "scene_version": 1,
            },
        )
    )
    record.action_delivery["action_fe6de3353e59099fe099e6b1"] = "delivery_unknown"
    record.events.append(
        _event(
            record,
            3,
            "completed",
            {
                "outcome": "succeeded",
                "goal_statuses": {},
                "task_statuses": {},
                "event_range": {"first_seq": 1, "last_seq": 3},
            },
        )
    )
    return record


def _frame_answers(record):
    adapter = DifyEventAdapter(record, structured=True, views={}, settings=None)
    answers = []
    for event in record.events:
        frame = adapter.encode(event)
        for line in frame.splitlines():
            if line.startswith("data: "):
                body = json.loads(line[6:])
                if body.get("event") == "message":
                    answers.append(body["answer"])
    return answers, adapter


def test_split_json_frames_roundtrip():
    """切分只取顶层逗号；字符串/嵌套里的逗号不误切，拼接严格还原。"""
    text = json.dumps(
        {
            "text": "好的,请跟我来，这边走 [注意] {脚} 下。",
            "voice": {"VoiceType": 101001, "EmotionCategory": "call"},
            "actions": [],
            "artifacts": [],
            "timestamp": "819.99",
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    frames = split_json_frames(text)
    assert len(frames) == 5, frames
    assert "".join(frames) == text
    assert json.loads("".join(frames))["text"].startswith("好的,请跟我来")


def test_streaming_answer_frames_concat_equals_blocking_five_keys():
    record = _record()
    # blocking 基准：与线上同一打包器产出的完整五键 JSON。
    blocking_answer = SettledDifyAdapter(structured=True, views={}, settings=None).message(record)[
        "answer"
    ]
    body = json.loads(blocking_answer)
    assert set(body) == {"text", "voice", "actions", "artifacts", "timestamp"}

    answers, adapter = _frame_answers(record)
    assert len(answers) >= 2, f"应分段下发，实际 {len(answers)} 帧: {answers}"
    assert "".join(answers) == blocking_answer, ("拼接与 blocking 不一致", answers, blocking_answer)
    # 五键 JSON 里动作仍在，且 voice 判为 call。
    joined = json.loads("".join(answers))
    assert joined["actions"][0]["type"] == "scene_point"
    assert joined["voice"]["EmotionCategory"] == "call"
    assert joined["timestamp"] == "819.99"
    # 动作在 completed 随五键帧交付，标记 dispatched。
    assert adapter.dispatched_action_ids == ["action_fe6de3353e59099fe099e6b1"]


def test_streaming_no_duplicate_action_metadata_frame():
    """动作只进五键 answer，不再单独发 metadata.actions 帧。"""
    record = _record()
    adapter = DifyEventAdapter(record, structured=True, views={}, settings=None)
    frames = []
    for event in record.events:
        for line in adapter.encode(event).splitlines():
            if line.startswith("data: "):
                frames.append(json.loads(line[6:]))
    for frame in frames:
        if frame.get("event") == "message":
            assert "actions" not in frame.get("metadata", {})
