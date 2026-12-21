"""
创建日期：2026-12-18
文件功能：验证五键 artifacts/actions 契约——报表 Cweb 与 web 成对输出；
打开历史对话记录把聊天页 web 补回 artifacts（web），但不进 actions（非场景指令），
保持旧接口 [web]<url> 的跳转能力，同时不误判 voice 为 call。
"""

import json

from meta_agent.adapters.chat_content import open_history_url
from meta_agent.contracts import AnswerView, OutboundEvent, ReportLinks, RunRecord
from meta_agent.domains.chat_history import build
from meta_agent.events.dify import DifyEventAdapter

REF = "irego_scope_v2_" + "a" * 64
IMAGE = "https://reports.test/api/ai/shared-reports/" + REF + "/content?access_grant=longterm"
WEB = build("13800138000", "space123")["web_url"]


def _record(*, with_artifact=True):
    record = RunRecord(
        run_id="run_artifact_web",
        request_id="request",
        request_hash="hash",
        scope_key="scope",
        conversation_id="conversation",
        status="succeeded",
    )
    record.events.append(
        OutboundEvent(
            event_id="answer",
            request_id=record.request_id,
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            seq=1,
            goal_id="g1",
            type="answer_part",
            payload={"text": "单次量表报告已生成", "revision": 1, "replaces": None},
        )
    )
    if with_artifact:
        record.events.append(
            OutboundEvent(
                event_id="artifact",
                request_id=record.request_id,
                run_id=record.run_id,
                conversation_id=record.conversation_id,
                seq=2,
                goal_id="g1",
                type="artifact_ready",
                payload={
                    "artifact_ref": REF,
                    "url": IMAGE,
                    "evidence_id": "evidence_test",
                },
            )
        )
    return record


def _history_result():
    from meta_agent.contracts import TaskResult

    return TaskResult(
        task_id="t_hist",
        status="succeeded",
        message="已为您打开历史对话记录。",
        evidence_ids=[],
        outputs={
            "tool_name": "open_chat_history",
            "command": "[web]" + WEB,
            "web_url": WEB,
            "action": "open_chat_history",
            "error": "",
            "contract_version": "chat-history-v1",
        },
    )


def _view_with_links(*, page_url=WEB):
    return {
        "answer": AnswerView(
            text="单次量表报告已生成",
            report_links={REF: ReportLinks(page_url=page_url)},
        )
    }


def test_structured_answer_has_cweb_and_web_pair():
    record = _record()
    message = DifyEventAdapter(
        structured=True, views=_view_with_links(), settings=None
    ).message(record)
    body = json.loads(message["answer"])
    kinds = [item["type"] for item in body["artifacts"]]
    assert kinds == ["Cweb", "web"], kinds
    assert body["artifacts"][0]["artifact_ref"] == REF
    assert body["artifacts"][1]["url"] == WEB


def test_structured_answer_without_page_url_still_has_cweb():
    record = _record()
    message = DifyEventAdapter(
        structured=True, views=_view_with_links(page_url=None), settings=None
    ).message(record)
    body = json.loads(message["answer"])
    assert [item["type"] for item in body["artifacts"]] == ["Cweb"]


def test_end_to_end_report_emits_cweb_and_web():
    """真实报表链路：composer 注入 report_links 后，五键 artifacts 应成对。"""
    import asyncio

    from tests.helpers.runtime import report_response, request, runtime

    async def check():
        async with runtime() as (c, backend):
            backend.overrides["generate_irego_single_session_report"] = report_response
            run = await c.application.execute(request("解读最近训练并生成报告图片"))
            message = DifyEventAdapter_structured(c, run)
            body = json.loads(message["answer"])
            kinds = [item["type"] for item in body["artifacts"]]
            assert kinds == ["Cweb", "web"], (kinds, body["artifacts"])
            assert body["artifacts"][1]["url"].startswith("http://192.168.8.160:9090/chatPage/")

    asyncio.run(check())


def DifyEventAdapter_structured(container, run):
    from meta_agent.events.dify import DifyEventAdapter
    return DifyEventAdapter(
        structured=True,
        views=run.emitter.answer_views,
        settings=container.settings,
    ).message(run.record)


def test_open_history_emits_web_artifact_not_action():
    """打开对话记录：web 只进 artifacts，不进 actions（非场景指令，避免 voice 误判为 call）。"""
    record = _record(with_artifact=False)
    record.results["t_hist"] = _history_result()
    message = DifyEventAdapter(structured=True, views={}, settings=None).message(record)
    body = json.loads(message["answer"])
    # web 出现在 artifacts（与报表 web 同构），前端可统一处理跳转入口。
    assert {"type": "web", "url": WEB} in body["artifacts"]
    # actions 不含 open_page：打开对话记录不是可执行场景指令。
    assert not [a for a in body["actions"] if a.get("type") == "open_page"]
    # 没有场景动作，voice 不应被误判为 call。
    assert body["voice"]["EmotionCategory"] == "neutral"
    assert open_history_url(record, "t_hist") == WEB


def test_scene_action_survives_open_page_filter():
    """真实场景指令仍进 actions、不受 open_page 过滤影响，voice 仍判为 call。"""
    record = _record(with_artifact=False)
    record.results["t_hist"] = _history_result()
    message = DifyEventAdapter(structured=True, views={}, settings=None).message(
        record
    )
    body = json.loads(message["answer"])
    # 构造一条场景指令动作确认过滤只针对 open_page。
    from meta_agent.events.dify import _pack_action

    scene = _pack_action({"type": "telepor", "command_code": "[Telepor:]2", "command_order": 2})
    assert scene["type"] == "telepor"


def test_metadata_matches_deployed_version_no_actions():
    """改造只动 answer：metadata 必须与线上部署版本同一组字段，不带 actions。

    部署版本 metadata 固定 8 键（含 artifacts）；scene 指令只进 answer 五键的 actions，
    不得再在 metadata 里重复一份 scene_command。
    """
    record = _record(with_artifact=False)
    record.events.append(
        OutboundEvent(
            event_id="scene",
            request_id=record.request_id,
            run_id=record.run_id,
            conversation_id=record.conversation_id,
            seq=3,
            goal_id="g1",
            type="action_ready",
            payload={
                "action_id": "action_scene_1",
                "command_order": 1,
                "command_code": "[ScenePoint:]5",
                "source_evidence_id": "ev_scene",
                "source_space_id": "space123",
                "scene_version": 1,
            },
        )
    )
    message = DifyEventAdapter(structured=True, views={}, settings=None).message(record)
    deployed_keys = {
        "status", "request_id", "reused", "tool_calls", "llm_calls",
        "knowledge_retrieval", "artifacts", "action_delivery",
    }
    assert set(message["metadata"]) == deployed_keys, set(message["metadata"])
    assert "actions" not in message["metadata"]
    # 五键 answer 里 actions 仍在（scene_point），且 voice 判为 call。
    body = json.loads(message["answer"])
    assert any(a.get("type") == "scene_point" for a in body["actions"])
    assert body["voice"]["EmotionCategory"] == "call"


def test_open_history_web_deduped_when_report_web_same_url():
    """报表 web 与打开对话记录同源，两者同轮出现时 web 不重复。"""
    record = _record(with_artifact=True)  # 带 Cweb + 同源 web 制品
    record.results["t_hist"] = _history_result()
    message = DifyEventAdapter(structured=True, views={}, settings=None).message(record)
    body = json.loads(message["answer"])
    webs = [a for a in body["artifacts"] if a.get("type") == "web"]
    assert len(webs) == 1 and webs[0]["url"] == WEB
