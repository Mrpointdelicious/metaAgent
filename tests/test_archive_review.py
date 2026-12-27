"""
创建日期：2026-12-14
文件功能：使用完整模拟报告验证归档、迁出、只读复盘、交付和并行计时。
"""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from meta_agent.app import create_app
from meta_agent.archive.export import Manifest, export_runs
from meta_agent.archive.recovery import recover_summary
from meta_agent.archive.review import _exclusive, inspect_package, review
from meta_agent.archive.store import ArchiveConflict
from tests.helpers.runtime import Backend, report_response
from tests.test_archive_runtime import read
from tests.test_native_api import payload
from tests.test_patient_memory import activate
from tests.test_single_agent import tool_call


def test_parallel_children_are_not_double_counted():
    from meta_agent.archive.review import _task_path

    steps = {
        "a": dict(start_us=100, end_us=500, duration_us=400, depends_on=[]),
        "b": dict(start_us=150, end_us=750, duration_us=600, depends_on=[]),
        "c": dict(start_us=755, end_us=800, duration_us=45, depends_on=["a", "b"]),
    }
    assert _task_path(["c"], steps) == {"task_ids": ["b", "c"], "execution_us": 645}
    assert _task_path(["not_observed"], steps) is None
    assert _exclusive(100, 800, [(100, 500), (150, 750)]) == 50
    assert _exclusive(100, 800, [(0, 420), (710, 825)]) == 290


def test_offline_display_uses_final_revision_without_command_or_credentials():
    ids = dict(request_id="req", conversation_id="c", run_id="r")
    row = dict(
        **ids,
        request_hash="hash",
        scope_key="s",
        run_outcome="succeeded",
        trace_complete=True,
        history_state="committed",
        branch="consultation_room",
    )
    text = json.dumps(
        {
            "event": "clinical",
            "display_text": "展示内容 https://example.test/image?token=private-signature",
            "payload": {"command": "private-action"},
        }
    )
    events = []
    for seq, payload_data in enumerate(
        ({"text": "已撤回"}, {"text": text, "replaces": "event_1", "revision": 2}), start=1
    ):
        item = dict(
            **ids, event_id=f"event_{seq}", seq=seq, type="answer_part", payload=payload_data
        )
        events.append(
            dict(type="event.emitted", seq=seq, span_id="s", clock_id="c", data={"event": item})
        )
    result = review(row, events, [])
    assert result["comparison"]["structured"].strip() == "展示内容"
    assert "private-" not in str(result)
    assert not result["evidence_sequences"]["Q2"]


@pytest.mark.parametrize("mode", ["blocking", "streaming"])
@pytest.mark.parametrize("interpret", [False, True])
def test_report_end_to_end(settings, auth_headers, tmp_path, mode, interpret):
    settings.chat_archive_enabled = True
    settings.patient_history_restricted = True
    with TestClient(create_app(settings)) as client:
        c = client.app.state.container
        backend = Backend()
        tool = "generate_irego_single_session_report"
        generated = report_response({})
        args = {"session_ref": "synthetic-session"}
        if interpret:
            args["delivery"] = "generate_and_interpret"
            generated["data"]["report_text"] = "本次训练时长为十五分钟。"
        backend.overrides[tool] = generated
        c.application.backend = backend
        activate(
            c,
            [tool_call(tool, args), AIMessage(content="报告显示，您本次训练了十五分钟。")],
        )
        msg = payload(
            "请把上次 IReGo 训练的报告生成图片给我" + ("并解读" if interpret else ""),
            response_mode=mode,
            conversation_id="",
        )
        response = client.post("/v1/chat-messages", json=msg, headers=auth_headers)
        assert response.status_code == 200
        initial = (
            response.json() if mode == "blocking" else json.loads(response.text.splitlines()[0][6:])
        )
        writer = c.application.archive
        key = initial["task_id"]
        row, events = client.portal.call(read, writer, key)
        assert row["archive_state"] == "complete"
        assert row["model_call_count"] == (2 if interpret else 1)
        assert row["report_count"] == 1
        interpretation_versions = [
            event["data"]["prompt_extra"]["prompt_version"]
            for event in events
            if event["type"] == "context.built"
            and event["data"].get("prompt_key") == "patient"
            and event["data"].get("prompt_extra", {}).get("prompt_key") == "patient_report_style"
        ]
        assert interpretation_versions == (["1.0.2"] if interpret else [])
        assert not any(
            event["data"].get("prompt_key") == "patient_report_interpretation"
            for event in events
        )
        assert client.portal.call(recover_summary, writer.store, row)
        assert "synthetic-proof-only" not in str(events)
        calls = len(backend.calls)
        # The controlled migration window opens after the original request TTL.
        writer.store._rows[key]["completed_at"] -= timedelta(hours=2)
        manifest = Manifest(
            batch_id="synthetic",
            operator="operator",
            purpose="test",
            cutoff=datetime.now(UTC),
            allow_full=True,
            runs=[
                {k: row[k] for k in ("run_id", "tenant_id", "space_id", "thread_id", "owner_key")}
            ],
        )

        async def export():
            return await export_runs(writer.store, manifest, tmp_path, full=True)

        checksum = client.portal.call(export)
        result = inspect_package(tmp_path, checksum, key)
        assert all(result["evidence_sequences"].values())
        versions = {events[i - 1]["type"] for i in result["evidence_sequences"]["Q6"]}
        assert versions == {"model.output", "answer.version", "transport.frame"}
        assert result["comparison"]["projection_kind"] == "derived"
        assert "报告" in result["comparison"]["structured"]
        assert ("十五分钟" in result["comparison"]["structured"]) == interpret
        assert result["comparison"]["artifact_refs"] == ["artifact-synthetic"]
        stages = next(iter(result["reports"].values()))
        assert {s["stage"]: s["result"] for s in stages} == dict(
            analysis="ok",
            generation="ok",
            artifact="ok",
            availability="ok",
            projection="ok",
            server_send="ok",
            client_ack="unknown",
        )
        assert not result["deliveries"]
        assert not result["timings"]["unclosed"]
        assert result["timings"]["slowest_leaf"]["span_id"] == row["slowest_leaf_span_id"]
        assert calls == len(backend.calls)
        with pytest.raises(PermissionError):
            inspect_package(tmp_path, checksum, "other")
        with pytest.raises(ArchiveConflict):
            inspect_package(tmp_path, "0" * 64, key)


def test_wait_can_be_the_slowest_step_without_counting_enclosing_auth():
    from meta_agent.archive.review import _timings

    events = [
        dict(
            type="timing",
            clock_id="clock",
            span_id="run",
            data={
                "name": name,
                "timing_id": name,
                "start_us": 0,
                "end_us": duration,
                "duration_us": duration,
                "leaf": leaf,
            },
        )
        for name, duration, leaf in (
            ("auth", 90, False),
            ("identity", 25, True),
            ("request_queue", 70, True),
        )
    ]
    assert _timings(events)["slowest_leaf"]["name"] == "request_queue"
