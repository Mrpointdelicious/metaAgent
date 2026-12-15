"""
创建日期：2026-11-11
文件功能：验证默认分支后处理的多意图、报告、运营表格与双格式兼容。

回归背景：多意图指令（如「带我去四楼并介绍五楼并打开对话记录」）中三个工具
全部成功，但后处理曾把 LLM 答复整体覆盖成「已为您打开历史对话记录」，
导致五楼介绍丢失。规则应为：只有 open_chat_history 是本轮唯一有效结果时
才覆盖答复；有其他成功结果时保留 LLM 答复，仅前置 [web]。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from meta_agent.contracts import TaskResult
from meta_agent.domains.hospital import render_hospital_markdown
from meta_agent.flows.default import Flow
from meta_agent.flows.default.post_process import post_process

SPACE = "67ecd511-5532-405d-9b70-1cd1c0532eed"
WEB = "[web]http://192.168.8.160:9090/chatPage/?user=168&spaceId=" + SPACE + "&role=patient"
HISTORY_MESSAGE = "已为您打开历史对话记录。"
REPORT = "generate_irego_single_session_report"
HOSPITAL = "query_hospital_operations"


def make_ctx():
    return SimpleNamespace(record=SimpleNamespace(raw_inputs={}))


def history_item(**overrides):
    item = {
        "task_id": "t3",
        "tool": "open_chat_history",
        "status": "succeeded",
        "message": HISTORY_MESSAGE,
        "arguments": {},
        "facts": [],
        "raw": {"legacy_web": WEB, "patient_message": HISTORY_MESSAGE, "web_url": WEB[5:]},
    }
    item.update(overrides)
    return item


def knowledge_item(**overrides):
    item = {
        "task_id": "t2",
        "tool": "search_knowledge",
        "status": "succeeded",
        "message": "五楼是康复训练区……",
        "arguments": {"domain": "product", "query": "五楼"},
        "facts": [],
        "raw": {"success": "true", "answer": "五楼是康复训练区……"},
    }
    item.update(overrides)
    return item


def profile_item():
    return {
        "task_id": "t1",
        "tool": "get_patient_profile",
        "status": "succeeded",
        "message": "",
        "arguments": {},
        "facts": [],
        "raw": {},
    }


def test_single_intent_answer_replaced():
    collected = [profile_item(), history_item()]
    out = post_process(make_ctx(), "LLM 自由发挥", collected)
    assert out["command"] == WEB
    assert "[Answer:]" + HISTORY_MESSAGE in out["answer"]
    assert out["view"].open_history_task_id == "t3"
    assert out["view"].text == HISTORY_MESSAGE


def test_multi_intent_answer_kept():
    collected = [
        profile_item(),
        knowledge_item(),
        {
            "task_id": "t4",
            "tool": "navigate_scene",
            "status": "succeeded",
            "message": "",
            "arguments": {},
            "facts": [],
            "raw": {"success": "true", "scene_point": "23"},
        },
        history_item(),
    ]
    llm_answer = "已带您前往四楼。五楼是康复训练区，设有……已为您打开历史对话记录。"
    out = post_process(make_ctx(), llm_answer, collected)
    assert out["command"] == WEB
    assert "[web]" in out["answer"]
    assert "[Answer:]" + llm_answer in out["answer"]
    assert HISTORY_MESSAGE not in out["answer"].split("[Answer:]")[0] + "[Answer:]"


def test_multi_intent_other_tool_failed_still_replaced():
    collected = [knowledge_item(status="failed"), history_item()]
    out = post_process(make_ctx(), "LLM 自由发挥", collected)
    assert "[Answer:]" + HISTORY_MESSAGE in out["answer"]


def test_profile_only_does_not_count_as_other_result():
    collected = [profile_item(), history_item()]
    out = post_process(make_ctx(), "LLM 自由发挥", collected)
    assert "[Answer:]" + HISTORY_MESSAGE in out["answer"]


def test_history_tool_failed_keeps_llm_answer():
    collected = [history_item(status="failed", raw={})]
    out = post_process(make_ctx(), "抱歉，没能打开对话记录。", collected)
    assert out["command"] == ""
    assert "[Answer:]抱歉，没能打开对话记录。" in out["answer"]


@pytest.mark.parametrize(
    "item",
    [
        history_item(status="partial"),
        history_item(status="failed"),
        history_item(raw=None),
        history_item(raw={"web_url": WEB[5:]}),
        history_item(raw={"legacy_web": WEB}),
    ],
)
def test_unconfirmed_history_does_not_generate_a_command_or_action_candidate(item):
    out = post_process(make_ctx(), "保留回答", [item])
    assert out["answer"] == "[Answer:]保留回答"
    assert out["view"].open_history_task_id is None


def report_task(tid, ref, *, tool=REPORT, status="succeeded"):
    return TaskResult(
        task_id=tid,
        status=status,
        evidence_ids=[tid + "-evidence"],
        outputs={
            "tool_name": tool,
            "artifact": {"url": f"https://example.org/api/ai/{ref}.png", "artifact_ref": ref},
        },
    )


def report_ctx(*tasks):
    return SimpleNamespace(
        record=SimpleNamespace(
            raw_inputs={"timestamp": " 150.26 "}, results={task.task_id: task for task in tasks}
        ),
        scope=SimpleNamespace(end_user_id="168", space_id=SPACE, role="patient", scope_hash="s"),
        settings=SimpleNamespace(ai_webapi_artifact_path_prefix="/aiwebapi/"),
    )


def test_reports_follow_task_order_deduplicate_refs_and_keep_first_legacy_report():
    ctx = report_ctx(
        report_task("one", "a"),
        report_task("two", "b", status="partial"),
        report_task("repeat", "b"),
    )
    collected = [
        {"task_id": tid, "tool": REPORT, "status": ctx.record.results[tid].status}
        for tid in ("two", "one", "repeat")
    ]
    out = post_process(ctx, "模型原文", collected)
    view = out["view"]
    assert list(view.report_links) == ["b", "a"]
    for ref, links in view.report_links.items():
        assert links.display_url == f"https://example.org/aiwebapi/ai/{ref}.png"
        assert links.page_url is None
    assert view.input_timestamp == "150.26"
    assert view.open_history_task_id is None
    assert view.text == "单次训练报告已生成，请查看下方图片。"
    assert out["answer"] == (
        f"[timestamp=150.26][Cweb]https://example.org/aiwebapi/ai/b.png[Answer:]{view.text}"
    )


def test_unverified_reports_never_use_raw_url_or_borrow_another_task_result():
    item = {
        "task_id": "wanted",
        "tool": REPORT,
        "status": "succeeded",
        "raw": {"data": {"image_url": "https://untrusted.example/raw.png"}},
    }
    for ctx in (
        make_ctx(),  # 旧调用方没有 record.results
        report_ctx(report_task("another", "unrelated")),
        report_ctx(report_task("wanted", "failed", status="failed")),
        report_ctx(report_task("wanted", "mismatched", tool=HOSPITAL)),
    ):
        out = post_process(ctx, "未生成报告", [item], include_timestamp=False)
        assert out["answer"] == "[Answer:]未生成报告"
        assert not out["view"].report_links
        assert out["view"].input_timestamp is None


def test_default_flow_emits_all_hospital_tables_and_only_first_legacy_table():
    ctx = report_ctx(report_task("t1", "a", tool=HOSPITAL), report_task("t2", "b", tool=HOSPITAL))
    payloads = [
        {
            "status": "success",
            "data": {
                "section": "overview",
                "hospitals": [
                    {
                        "hospital": {"hospital_id": i, "hospital_name": f"机构{i}"},
                        "overview": {"patient_count": i * 10},
                    }
                ],
            },
        }
        for i in (1, 2)
    ]
    ctx.repository = SimpleNamespace(
        evidence=AsyncMock(side_effect=[SimpleNamespace(payload=p) for p in payloads])
    )
    ctx.emitter = SimpleNamespace(emit=AsyncMock())
    ctx.profile = SimpleNamespace(capabilities=set())
    runtime = SimpleNamespace(execute=AsyncMock(return_value="模型原文"))
    asyncio.run(Flow(SimpleNamespace(agent_runtime=runtime)).execute(ctx))

    ctx.emitter.emit.assert_awaited_once()
    args, kwargs = ctx.emitter.emit.await_args
    assert args[0] == "answer_part"
    first, second = map(render_hospital_markdown, payloads)
    assert first and second and "机构1" in first and "机构2" in second
    assert args[1]["text"] == (
        f"[timestamp=150.26][Cweb]https://example.org/aiwebapi/ai/a.png[Answer:]{first}"
    )
    view = kwargs["answer_view"]
    assert view.table_markdown == first + "\n\n" + second
    assert view.text == "运营数据已整理，请查看下方表格。"
    assert list(view.report_links) == ["a", "b"]


def test_patient_history_policy_covers_old_actions_and_report_pages():
    ctx = report_ctx(report_task("one", "a"))
    items = [history_item(), {"task_id": "one", "tool": REPORT, "status": "succeeded"}]
    out = post_process(ctx, "模型原文", items)
    assert not out["command"] and "[web]" not in out["answer"]
    assert not out["view"].open_history_task_id
    assert out["view"].report_links["a"].page_url is None

    ctx.settings.patient_history_restricted = False
    legacy = post_process(ctx, "模型原文", items)
    assert legacy["command"] == WEB
    assert legacy["view"].report_links["a"].page_url == WEB[5:]
