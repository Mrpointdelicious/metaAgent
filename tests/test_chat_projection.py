"""
创建日期：2026-12-08
文件功能：验证聊天投影、首帧交付、临床结果校验和历史制品恢复的安全边界。
"""

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from meta_agent.adapters.chat_content import (
    build_clinical_view,
    build_turn_display_summary,
    extract_legacy_text,
    project_history_row,
    sanitize_display_text,
    sanitize_history_text,
    sanitize_public_inputs,
    strip_executable_web_prefix,
    strip_signed_report_urls,
)
from meta_agent.adapters.dify import DifyEventAdapter as StreamingAdapter
from meta_agent.contracts import (
    AnswerView,
    HistoryTurn,
    OutboundEvent,
    ReportLinks,
    RunRecord,
    TaskResult,
    utcnow,
)
from meta_agent.events.dify import DifyEventAdapter, dispatched_action_ids

PAGE = "https://example.test/history"
IMAGE = "https://example.test/api/ai/report.png?access_grant=transient"
SETTINGS = SimpleNamespace(ai_webapi_artifact_path_prefix="public")


@pytest.fixture
def record():
    return RunRecord(
        run_id="run_42",
        request_id="req",
        request_hash="hash",
        scope_key="auth",
        conversation_id="conv",
        status="succeeded",
        action_delivery={"action_open_42": "delivery_unknown", "scene": "delivery_unknown"},
        results={
            "open": TaskResult(
                task_id="open",
                outputs={
                    "tool_name": "open_chat_history",
                    "web_url": PAGE,
                    "command": "[web]" + PAGE,
                },
            )
        },
    )


def emit(record, kind, payload, *, goal_id=None, task_id=None):
    event = OutboundEvent(
        request_id=record.request_id,
        run_id=record.run_id,
        conversation_id=record.conversation_id,
        seq=len(record.events) + 1,
        type=kind,
        payload=payload,
        goal_id=goal_id,
        task_id=task_id,
    )
    record.events.append(event)
    return event


def report(record, ref):
    return emit(
        record,
        "artifact_ready",
        {
            "artifact_ref": ref,
            "url": IMAGE,
            "evidence_id": f"ev_{ref}",
            "expires_at": utcnow() + timedelta(minutes=5),
        },
    )


def scene(record):
    return emit(
        record,
        "action_ready",
        {
            "action_id": "scene",
            "command_order": 5,
            "command_code": "[ClickPoint:]0",
            "scene_version": 7,
            "source_space_id": "s1",
            "source_evidence_id": "ev",
        },
    )


def complete(record):
    return emit(
        record,
        "completed",
        {
            "outcome": "succeeded",
            "goal_statuses": {},
            "task_statuses": {},
            "event_range": {"first_seq": 1, "last_seq": len(record.events) + 1},
        },
    )


def view(**kwargs):
    return AnswerView(
        text="提示",
        input_timestamp="１２.３００",
        open_history_task_id="open",
        open_history_action_id="action_open_42",
        open_history_command_order=6,
        **kwargs,
    )


def decode(data):
    return [json.loads(line[6:]) for line in data.splitlines() if line.startswith("data: ")]


@pytest.mark.parametrize(
    "tag",
    [
        "Answer:",
        "Telepor:",
        "ScenePoint:",
        "ClickPoint:",
        "GamePoint:",
        "DoctorRecommend:",
        "Cweb",
        "cweb",
        "web",
        "timestamp=00.7",
        "answer",
        "mode",
        "image",
    ],
)
def test_visible_text_neutralizes_prefix_and_embedded_images(tag):
    raw = f"  [{tag}]前![说明](https://example.test/p.png)后"
    assert sanitize_display_text(raw) == f"  ［{tag}］前说明后"
    assert sanitize_display_text("[AI生成草稿]正常内容") == "[AI生成草稿]正常内容"


def test_legacy_credentials_are_removed_without_altering_patient_query_or_confirmation():
    question = "我过去三天每天散步30分钟。[其他备注]  \n"
    assert strip_signed_report_urls(question) == question
    raw = f"[timestamp=0.7][Cweb]{IMAGE}[web]{PAGE}[Answer:]是否保存这条记录？"
    cleaned = strip_signed_report_urls(raw)
    assert cleaned == "[timestamp=0.7][Answer:]是否保存这条记录？"
    assert strip_signed_report_urls(f"回答![图示]({IMAGE})。") == "回答图示。"
    assert strip_signed_report_urls(f"![图示]({PAGE})") == f"![图示]({PAGE})"
    assert "test-secret" not in strip_signed_report_urls(
        'identity_context_token=test-secret "password": "test-secret" Bearer test-secret'
    )
    jump = raw.replace("[Cweb]", f"[web]{PAGE}[Cweb]")
    assert strip_executable_web_prefix(jump) == raw
    for key in ("Authorization", "auth", "access_token", "X-Amz-Signature", "%61ccess_grant"):
        assert (
            strip_signed_report_urls(f"[Cweb]https://x?{key}=secret[Answer:]正文")
            == "[Answer:]正文"
        )
    assert sanitize_history_text(raw) == "是否保存这条记录？"
    public = sanitize_public_inputs(
        {"spaceId": "s", "pos": IMAGE, "identity_context_token": "test-secret"}
    )
    assert public["space_id"] == "s" and "identity_context_token" not in public
    assert "access_grant" not in str(public)


def test_structured_blocking_revisions_retry_and_format_rollback(record):
    scene(record)
    old = emit(record, "answer_part", {"text": "[web]" + PAGE + "[Answer:]旧回复"})
    fresh = emit(record, "answer_part", {"text": "[Answer:]新回复", "replaces": old.event_id})
    views = {old.event_id: view()}
    adapter = DifyEventAdapter(structured=True, views=views)
    result = adapter.message(record)
    assert result["answer"] == "新回复"
    assert [a["type"] for a in result["metadata"]["actions"]] == ["scene_command"]
    fresh.payload["text"] = f"[timestamp=0.7][web]{PAGE}[Answer:]提示"
    views[fresh.event_id] = view()
    result = adapter.message(record)
    assert [a["command_order"] for a in result["metadata"]["actions"]] == [5, 6]
    assert result["metadata"]["input_timestamp"] == "１２.３００"
    assert "actions" not in adapter.message(record, reused=True)["metadata"]
    retry = DifyEventAdapter().message(record, reused=True)
    assert retry["answer"] == "[timestamp=0.7][Answer:]提示"
    assert retry["metadata"]["action_delivery"] == {"scene": "delivery_unknown"}
    assert "action_open_42" in record.action_delivery
    record.results["open"].status = "failed"
    assert dispatched_action_ids(adapter.message(record)) == ["scene"]


def test_settled_stream_only_delivers_final_page_and_refreshes_end_metadata(record):
    scene(record)
    event = emit(record, "clarification", {"text": "[web]" + PAGE})
    adapter = DifyEventAdapter(structured=True, views={event.event_id: view()})
    frames = adapter.iter_frames(record)
    first = next(frames)
    assert dispatched_action_ids(first) == ["action_open_42"]
    record.action_delivery["action_open_42"] = "dispatched"
    end = next(frames)
    assert end["metadata"]["action_delivery"]["action_open_42"] == "dispatched"
    assert "actions" not in end["metadata"] and "clinical_events" not in end["metadata"]
    assert dispatched_action_ids(end) == []
    record.status = "failed"
    emit(record, "task_failed", {"code": "bad", "text": "失败", "retryable": False})
    error, end = adapter.frames(record)
    assert error["event"] == "error" and error["message"] == "失败"
    assert "actions" not in end["metadata"]


def test_incremental_stream_merges_reports_once_and_preserves_nodes(record):
    views = {}
    adapter = StreamingAdapter(record, structured=True, views=views, settings=SETTINGS)
    progress = emit(record, "progress", {"text": "查询", "stage": "tool"}, task_id="open")
    assert decode(adapter.encode(progress))[0]["event"] == "node_started"
    action = scene(record)
    cmd = decode(adapter.encode(action))[0]
    assert cmd["answer"] == "" and cmd["action_id"] == "scene"
    assert cmd["metadata"]["actions"][0]["command_code"] == "[ClickPoint:]0"
    assert adapter.dispatched_action_ids == ["scene"]
    assert not adapter.encode(action) and adapter.dispatched_action_ids == []
    for ref in ("one", "two", "unpaired"):
        assert not adapter.encode(report(record, ref))
    event = emit(record, "answer_part", {"text": "[Answer:]提示"})
    views[event.event_id] = view(
        report_links={ref: ReportLinks(page_url=PAGE) for ref in ("one", "two")},
        table_markdown="表1\n\n表2",
    )
    node, frame = decode(adapter.encode(event))
    assert node["data"]["outputs"] == record.results["open"].outputs
    assert frame["answer"] == "提示"
    assert frame["metadata"]["table_markdown"] == "表1\n\n表2"
    assert frame["metadata"]["actions"][0]["url"] == PAGE
    assert adapter.dispatched_action_ids == ["action_open_42"]
    artifacts = frame["metadata"]["artifacts"]
    assert [a["artifact_ref"] for a in artifacts] == ["one", "two"]
    assert all(a["page_url"] == PAGE and isinstance(a["expires_at"], str) for a in artifacts)
    assert not adapter.encode(report(record, "one"))
    extra, workflow, end = decode(adapter.encode(complete(record)))
    assert extra["answer"] == ""
    (orphan,) = extra["metadata"]["artifacts"]
    assert orphan["artifact_ref"] == "unpaired" and "/public/" in orphan["display_url"]
    assert "page_url" not in orphan
    assert workflow["data"]["outputs"] == {"answer": "提示"}
    assert "actions" not in end["metadata"] and not adapter.dispatched_action_ids


@pytest.mark.parametrize(
    "name",
    [
        "medical_record_fill",
        "medical_advice_fill",
        "doctor_recommendation",
        "prescription_recommendation",
        "prescription_selection",
        "end_consultation",
    ],
)
def test_clinical_object_requires_trusted_view_and_is_read_only_on_replay(record, name):
    obj = {"event": name, "payload": {"phone": 888, "data": [1]}, "display_text": "[Answer:]正文\n"}
    raw = json.dumps(obj, ensure_ascii=False)
    event = emit(record, "answer_part", {"text": raw}, goal_id="consultation_room:处理器")
    views = {event.event_id: build_clinical_view(raw, {name})}
    adapter = DifyEventAdapter(structured=True, views=views)
    first = adapter.message(record)
    assert first["answer"] == "正文" and first["metadata"]["clinical_events"] == [obj]
    assert "clinical_events" not in adapter.message(record, reused=True)["metadata"]
    assert "clinical_events" not in DifyEventAdapter(structured=True).message(record)["metadata"]
    assert (
        "payload" not in build_turn_display_summary(record, views, settings=None).model_dump_json()
    )
    assert "payload" not in DifyEventAdapter().message(record, reused=True)["answer"]
    assert not build_clinical_view(raw, {"unknown"}).clinical_event_name
    malformed = raw[:30]
    assert not build_clinical_view(malformed, {name}).clinical_event_name
    assert "event" not in extract_legacy_text(malformed, is_consultation=True)
    assert build_clinical_view("[Answer:]暂无可选项", {name}).text == "暂无可选项"
    assert "payload" not in sanitize_display_text(raw)
    assert "payload" not in sanitize_display_text(f"问诊信息\n{raw}")


def test_history_only_rehydrates_authorized_current_evidence_and_never_actions(record):
    report(record, "rehab")
    report(record, "hospital")
    event = emit(record, "answer_part", {"text": "[Answer:]提示"})
    views = {
        event.event_id: view(
            report_links={
                "rehab": ReportLinks(display_url=IMAGE, page_url=PAGE),
                "hospital": ReportLinks(page_url=IMAGE),
            },
            table_markdown="表格" * 6300,
        )
    }
    summary = build_turn_display_summary(record, views, settings=SETTINGS)
    assert "access_grant" not in summary.model_dump_json()
    assert len(summary.table_markdown) == 12000 and summary.table_markdown.endswith("有所省略）")
    turn = HistoryTurn(
        turn_id="run_42", seq=0, user="问", assistant="答", created_at=0, display=summary
    )
    repo = SimpleNamespace(evidence=AsyncMock())
    scope = SimpleNamespace(scope_hash="auth")
    binding = SimpleNamespace(authorization_scope="auth", agent_kind="default")
    image = "https://example.test/ai/hospital-operations/report-artifacts/test.png"

    def evidence(auth, eid):
        assert auth == "auth"
        if eid == "ev_hospital":
            return SimpleNamespace(
                tool_name="query_hospital_operations",
                payload={
                    "status": "success",
                    "data": {"report": {"image_url": image, "artifact_ref": "hospital"}},
                },
            )
        return SimpleNamespace(
            tool_name="generate_irego_single_session_report",
            payload={"data": {"image_url": IMAGE, "artifact_ref": "rehab"}},
        )

    repo.evidence.side_effect = evidence

    async def read(structured):
        return await project_history_row(
            {"id": "conv:0", "feedback": None},
            turn,
            repository=repo,
            scope=scope,
            binding=binding,
            settings=SETTINGS,
            structured=structured,
        )

    async def check():
        structured = await read(True)
        assert structured["answer"] == "提示" and "feedback" in structured
        assert "actions" not in structured["metadata"]
        first, second = structured["metadata"]["artifacts"]
        assert first["url"] == IMAGE and first["page_url"] == PAGE
        assert second["url"] == image and "page_url" not in second
        legacy = await read(False)
        assert legacy["answer"].startswith("[timestamp=１２.３００][Cweb]")
        assert "[web]" + PAGE in legacy["answer"] and "metadata" not in legacy
        repo.evidence.side_effect = TimeoutError
        fallback = await read(True)
        assert fallback["answer"] == "提示" and "artifacts" not in fallback["metadata"]
        assert "table_markdown" in fallback["metadata"]
        repo.evidence.side_effect = evidence
        repo.evidence.reset_mock()
        scope.scope_hash = "another"
        assert "artifacts" not in (await read(True))["metadata"]
        repo.evidence.assert_not_awaited()
        scope.scope_hash = "auth"
        for ref in summary.artifacts:
            ref.expires_at = (utcnow() - timedelta(seconds=1)).isoformat()
        assert "artifacts" not in (await read(True))["metadata"]
        assert "[web]" not in (await read(False))["answer"]
        repo.evidence.assert_not_awaited()

    asyncio.run(check())


@pytest.mark.parametrize("structured", [False, True])
def test_failed_storage_overrides_completed_goals_and_suppresses_undelivered_data(
    record, structured
):
    cmd = scene(record)
    artifact = report(record, "pending")
    raw = json.dumps({"event": "end_consultation", "display_text": "[Answer:]确认", "payload": {}})
    answer = emit(record, "answer_part", {"text": raw}, goal_id="consultation_room:结束问诊")
    views = {answer.event_id: build_clinical_view(raw, {"end_consultation"})}
    page = emit(record, "answer_part", {"text": f"[web]{PAGE}[Answer:]提示"}, goal_id="open")
    views[page.event_id] = view()
    record.goal_statuses = {"open": "succeeded", "consultation_room:结束问诊": "succeeded"}
    live = StreamingAdapter(record, structured=structured, views=views)
    assert live.encode(cmd)  # 已交付的场景不能在后续错误帧重放
    assert live.encode(artifact) == ""
    record.status = "failed"
    failure = emit(
        record,
        "task_failed",
        {
            "code": "chat_history_save_failed",
            "text": "本轮聊天记录保存失败。",
            "retryable": True,
        },
    )
    end_event = complete(record)
    end_event.payload["outcome"] = "failed"
    adapter = DifyEventAdapter(structured=structured, views=views)
    for reused in (False, True):
        msg = adapter.message(record, reused=reused)
        assert msg["answer"] == failure.payload["text"]
        meta = msg["metadata"]
        assert not meta["artifacts"] and not meta.get("actions") and not meta.get("clinical_events")
    error, end = adapter.frames(record)
    assert error["event"] == "error" and error["message"] == failure.payload["text"]
    assert end["metadata"]["status"] == "failed" and not end["metadata"]["artifacts"]
    assert dispatched_action_ids(error) == []
    queued = StreamingAdapter(record, structured=structured, views=views)
    for event in (cmd, artifact, answer, page):
        assert not queued.encode(event)
        assert not queued.dispatched_action_ids
    for streaming in (live, queued):
        error, workflow, end = decode(streaming.encode(failure) + streaming.encode(end_event))
        assert error["code"] == "chat_history_save_failed"
        assert workflow["data"]["status"] == "failed"
        assert workflow["data"]["outputs"] == {"answer": failure.payload["text"]}
        assert end["metadata"]["status"] == "failed"
        assert not streaming.dispatched_action_ids
